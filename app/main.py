"""litellm-free-benchmark orchestrator.

Sequential Pi/Blender container orchestrator.
One container, one render at a time. Podman actions are an allowlist,
never free shell. Projects and candidates are JSON presets on disk.
"""
import json
import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("ORCHESTRATOR_DATA", ROOT / "data"))
# Projects live in a mount bind on disk, placed there by hand.
# The API only reads them, it never creates projects.
PROJECTS = Path(os.environ.get("ORCHESTRATOR_PROJECTS", DATA / "projects"))
RUNTIME = DATA / "runtime.yaml"
BEARER = os.environ.get("ORCHESTRATOR_BEARER", "")
# Guardrail: the podman exec command lives only in the project JSON,
# set by hand on disk. It is never accepted or changed via API.
PODMAN = os.environ.get("ORCHESTRATOR_PODMAN_BIN", "/usr/bin/podman")

app = FastAPI(title="litellm-free-benchmark orchestrator")
_lock = threading.Lock()
_running: dict[str, dict] = {}  # cand -> {proc, started, log}


def auth(request: Request, authorization: str = Header(default="")):
    if not BEARER or not (
            authorization == f"Bearer {BEARER}"
            or request.cookies.get("orchestrator_bearer") == BEARER):
        raise HTTPException(401, "unauthorized")


def runtime() -> dict:
    cfg = {"max_containers": int(os.environ.get("ORCHESTRATOR_MAX_CONTAINERS", "1"))}
    if RUNTIME.exists():
        for line in RUNTIME.read_text().splitlines():
            if ":" in line and not line.strip().startswith("#"):
                k, v = line.split(":", 1)
                cfg[k.strip()] = int(v.strip()) if v.strip().isdigit() else v.strip()
    return cfg


def save_runtime(cfg: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    RUNTIME.write_text("".join(f"{k}: {v}\n" for k, v in cfg.items()))


def load_project(name: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise HTTPException(400, "bad project name")
    # Project folder layout: projects/<name>/project.json (SOT),
    # stages/, spec, passfile and everything else beside it.
    for p in (PROJECTS / name / "project.json", PROJECTS / f"{name}.json"):
        if p.exists():
            proj = json.loads(p.read_text())
            # Supplementary settings: custom/<project>/local.json
            # beside the projects mount, placed by hand, never in repo.
            local = ROOT / "custom" / name / "local.json"
            if not local.exists():
                local = p.parent / "local.json"
            if local.exists():
                # Inherited local overrides, placed by hand on the host,
                # never in the repo. Local wins over the SOT.
                override = json.loads(local.read_text())
                for k, v in override.items():
                    if k == "candidates":
                        by_name = {c["name"]: c for c in proj.get("candidates", [])}
                        for oc in v:
                            by_name[oc["name"]] = {**by_name.get(oc["name"], {}), **oc}
                        proj[k] = list(by_name.values())
                    elif isinstance(v, dict) and isinstance(proj.get(k), dict):
                        proj[k] = {**proj[k], **v}
                    else:
                        proj[k] = v
            return proj
    raise HTTPException(404, "project not found")


def save_project(proj: dict):
    PROJECTS.mkdir(parents=True, exist_ok=True)
    folder = PROJECTS / proj["name"]
    target = folder / "project.json" if folder.is_dir() else PROJECTS / f"{proj['name']}.json"
    target.write_text(json.dumps(proj, indent=2))


def guard_mount(project: dict, path: str) -> str:
    roots = [project["roots"][k] for k in ("workspace", "pi_env", "git")]
    rp = Path(path).resolve()
    if not any(str(rp).startswith(str(Path(r).resolve())) for r in roots):
        raise HTTPException(400, f"mount outside project roots: {path}")
    return str(rp)


def highest_stage_txt(workspace: str, cand: dict) -> str:
    ws = Path(workspace)
    names = {cand["name"], cand.get("plot")}
    passfiles = [p for p in ws.rglob("passfile.json") if p.parent.name in names]
    if len(passfiles) != 1:
        raise HTTPException(400, f"passfile for {cand['name']}: {len(passfiles)} matches")
    pf = json.loads(passfiles[0].read_text())
    level = pf.get("next_open_level", 0)
    stage = passfiles[0].parent / f"stage{level}.txt"
    if not stage.exists():
        raise HTTPException(400, f"stage{level}.txt missing")
    return stage.read_text()


def podman(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([PODMAN, *args], capture_output=True, text=True, timeout=120)


class ProjectIn(BaseModel):
    # No exec_command here on purpose: podman exec is set by hand in
    # the project JSON on disk, never via API.
    name: str
    image: str
    roots: dict
    volumes: list = []
    candidates: list = []


class CandidateIn(BaseModel):
    name: str
    plot: str
    model: str
    workspace: str


class RuntimeIn(BaseModel):
    max_containers: int


@app.get("/health", dependencies=[Depends(auth)])
def health():
    now = datetime.now(timezone.utc)
    running = [{"candidate": k, "container": v["container"],
                "started": v["started"].isoformat(),
                "duration_s": int((now - v["started"]).total_seconds()),
                "log": v["log"]}
               for k, v in _running.items() if v["proc"].poll() is None]
    return {"status": "ready", "running": running, "runtime": runtime()}


@app.get("/api/logs/{cand}", dependencies=[Depends(auth)])
def run_log(cand: str, lines: int = 100):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", cand):
        raise HTTPException(400, "bad candidate")
    logdir = DATA / "logs"
    logs = sorted(logdir.glob(f"{cand}-*.log")) if logdir.exists() else []
    if not logs:
        raise HTTPException(404, "no log for candidate")
    tail = logs[-1].read_text(errors="replace").splitlines()[-lines:]
    return {"candidate": cand, "log": logs[-1].name, "lines": tail}


@app.get("/api/projects", dependencies=[Depends(auth)])
def list_projects():
    PROJECTS.mkdir(parents=True, exist_ok=True)
    out = []
    for d in sorted(PROJECTS.iterdir()):
        if d.is_dir() and (d / "project.json").exists():
            out.append(load_project(d.name))
        elif d.suffix == ".json":
            out.append(load_project(d.stem))
    return out


@app.post("/api/projects/{name}/candidates", dependencies=[Depends(auth)])
def add_candidate(name: str, cand: CandidateIn):
    proj = load_project(name)
    guard_mount(proj, cand.workspace)
    proj["candidates"] = [c for c in proj["candidates"] if c["name"] != cand.name]
    proj["candidates"].append(cand.model_dump())
    save_project(proj)
    return proj


@app.put("/api/runtime", dependencies=[Depends(auth)])
def set_runtime(body: RuntimeIn):
    if body.max_containers not in (1, 2):
        raise HTTPException(400, "max_containers must be 1 or 2")
    cfg = runtime()
    cfg["max_containers"] = body.max_containers
    save_runtime(cfg)
    return cfg


@app.post("/api/projects/{name}/candidates/{cand}/run", dependencies=[Depends(auth)])
def run_candidate(name: str, cand: str):
    proj = load_project(name)
    c = next((x for x in proj["candidates"] if x["name"] == cand), None)
    if not c:
        raise HTTPException(404, "candidate not found")
    with _lock:
        alive = {k: v for k, v in _running.items() if v["proc"].poll() is None}
        _running.clear(); _running.update(alive)
        if len(alive) >= runtime()["max_containers"]:
            raise HTTPException(409, "max_containers reached, one render at a time")
        container = f"blender_{cand}"
        workspace = guard_mount(proj, c.get("workspace") or f"{proj['roots']['workspace']}/workspace_{cand}")
        # Each container sees only its own env file, mounted read-only.
        pi_env = guard_mount(proj, c.get("pi_env") or
                             f"{proj['roots']['pi_env']}/{cand}.env")
        stage_txt = highest_stage_txt(workspace, c)
        cmd = proj["exec_command"].replace("%stage_txt%", stage_txt.replace('"', "'"))
        # Env and Pi profile mounted at container start, right places:
        # profile models.json -> /pi/agent/models.json (PI_CODING_AGENT_DIR),
        # candidate env file -> /pi-env/.env, both read-only.
        profile = c.get("pi_profile") or cand
        models = guard_mount(proj, f"/home/ubuntu/data/pi-profiles/{profile}/models.json") \
            if False else f"/home/ubuntu/data/pi-profiles/{profile}/models.json"
        args = ["run", "-d", "--replace", "--name", container,
                "-v", f"{workspace}:/workspace:Z",
                "-v", f"{pi_env}:/pi-env/.env:ro,Z",
                "-v", f"{models}:/pi/agent/models.json:ro,Z",
                "-e", "PI_CODING_AGENT_DIR=/pi/agent",
                "-e", "PI_OFFLINE=1",
                "-e", f"PI_MODEL={c['model']}",
                proj["image"], "sleep", "infinity"]
        r = podman(args)
        if r.returncode != 0:
            raise HTTPException(502, r.stderr[-500:])
        logdir = DATA / "logs"; logdir.mkdir(parents=True, exist_ok=True)
        logpath = logdir / f"{cand}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"
        logfile = open(logpath, "ab")
        proc = subprocess.Popen(
            [PODMAN, "exec", container, "sh", "-c", cmd],
            stdout=logfile, stderr=subprocess.STDOUT)
        _running[cand] = {"proc": proc, "started": datetime.now(timezone.utc),
                          "log": str(logpath), "container": container}
    return {"candidate": cand, "container": container, "started": datetime.now(timezone.utc).isoformat()}


@app.post("/api/projects/{name}/candidates/{cand}/publish", dependencies=[Depends(auth)])
def publish(name: str, cand: str):
    proj = load_project(name)
    git_root = guard_mount(proj, proj["roots"]["git"])
    sub = f"candidates/{cand}"
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Auto push, but only to the private candidate repo (project git root
    # must be a checkout of f24sales/litellm-free-benchmark-private).
    # Agent workspaces may contain credentials: never push them public.
    for args in (["git", "-C", git_root, "add", sub],
                 ["git", "-C", git_root, "commit", "-m", f"{cand} {ts}"],
                 ["git", "-C", git_root, "push"]):
        r = subprocess.run(args, capture_output=True, text=True, timeout=120)
        if r.returncode != 0 and "nothing to commit" not in r.stdout:
            raise HTTPException(502, (r.stderr or r.stdout)[-500:])
    return {"candidate": cand, "committed": ts, "subdir": sub}


def authed(request: Request) -> bool:
    return bool(BEARER) and (
        request.headers.get("authorization") == f"Bearer {BEARER}"
        or request.cookies.get("orchestrator_bearer") == BEARER)


@app.post("/login")
async def login(request: Request):
    body = await request.json()
    if not BEARER or body.get("bearer") != BEARER:
        raise HTTPException(401, "unauthorized")
    resp = JSONResponse({"status": "ok"})
    max_age = 90 * 24 * 3600 if body.get("remember_90d") else None
    resp.set_cookie("orchestrator_bearer", BEARER, httponly=True,
                    samesite="strict", secure=True, max_age=max_age)
    return resp


@app.post("/api/projects/{name}/render", dependencies=[Depends(auth)])
def render_project(name: str):
    """Compose step: after build runs, assemble all candidate objects
    into one map and render. Deterministic script from the project
    folder (render.py, set by hand), or an AI pass via exec_command.
    Runs through the same queue slot limit as builds."""
    proj = load_project(name)
    with _lock:
        alive = {k: v for k, v in _running.items() if v["proc"].poll() is None}
        _running.clear(); _running.update(alive)
        if len(alive) >= runtime()["max_containers"]:
            raise HTTPException(409, "max_containers reached, queue busy")
        workspace = guard_mount(proj, proj["roots"]["workspace"])
        logdir = DATA / "logs"; logdir.mkdir(parents=True, exist_ok=True)
        logpath = logdir / f"render-{name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"
        logfile = open(logpath, "ab")
        # render command also only from project JSON, never via API
        cmd = proj.get("render_command", "blender -b --python render.py")
        container = f"render_{name}"
        r = podman(["run", "-d", "--replace", "--name", container,
                    "-v", f"{workspace}:/workspace:Z",
                    proj["image"], "sleep", "infinity"])
        if r.returncode != 0:
            raise HTTPException(502, r.stderr[-500:])
        proc = subprocess.Popen([PODMAN, "exec", container, "sh", "-c", cmd],
                                stdout=logfile, stderr=subprocess.STDOUT)
        _running[f"render:{name}"] = {"proc": proc,
            "started": datetime.now(timezone.utc),
            "log": str(logpath), "container": container}
    return {"project": name, "render": "started",
            "started": datetime.now(timezone.utc).isoformat()}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not authed(request):
        return HTMLResponse((ROOT / "static" / "login.html").read_text(),
                            status_code=401)
    return (ROOT / "static" / "index.html").read_text()


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(ROOT / "static" / "favicon.svg", media_type="image/svg+xml")

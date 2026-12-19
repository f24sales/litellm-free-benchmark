"""Authenticated web frontend for the local benchmark runner."""
from hashlib import sha256
import json
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .prompt_options import SCHEME_PROMPT
from .rpc import call
from . import mode_handoff, gallery_api
from .plot_setup import NewPlot, StagePlan

ROOT = Path(__file__).resolve().parent.parent
BEARER = os.environ.get("ORCHESTRATOR_BEARER", "")
@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    threading.Thread(target=mode_handoff.watch, args=(stop,), daemon=True).start()
    try:
        yield
    finally:
        stop.set()


app = FastAPI(title="litellm-free-benchmark orchestrator", lifespan=lifespan)


def auth(request: Request, authorization: str = Header(default="")):
    if not BEARER or not (
            authorization == f"Bearer {BEARER}"
            or request.cookies.get("orchestrator_bearer") == BEARER):
        raise HTTPException(401, "unauthorized")


app.include_router(gallery_api.router, dependencies=[Depends(auth)])


class CandidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    plot: str
    model: str
    workspace: str


class RuntimeIn(BaseModel):
    max_containers: int = Field(ge=1, le=100)
    preview: bool = False
    expected: dict | None = None
    additions: list[tuple[str, str]] = Field(default_factory=list, max_length=100)
    loop_id: str | None = None



class StageIn(BaseModel):
    stage: int = Field(strict=True, ge=0)


class CancelIn(BaseModel):
    loop_id: str
    scope: Literal["loop", "candidate"]
    log_url: str | None = None


@app.post("/api/loop/cancel", dependencies=[Depends(auth)])
def cancel(body: CancelIn):
    return call("cancel", **body.model_dump())


@app.put("/api/projects/{name}/candidates/{cand}/stage", dependencies=[Depends(auth)])
def set_stage(name: str, cand: str, body: StageIn):
    return call("settings", name=name, cand=cand, stage=body.stage)


@app.post("/api/projects/{name}/candidates/{cand}/session/reset", dependencies=[Depends(auth)])
def reset_session(name: str, cand: str):
    return call("settings", name=name, cand=cand, reset=True)


@app.get("/health", dependencies=[Depends(auth)])
def health():
    return call("health")


@app.get("/api/logs", dependencies=[Depends(auth)])
def latest_log(lines: int = 100):
    return call("log", lines=lines)


@app.get("/api/logs/{cand}", dependencies=[Depends(auth)])
def run_log(cand: str, lines: int = 100):
    return call("log", cand=cand, lines=lines)


@app.get("/api/projects", dependencies=[Depends(auth)])
def projects():
    return call("projects")


@app.put("/api/projects/{name}/candidates/{cand}/stage-plan", dependencies=[Depends(auth)])
def set_stage_plan(name: str, cand: str, body: StagePlan):
    return call("setStagePlan", name=name, cand=cand, **body.model_dump(exclude_unset=True))


class PromptEdit(BaseModel):
    text: str = Field(min_length=1, max_length=16000)
    expected: str = Field(pattern=r"^[a-f0-9]{64}$")


@app.get("/api/projects/{name}/prompt", dependencies=[Depends(auth)])
def get_project_prompt(name: str):
    return call("projectPrompt", name=name)


@app.put("/api/projects/{name}/prompt", dependencies=[Depends(auth)])
def edit_project_prompt(name: str, body: PromptEdit):
    return call("projectPrompt", name=name, **body.model_dump())


class ProjectVariables(BaseModel):
    variables: dict[str, str] = Field(max_length=100)
    expected: str = Field(pattern=r"^[a-f0-9]{64}$")


@app.put("/api/projects/{name}/prompt/variables", dependencies=[Depends(auth)])
def edit_project_variables(name: str, body: ProjectVariables):
    return call("projectPrompt", name=name, **body.model_dump())


@app.get("/api/projects/{name}/plot-options", dependencies=[Depends(auth)])
def plot_options(name: str):
    return call("plotOptions", name=name)


@app.post("/api/projects/{name}/plots", status_code=201, dependencies=[Depends(auth)])
def create_plot(name: str, body: NewPlot):
    return call("createPlot", name=name, candidate=body.model_dump())


@app.post("/api/projects/{name}/candidates", dependencies=[Depends(auth)])
def add_candidate(name: str, cand: CandidateIn):
    return call("candidate", name=name, candidate=cand.model_dump())


@app.put("/api/runtime", dependencies=[Depends(auth)])
def runtime(body: RuntimeIn):
    return call("runtime", maximum=body.max_containers, preview=body.preview, expected=body.expected,
                additions=body.additions, loop_id=body.loop_id)


@app.post("/api/projects/{name}/candidates/{cand}/run", dependencies=[Depends(auth)])
def run(name: str, cand: str, dry_run: bool = False):
    return call("run", name=name, cand=cand, dry_run=dry_run)


@app.post("/api/projects/{name}/candidates/{cand}/publish", dependencies=[Depends(auth)])
def publish(name: str, cand: str):
    return call("publish", name=name, cand=cand)


class ModeIn(BaseModel):
    loop_id: str
    mode: Literal["loop", "once", "infinite"]
    runs: int = Field(ge=1, le=100)
    remaining: bool = False


@app.put("/api/loop/mode", dependencies=[Depends(auth)])
def change_loop_mode(body: ModeIn):
    state = call("loopStatus")
    if mode_handoff.supported(state):
        turns = body.runs if body.remaining else max(0, body.runs - 1)
        return mode_handoff.choose(body.loop_id, body.mode, turns)
    return call("changeMode", **body.model_dump())


class LoopIn(BaseModel):
    mode: Literal["loop", "once", "infinite"] = "loop"
    scheme: bool = False
    runs: int = 1
    commit: bool = True
    projects: list[str] = []
    candidates: dict[str, list[str]] | None = None


@app.get("/api/loop", dependencies=[Depends(auth)])
def loop_status():
    state = call("loopStatus")
    if state.get("id"):
        try:
            snapshot = json.loads(Path("/run/benchmark-live/activity.json").read_bytes())
            if snapshot.get("loop") == state["id"]:
                logs = snapshot.get("logs", {})
                for result in state.get("recent", []):
                    parts = Path(result["path"]).parts
                    if len(parts) >= 2:
                        key = f"{parts[1]}/{result['candidate']}/{result['round']}"
                        result["events"] = snapshot.get("history", {}).get(key, [])
                for job in [state, *state.get("active_runs", [])]:
                    url = job.get("log_url")
                    waiting = snapshot.get("waiting", {}).get(url)
                    if waiting and job.get("phase") == "Collecting output":
                        job["collection_progress"] = f"Waiting for {waiting} to finish before saving to the private repository."
                    if url in logs:
                        job["live_events"] = logs[url]
                    elif url and url == snapshot.get("log"):
                        job["live_events"] = snapshot.get("events", [])
        except (OSError, ValueError):
            pass
    return mode_handoff.view(state)


@app.post("/api/loop", status_code=202, dependencies=[Depends(auth)])
def loop(body: LoopIn):
    """Loop package: each run iterates every project candidate once,
    podman run then commit+push on exit 0 (checkbox, default on)."""
    if body.runs < 1 or body.runs > 100:
        raise HTTPException(400, "runs must be 1..100")
    if mode_handoff.pending():
        try:
            mode_handoff.reconcile()
        except HTTPException as error:
            raise HTTPException(409, "The selected continuation is being applied") from error
    return call("loop", **({"mode": body.mode} if body.mode != "loop" else {}), **({"scheme": True} if body.scheme else {}), runs=body.runs, commit=body.commit, projects=body.projects, candidates=body.candidates)


@app.post("/api/projects/{name}/render", dependencies=[Depends(auth)])
def render(name: str):
    return call("render", name=name)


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


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not authed(request):
        return HTMLResponse((ROOT / "static" / "login.html").read_text(),
                            status_code=401)
    assets = ROOT / "static"
    html = (assets / "index.html").read_text().replace("{{scheme_prompt}}", SCHEME_PROMPT)
    for filename in ("benchmark.js", "benchmark.css", "gallery.js", "gallery.css"):
        version = sha256((assets / filename).read_bytes()).hexdigest()[:16]
        html = html.replace(f'"/static/{filename}"', f'"/static/{filename}?v={version}"')
    return HTMLResponse(html, headers={"Cache-Control": "private, no-store"})


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(ROOT / "static" / "favicon.svg", media_type="image/svg+xml")


@app.post("/mcp", dependencies=[Depends(auth)])
def benchmark_mcp(message: dict, request: Request):
    from urllib.parse import urlsplit
    from .control_mcp import dispatch
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Invalid origin")
    return dispatch(message)

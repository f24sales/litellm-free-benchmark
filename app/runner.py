"""litellm-free-benchmark orchestrator.

Rootless Pi and Vibe benchmark coordinator. Podman actions are an allowlist,
never free shell. Projects and candidates are JSON presets on disk.
"""
import hashlib
import json
import os
import re
import subprocess
import threading
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel

from .candidate_runner import area_path, child, ensure_runner, initialize_session, prepare, safe_id, session_mode, stage_files
from . import audit, map_catalog
from .audit_index import diagnostic, settings as audit_settings
from .candidate_job import pi_command
from .run_map import launch_settings

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("ORCHESTRATOR_DATA", ROOT / "data"))
# Projects live in a mount bind on disk, placed there by hand.
# The API only reads them, it never creates projects.
PROJECTS = Path(os.environ.get("ORCHESTRATOR_PROJECTS", DATA / "projects"))
RUNTIME = DATA / "runtime.yaml"
PODMAN = os.environ.get("ORCHESTRATOR_PODMAN_BIN", "/usr/bin/podman")

_lock = threading.Lock()
_running: dict[str, dict] = {}  # cand -> {proc, started, log}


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
    with tempfile.NamedTemporaryFile("w", dir=RUNTIME.parent, delete=False) as out:
        out.writelines(f"{k}: {v}\n" for k, v in cfg.items())
    os.replace(out.name, RUNTIME)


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
                    if k in ("remove_container_after_run", "session_mode", "execution", "image_preprocessing", "maps"):
                        continue  # The private project owns its lifecycle policy.
                    if k == "candidates":
                        by_name = {c["name"]: c for c in proj.get("candidates", [])}
                        for oc in v:
                            # Only the project owns plot reservations.
                            oc = {k: value for k, value in oc.items() if k != "enabled"}
                            if proj.get("maps"):
                                oc = {k: v for k, v in oc.items() if k not in ("map_id", "plot")}
                            by_name[oc["name"]] = {**by_name.get(oc["name"], {}), **oc}
                        proj[k] = list(by_name.values())
                    elif isinstance(v, dict) and isinstance(proj.get(k), dict):
                        proj[k] = {**proj[k], **v}
                    else:
                        proj[k] = v
            for candidate in proj.get("candidates", []):
                if proj.get("maps"):
                    candidate["map_id"], candidate["plot"] = map_catalog.location(proj, candidate)
                if "starting_stage" in candidate:
                    candidate["stage"] = candidate["starting_stage"]
                if "workspace" not in candidate and proj.get("roots", {}).get("workspace"):
                    candidate["workspace"] = str(Path(proj["roots"]["workspace"]) / ("workspace_" + safe_id(candidate["name"])))
            return proj
    raise HTTPException(404, "project not found")


def save_project(proj: dict):
    PROJECTS.mkdir(parents=True, exist_ok=True)
    folder = PROJECTS / proj["name"]
    target = folder / "project.json" if folder.is_dir() else PROJECTS / f"{proj['name']}.json"
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as tmp:
        json.dump(proj, tmp, indent=2)
        tmp.write("\n")
    os.replace(tmp.name, target)


def guard_mount(project: dict, path: str) -> str:
    roots = [project["roots"][k] for k in ("workspace", "pi_env", "git")]
    rp = Path(path).resolve()
    if not any(rp.is_relative_to(Path(r).resolve()) for r in roots):
        raise HTTPException(400, f"mount outside project roots: {path}")
    return str(rp)


def podman(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([PODMAN, *args], capture_output=True, text=True, timeout=120)


class CandidateIn(BaseModel):
    map_id: str | None = None
    name: str
    plot: str
    model: str
    workspace: str


def health():
    now = datetime.now(timezone.utc)
    with _lock:
        entries = list(_running.items())
    running = [{**v.get("settings", {}), "candidate": k, "container": v["container"],
                "started": v["started"].isoformat(),
                "duration_s": int((now - v["started"]).total_seconds()),
                "run_id": Path(v["log"]).stem, "log": Path(v["log"]).name, "log_url": "/api/logs/" + Path(v["log"]).name}
               for k, v in entries if v["proc"].poll() is None]
    return {"status": "ready", "running": running, "runtime": runtime()}


def model_error(log):
    # Share the audit's allowlist. Raw stdout can contain private prompts and credentials.
    if log is None or not log.is_file():
        return None
    with log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - 4096))
        tail = stream.read(4096)
    for line in reversed(tail.decode(errors="replace").splitlines()):
        entry = diagnostic(line)
        if not entry:
            continue
        if entry[0] == "http":
            status = entry[3]["http_code"]
            reason = entry[1].partition(" · ")[2]
            if reason not in ("Upstream rejected request", "Rate limit reached"):
                return f"{reason} (HTTP {status})."
            return ("Model request rate-limited (HTTP 429)." if status == 429
                    else f"Model request rejected (HTTP {status}).")
        if entry[0] == "error" and entry[1] != "Python exception":
            return entry[1] + "."
    return None


def run_log(cand=None, lines: int = 100):
    logdir = DATA / "logs"
    if cand is None:
        events = sorted(logdir.glob("*.event"), key=lambda p: p.stat().st_mtime_ns)
    elif re.fullmatch(r"[a-zA-Z0-9_-]+", cand):
        events = sorted(logdir.glob(f"{cand}-*.event"))
        if not events and not any(c["name"] == cand for p in list_projects() for c in p["candidates"]):
            raise HTTPException(404, "Unknown candidate")
    elif re.fullmatch(r"[a-zA-Z0-9_-]+-[0-9]{8}T[0-9]{6}Z\.(log|event)", cand):
        event = (logdir / cand).with_suffix(".event")
        if not event.is_file():
            raise HTTPException(404, "Unknown run log")
        events = [event]
    else:
        raise HTTPException(400, "Invalid candidate or run log name")
    if not events:
        return {"candidate": cand, "log": None, "lines": []}
    latest = events[-1]
    limit = max(1, min(200, int(lines)))
    entries = []
    for path in (events[-limit:] if cand and "." not in cand else [latest]):
        entries.extend(path.read_text().splitlines())
    return {"candidate": latest.stem.rsplit("-", 1)[0], "log": latest.name, "lines": entries[-limit:]}


def record_completion(proc, event, context=None, started_at=None):
    code = proc.wait()
    record_exit(code, event, started_at)
    if code == 0 and context:
        from .gallery_job import completed_plan
        completed_plan(*context)


def record_exit(code, event, started_at):
    finished = datetime.now(timezone.utc)
    stamp = finished.isoformat()
    if started_at:
        audit.record(event.stem, "exit", f"Process exited with code {code}", "failed" if code else "completed",
                     at=stamp, finished=stamp, exit_code=code, duration_s=round((finished-started_at).total_seconds(), 3))
    detail = model_error(event.with_suffix(".log")) if code else None
    with event.open("a") as stream:
        stream.write(f"{stamp} finished (exit {code})" + (f" {detail}" if detail else "") + "\n")


def require_enabled(candidate):
    if not candidate.get("enabled", True):
        raise HTTPException(409, f"Candidate {candidate['name']} is disabled")


def planned_stages(candidate):
    """Prompt files are templates. Only stage zero and saved candidate choices form a plan."""
    stages = {0}
    if isinstance(candidate.get("stage"), int):
        stages.add(candidate["stage"])
    for field in ("stage_platform", "stage_model", "stage_thinking", "stage_access", "stage_blender_mcp"):
        stages.update(int(key) for key in candidate.get(field, {}) if str(key).isdigit())
    return stages.difference(candidate.get("excluded_stages", []))


def public_project(project, taken=None):
    from . import checker_config
    policy = checker_config.read(project["name"])[1]
    stages = sorted(stage_files(project))

    def checked_stages(candidate):
        selected = [level for level in stages if policy.resolve(candidate["name"], level)["enabled"]]
        return {"checked_stages": selected} if selected else {}

    if taken is None and project.get("maps"):
        taken = map_catalog.claims(configured_projects())
    maps = map_catalog.choices(project, taken) if project.get("maps") else []
    return {"name": project["name"], "display_name": project.get("display_name", project["name"]),
            "maps": maps, "execution": project.get("execution"), "session_mode": session_mode(project),
            "has_prompt": (PROJECTS / project["name"] / "prompt.txt").is_file(), "stages": stages, "candidates": [
        {key: candidate[key] for key in ("name", "map_id", "plot", "model", "stage", "session_volume", "thinking", "stage_thinking", "stage_model", "stage_platform", "stage_access", "stage_blender_mcp", "default_access", "excluded_stages") if key in candidate} | {
         "enabled": candidate.get("enabled", True),
         "planned_stages": sorted(planned_stages(candidate)), **checked_stages(candidate),
         "data_available": area_path(ROOT, project, candidate).is_dir()}
        for candidate in project.get("candidates", [])
    ]}



def configured_projects():
    PROJECTS.mkdir(parents=True, exist_ok=True)
    out = []
    for d in sorted(PROJECTS.iterdir()):
        if d.is_dir() and (d / "project.json").exists():
            out.append(load_project(d.name))
        elif d.suffix == ".json":
            out.append(load_project(d.stem))
    return out


def list_projects():
    projects = configured_projects()
    taken = map_catalog.claims(projects)
    return [public_project(project, taken) for project in projects]


def validate_assignment(project, candidate, current=None):
    taken = map_catalog.claims(configured_projects()) if project.get("maps") else {}
    map_catalog.check(project, candidate, taken)
    if current and project.get("maps"):
        map_catalog.check_move(project, current, candidate)


def add_candidate(name: str, cand: CandidateIn):
    proj = load_project(name)
    safe_id(cand.plot)
    # Credentials, image, mounts and command are installed by the operator.
    # An API client may select only an already provisioned candidate profile.
    previous = next((item for item in proj["candidates"] if item["name"] == cand.name), {})
    require_enabled(previous)
    values = cand.model_dump(exclude_none=True)
    if proj.get("stages_dir") and not previous:
        values["stage"] = 0
    proposed = {**previous, **values}
    validate_assignment(proj, proposed, previous)
    prepare(ROOT, proj, proposed)
    source = PROJECTS / name / "project.json"
    if not source.exists():
        source = PROJECTS / f"{name}.json"
    raw = json.loads(source.read_text())
    existing = next((item for item in raw["candidates"] if item["name"] == cand.name), {})
    raw["candidates"] = [c for c in raw["candidates"] if c["name"] != cand.name]
    raw["candidates"].append({**existing, **values})
    save_project(raw)
    return public_project(load_project(name))


def configure_candidate(name, cand, stage=None, reset=False):
    project = load_project(safe_id(name))
    candidate = next((c for c in project["candidates"] if c["name"] == safe_id(cand)), None)
    if candidate is None:
        raise HTTPException(404, "Unknown candidate")
    with _lock:
        if not reset:
            require_enabled(candidate)
        if reset and any(v["proc"].poll() is None for v in _running.values()):
            raise HTTPException(409, "Wait for the current run to finish before resetting a session")
        if reset:
            volume = f"{name}_{cand}"
            if session_mode(project) == "ephemeral" or candidate.get("session_volume") != volume:
                raise HTTPException(409, "No managed session")
            sessions = ROOT / "data/pi-sessions" / volume / "sessions"
            sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
            (sessions / ".reset").touch()
            for session in sessions.glob("*.jsonl"):
                session.unlink()
        else:
            if type(stage) is not int or stage not in planned_stages(candidate):
                raise HTTPException(400, "Add this stage to the stage plan first")
            if "starting_stage" in candidate:
                source = PROJECTS / name / "project.json"
                data = json.loads(source.read_bytes())
                next(c for c in data["candidates"] if c["name"] == cand)["starting_stage"] = stage
                save_project(data)
                return public_project(load_project(name))
            # Older projects keep their current stage in the local override.
            target = ROOT / "custom" / name / "local.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(target.read_bytes()) if target.exists() else {}
            entries = data.setdefault("candidates", [])
            item = next((c for c in entries if c["name"] == cand), None)
            if item is None:
                item = {"name": cand}
                entries.append(item)
            item["stage"] = stage
            with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as tmp:
                json.dump(data, tmp, indent=2)
                tmp.write("\n")
            os.replace(tmp.name, target)
    return public_project(load_project(name))


def stop_candidate(cand, log, *, direct=False):
    import time
    with _lock:
        run = _running.get(cand)
        if not run or Path(run["log"]).name != log or bool(run.get("direct")) != direct:
            raise HTTPException(409, "Candidate run has changed")
        if run["proc"].poll() is not None:
            return
        if hasattr(run["proc"], "stop"):
            return run["proc"].stop()
        if run["disposable"]:
            unit = "benchmark-pi-" + safe_id(run["container"]) + ".service"
            for attempt in range(50):
                if run["proc"].poll() is not None:
                    return
                result = subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, timeout=90)
                if result.returncode == 0:
                    return
                time.sleep(.1)
        elif podman(["stop", "-t", "5", run["container"]]).returncode == 0:
            return
        raise HTTPException(502, "Could not stop the candidate container")


def launch_disposable(plan, logfile, *, ephemeral=False):
    # The user manager owns cleanup even if the web API or broker restarts.
    unit = "benchmark-pi-" + safe_id(plan[0])
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    cidfile = runtime_dir / unit / "container.id"
    command = [
        "systemd-run", "--user", "--wait", "--collect", "--quiet", "--pipe",
        "--unit", unit, "--working-directory", str(ROOT),
        "--property", "RuntimeDirectory=" + unit,
        "--property", "RuntimeDirectoryMode=0700",
        "--property", f"ExecStopPost={PODMAN} rm --ignore --force --cidfile={cidfile}",
        "--", sys.executable, "-m", "app.candidate_job", PODMAN,
    ]
    command.extend(["--run-id", Path(logfile.name).stem])
    if ephemeral:
        command.append("--ephemeral")
    # The prompt goes to the job on stdin, outside the unit definition.
    with tempfile.TemporaryFile() as payload:
        payload.write(json.dumps(plan[:5]).encode())
        payload.seek(0)
        return subprocess.Popen(command, stdin=payload, stdout=logfile, stderr=subprocess.STDOUT)


def run_candidate(name: str, cand: str, dry_run: bool = False):
    response, _ = start_candidate(name, cand, dry_run, direct=True)
    return response


def start_candidate(name: str, cand: str, dry_run: bool = False, *, scheme=False, project_snapshot=None, direct=False, assignment=None, recheck=None, sequence=False, expected_check=None):
    from . import oneshot, checker_config, checker_store
    safe_id(cand)
    with _lock:
        proj = project_snapshot if project_snapshot is not None else load_project(name)
        c = next((x for x in proj["candidates"] if x["name"] == cand), None)
        if not c:
            raise HTTPException(404, "candidate not found")
        require_enabled(c)
        alive = {k: v for k, v in _running.items() if v["proc"].poll() is None}
        _running.clear(); _running.update(alive)
        if len(alive) >= runtime()["max_containers"]:
            raise HTTPException(409, "max_containers reached, one render at a time")
        validate_assignment(proj, c)
        pending = None if dry_run else checker_store.preflight(name, cand, recheck)
        policy_file = checker_config.read(name)[1]
        if recheck:
            if (not pending or pending["workspace"] != c["workspace"]
                    or pending["location"] != [c.get("map_id"), c.get("plot")]):
                raise HTTPException(409, "Pending workspace changed")
            c = dict(c, stage=int(pending["builder"]["stage"][5:-4]))
            plan = ["recheck-" + cand, name + "/" + cand, "", [], [], Path(pending["builder"]["stage"])]
        else:
            if policy_file.resolve(cand, c.get("stage", 0))["enabled"]:
                proj = dict(proj, session_mode="ephemeral", remove_container_after_run=True)
            plan = prepare(ROOT, proj, c, scheme=scheme)
        container, _, _, _, argv, stage = plan
        model = c.get("stage_model", {}).get(stage.stem.removeprefix("stage"), c["model"])
        platform = c.get("stage_platform", {}).get(stage.stem.removeprefix("stage"), "pi")
        remove = proj.get("remove_container_after_run", False)
        if type(remove) is not bool:
            raise HTTPException(409, "remove_container_after_run must be a boolean")
        policy = policy_file.resolve(cand, stage.stem[5:])
        checked = policy["enabled"]
        if project_snapshot is not None and assignment is None and not direct and not dry_run:
            # A legacy loop collects its own output. A policy edit must never turn
            # that launch into a second publisher between scheduling and dispatch.
            expected_check = False
        if expected_check is not None and checked != expected_check:
            raise HTTPException(409, "Checker policy changed during dispatch. Select the candidate again.")
        if recheck and not checked:
            raise HTTPException(409, "Enable the checker for the pending stage first")
        if checked and sequence:
            raise HTTPException(409, "Select a single stage for checked runs")
        durable = oneshot.enabled(proj) or checked
        remove = remove or checked
        if dry_run:
            return {"candidate": cand, "container": container, "platform": platform, "model": model,
                    "blender_mcp": c.get("stage_blender_mcp", {}).get(stage.stem[5:], False),
                    "execution": proj.get("execution"),
                    "stage": stage.name, "status": "ready", "remove_container_after_run": remove}, None
        if cand in alive or any(v["container"] == container for v in alive.values()):
            raise HTTPException(409, "This candidate is already running")
        ephemeral = session_mode(proj) == "ephemeral"
        if not recheck and not ephemeral and c.get("session_volume"):
            initialize_session(ROOT, proj, c, PODMAN)
        logdir = DATA / "logs"; logdir.mkdir(parents=True, exist_ok=True)
        logpath = logdir / f"{cand}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"
        if logpath.exists() or logpath.with_suffix(".event").exists():
            raise HTTPException(409, "Wait one second before restarting this candidate")
        started_at = datetime.now(timezone.utc)
        selected = launch_settings(name, c, stage.stem[5:])
        if recheck:
            selected = pending["builder"].copy()
            model, platform = selected["model"], selected["platform"]
            stage_source = checker_store.directory(name, cand) / "pending" / recheck / "stage.txt"
        else:
            stage_source = stage
        audit.record(logpath.stem, "start", "Run started", "started", at=started_at.isoformat(),
                     started=started_at.isoformat(), direct=direct, scheme=scheme, partial=False,
                     session_mode=session_mode(proj), stage_sha256=hashlib.sha256(stage_source.read_bytes()).hexdigest(),
                     **audit_settings(dict(selected, candidate=cand)))
        if not remove:
            audit.record(logpath.stem, "prompt", "Launch arguments fingerprint", "recorded",
                         prompt_sha256=hashlib.sha256(json.dumps(argv).encode()).hexdigest())
        with open(logpath, "ab") as logfile:
            if durable:
                proc = oneshot.launch(plan, proj, c, logpath, started_at,
                                      dict(selected, can_cancel_direct=direct), assignment,
                                      **(dict(checker=policy, recheck=recheck) if checked else {}))
                selected["unit"] = proc.state["unit"]
            elif remove:
                proc = launch_disposable(plan, logfile, ephemeral=ephemeral)
            else:
                ensure_runner(PODMAN, plan)
                proc = subprocess.Popen(pi_command(PODMAN, container, argv),
                                        stdout=logfile, stderr=subprocess.STDOUT)
        if not durable:
            event = logpath.with_suffix(".event")
            event.write_text(f"{started_at.isoformat()} started {stage.name}\n")
            context = (name, proj, c) if stage.name == "stage0.txt" else None
            threading.Thread(target=record_completion, args=(proc, event, context, started_at), daemon=True).start()
        _running[cand] = {"proc": proc, "started": started_at,
                          "project": name, "stage": c.get("stage"),
                          "direct": direct,
                          "settings": dict(selected, can_cancel_direct=direct),
                          "log": str(logpath), "container": container, "disposable": remove}
        started = _running[cand]["started"].isoformat()
    return {"candidate": cand, "container": container, "platform": platform, "model": model,
            "blender_mcp": selected["blender_mcp"], "stage": stage.name,
            "unit": selected.get("unit"), "started": started, "run_id": logpath.stem, "log": logpath.name, "log_url": "/api/logs/" + logpath.name}, proc


def recheck_run(name, cand, run_id):
    if not audit.RUN.fullmatch(run_id):
        raise HTTPException(400, "Invalid run ID")
    return start_candidate(name, cand, direct=True, recheck=run_id)[0]


def publish(name: str, cand: str):
    from . import checker_config, checker_store
    checker_store.preflight(name, cand)
    item = next((c for c in load_project(name)["candidates"] if c["name"] == cand), {})
    if checker_config.effective(name, cand, item.get("stage", 0))["enabled"]:
        raise HTTPException(409, "Checked candidates publish only through the decision worker")
    from .oneshot import git_lock
    with git_lock():
        return _publish(name, cand)


def _publish(name, cand):
    proj = load_project(name)
    safe_id(cand)
    if cand not in {row["name"] for row in proj["candidates"]}:
        raise HTTPException(404, "Candidate not found")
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
            raise HTTPException(502, "Candidate publication failed")
    return {"candidate": cand, "committed": ts, "subdir": sub}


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
        from . import checker_config
        protected = any(checker_config.effective(name, c["name"], c.get("stage", 0))["enabled"]
                        for c in proj["candidates"])
        workspace = guard_mount(proj, proj["roots"]["workspace"])
        logdir = DATA / "logs"; logdir.mkdir(parents=True, exist_ok=True)
        logpath = logdir / f"render-{name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"
        logfile = open(logpath, "ab")
        # render command also only from project JSON, never via API
        cmd = proj.get("render_command", "blender -b --python render.py")
        container = f"render_{name}"
        r = podman(["run", "-d", "--replace", "--name", container,
                    "-v", f"{workspace}:/workspace:ro" if protected else f"{workspace}:/workspace:Z",
                    proj["image"], "sleep", "infinity"])
        if r.returncode != 0:
            raise HTTPException(502, "Render container failed to start")
        proc = subprocess.Popen([PODMAN, "exec", container, "sh", "-c", cmd],
                                stdout=logfile, stderr=subprocess.STDOUT)
        _running[f"render:{name}"] = {"proc": proc,
            "started": datetime.now(timezone.utc),
            "log": str(logpath), "container": container}
    return {"project": name, "render": "started",
            "started": datetime.now(timezone.utc).isoformat()}

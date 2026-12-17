"""Run selected candidates sequentially and retain the latest public progress."""
import copy
from datetime import datetime, timezone
import json
import logging
import os
import threading
from uuid import uuid4

from fastapi import HTTPException

from . import runner, results

_guard = threading.Lock()
_active = False
_state_file = runner.DATA / "last-loop.json"


def now():
    return datetime.now(timezone.utc).isoformat()


def _read():
    if _state_file.exists():
        return json.loads(_state_file.read_text())
    return {"status": "idle"}


def _save(state):
    _state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = _state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, _state_file)


def status():
    with _guard:
        state = _read()
        if state["status"] == "running" and not _active:
            state.update(status="interrupted", detail="Runner restarted. Check the last candidate before retrying.")
            _save(state)
        return state


def start(runs, projects, commit=True):
    global _active
    if type(runs) is not int or not 1 <= runs <= 100 or not isinstance(projects, list) or not projects:
        raise HTTPException(400, "Select a project and 1 to 100 rounds")
    if commit is not True:
        raise HTTPException(400, "Each loop includes a private Git commit")
    candidates = []
    for name in dict.fromkeys(projects):
        project = runner.load_project(name)
        for candidate in project["candidates"]:
            runner.safe_id(candidate["name"])
            candidates.append((project, candidate))
    if not candidates:
        raise HTTPException(400, "The selected projects have no candidates")
    with _guard:
        if _active:
            raise HTTPException(409, "Another loop is already running")
        state = dict(id=uuid4().hex, status="running", started=now(), phase="Queued",
                     completed=0, total=runs * len(candidates), rounds=runs, recent=[])
        _save(state)
        _active = True
        try:
            threading.Thread(target=_execute, args=(copy.deepcopy(state), candidates), daemon=True).start()
        except RuntimeError:
            _active = False
            raise
        return state


def _execute(state, candidates):
    global _active
    def update(**fields):
        state.update(fields)
        with _guard:
            _save(state)
    try:
        for iteration in range(1, state["rounds"] + 1):
            for project, candidate in candidates:
                name, cand = project["name"], candidate["name"]
                update(round=iteration, project=name, candidate=cand, model=candidate["model"],
                       phase="Preparing", step_started=now(), stage=None, output=None, log_url=None)
                repo = results.private_repo(project)
                workspace = runner.child(project["roots"]["workspace"], candidate["workspace"])
                before = results.inventory(workspace)
                started, proc = runner.start_candidate(name, cand)
                update(phase="Running Pi", stage=started["stage"], log_url="/api/logs/" + started["log"])
                code = proc.wait()
                if code:
                    detail = runner.model_error(runner.DATA / "logs" / started["log"])
                    raise HTTPException(502, detail or f"Pi or container cleanup exited with code {code}.")
                update(phase="Collecting output")
                run_id = f"{state['id']}-{iteration:03d}"
                meta = dict(project=name, candidate=cand, model=candidate["model"], stage=started["stage"],
                            started=started["started"], finished=now(), round=iteration)
                directory, count = results.snapshot(workspace, before, repo, name, cand, run_id, meta)
                update(phase="Publishing to GitHub", output=str(directory))
                sha = results.publish_snapshot(repo, directory)
                entry = dict(candidate=cand, round=iteration, files=count, commit=sha, path=str(directory))
                update(completed=state["completed"]+1, recent=(state["recent"]+[entry])[-10:])
        update(status="succeeded", phase="Finished", finished=now())
    except Exception as exc:
        logging.exception("Benchmark loop failed")
        detail = exc.detail if isinstance(exc, HTTPException) else "Runner operation failed. See the runner journal."
        update(status="failed", detail=detail, finished=now())
    finally:
        with _guard:
            _active = False

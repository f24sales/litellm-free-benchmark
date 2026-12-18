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

_guard = threading.RLock()
_cancel_loop = False
_cancel_candidate = False


class LoopCancelled(Exception):
    pass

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


def settings(name, cand, stage=None, reset=False):
    with _guard:
        if reset and _active:
            raise HTTPException(409, "Wait for the current loop to finish before resetting a session")
        return runner.configure_candidate(name, cand, stage, reset)


def cancel(loop_id, scope, log_url=None):
    global _cancel_loop, _cancel_candidate
    with _guard:
        state = _read()
        if not _active or state["id"] != loop_id or state["status"] != "running":
            raise HTTPException(409, "Loop is no longer active")
        running = state["phase"] in ("Running Pi", "Running Vibe")
        if scope not in ("loop", "candidate"):
            raise HTTPException(400, "Invalid cancellation scope")
        if scope == "candidate" and (not running or log_url != state["log_url"]):
            raise HTTPException(409, "Candidate run has changed")
        if state.get("cancelling") == "loop":
            return state
        if running:
            runner.stop_candidate(state["candidate"], state["log_url"].rsplit("/", 1)[1])
        if scope == "loop":
            _cancel_loop = True
        else:
            _cancel_candidate = True
        state["cancelling"] = scope
        _save(state)
        return state


def change_mode(loop_id, mode, runs, remaining=False):
    with _guard:
        state = _read()
        if not _active or state.get("id") != loop_id or state["status"] != "running" or _cancel_loop:
            raise HTTPException(409, "Loop is no longer available")
        set_mode(state, mode, runs)
        if remaining and mode == "loop":
            state["total"] = max(1, state.get("position", 0)) + runs
            state["rounds"] = (state["total"] + state["queue_size"] - 1) // state["queue_size"]
        _save(state)
        return state


def continue_completed(loop_id, mode, turns):
    """Continue the last single-candidate run only after its successful commit."""
    global _active, _cancel_loop, _cancel_candidate
    with _guard:
        state = _read()
        if (state.get("id") != loop_id or state.get("status") != "succeeded"
                or state.get("completed") != 1 or state.get("total") != 1
                or "mode" in state or _active):
            raise HTTPException(409, "Completed run has changed")
        if mode not in ("loop", "infinite") or type(turns) is not int or not 0 <= turns <= 100:
            raise HTTPException(400, "Invalid continuation")
        queue = [(state["project"], state["candidate"])]
        state.pop("finished", None)
        state.update(status="running", phase="Queued", mode=mode, queue_size=1,
                     rounds=1 + turns, total=None if mode == "infinite" else 1 + turns)
        _save(state)
        _active, _cancel_loop, _cancel_candidate = True, False, False
        threading.Thread(target=_execute, args=(copy.deepcopy(state), queue, 1), daemon=True).start()
        return state


def set_mode(state, mode, runs):
    if mode not in ("once", "loop", "infinite") or type(runs) is not int or not 1 <= runs <= 100:
        raise HTTPException(400, "Select a run mode and 1 to 100 rounds")
    state.update(mode=mode, rounds=runs)
    if mode == "once":
        state["total"] = max(1, state.get("position", 0))
    elif mode == "infinite":
        state["total"] = None
    else:
        state["total"] = runs * state["queue_size"]


def start(runs, projects, commit=True, candidates=None, scheme=False, mode="loop"):
    global _active, _cancel_loop, _cancel_candidate
    if type(runs) is not int or not 1 <= runs <= 100 or not isinstance(projects, list) or not projects:
        raise HTTPException(400, "Select a project and 1 to 100 rounds")
    if commit is not True:
        raise HTTPException(400, "Each loop includes a private Git commit")
    if candidates is not None and (not isinstance(candidates, dict) or set(candidates) != set(projects)):
        raise HTTPException(400, "Select candidates for each project")
    with _guard:
        if _active:
            raise HTTPException(409, "Another loop is already running")
        queue = []
        for name in dict.fromkeys(projects):
            project = runner.load_project(name)
            available = {candidate["name"] for candidate in project["candidates"]}
            wanted = available
            if candidates is not None:
                selection = candidates[name]
                if not isinstance(selection, list) or not selection or not all(isinstance(s, str) and s in available for s in selection):
                    raise HTTPException(400, "Invalid candidate selection")
                wanted = set(selection)
            for candidate in project["candidates"]:
                if candidate["name"] in wanted:
                    if project.get("stages_dir"):
                        level = candidate.get("stage")
                        prompt = runner.stage_files(project).get(level)
                        if prompt is None or not prompt.read_text().strip():
                            raise HTTPException(409, f"{name}/{candidate['name']} needs stage{level}.txt in the private project before starting")
                    runner.safe_id(candidate["name"])
                    queue.append((name, candidate["name"]))
        if not queue:
            raise HTTPException(400, "Select at least one candidate")
        state = dict(id=uuid4().hex, status="running", started=now(), phase="Queued",
                     scheme=scheme, completed=0, total=runs * len(queue), rounds=runs, recent=[])
        state["queue_size"] = len(queue)
        set_mode(state, mode, runs)
        _save(state)
        _cancel_loop = _cancel_candidate = False
        _active = True
        try:
            threading.Thread(target=_execute, args=(copy.deepcopy(state), queue), daemon=True).start()
        except RuntimeError:
            _active = False
            raise
        return state


def _execute(state, candidates, position=0):
    global _active, _cancel_loop, _cancel_candidate
    def update(**fields):
        with _guard:
            if _cancel_loop and fields.get("status") not in ("cancelled", "failed"):
                raise LoopCancelled()
            state.update(_read())
            state.update(fields)
            _save(state)
    try:
        while True:
            with _guard:
                state.update(_read())
                if state["total"] is not None and position >= state["total"]:
                    update(status="finished_with_skips" if state.get("skipped") else "succeeded",
                           phase="Finished", finished=now())
                    break
                iteration, slot = divmod(position, len(candidates))
                iteration += 1
                position += 1
                name, cand = candidates[slot]
                update(round=iteration, position=position, project=name, candidate=cand, model=None,
                       phase="Preparing", step_started=now(), stage=None, output=None, log_url=None)
                if _cancel_loop:
                    raise LoopCancelled()
                project = runner.load_project(name)
                candidate = next((c for c in project["candidates"] if c["name"] == cand), None)
                if candidate is None:
                    raise HTTPException(409, f"Candidate {name}/{cand} is no longer configured")
                repo = results.private_repo(project)
                workspace = runner.child(project["roots"]["workspace"], candidate["workspace"])
                before = results.inventory(workspace)
                started, proc = runner.start_candidate(name, cand, project_snapshot=project, scheme=state.get("scheme", False))
                platform = started.get("platform", "pi")
                update(phase="Running Vibe" if platform == "vibe" else "Running Pi", platform=platform,
                       access=candidate.get("stage_access", {}).get(str(candidate.get("stage")), "litellm_api"), model=started.get("model", candidate["model"]), stage=started["stage"], log_url="/api/logs/" + started["log"])
            code = proc.wait()
            with _guard:
                if _cancel_loop:
                    raise LoopCancelled()
                if _cancel_candidate:
                    _cancel_candidate = False
                    update(phase="Candidate cancelled", skipped=state.get("skipped", 0) + 1,
                           last_cancelled={"candidate": cand, "round": iteration})
                    continue
                update(phase="Collecting output" if not code else f"{platform.title()} failed")
            if code:
                detail = runner.model_error(runner.DATA / "logs" / started["log"])
                raise HTTPException(502, detail or f"Pi or container cleanup exited with code {code}.")
            run_id = f"{state['id']}-{iteration:03d}"
            meta = dict(project=name, candidate=cand, model=started.get("model", candidate["model"]), stage=started["stage"],
                        started=started["started"], finished=now(), round=iteration)
            directory, count = results.snapshot(workspace, before, repo, name, cand, run_id, meta)
            update(phase="Publishing to GitHub", output=str(directory))
            sha = results.publish_snapshot(repo, directory)
            entry = dict(candidate=cand, round=iteration, files=count, commit=sha, path=str(directory))
            update(completed=state["completed"]+1, recent=(state["recent"]+[entry])[-10:])
    except LoopCancelled:
        update(status="cancelled", phase="Cancelled", finished=now())
    except Exception as exc:
        logging.exception("Benchmark loop failed")
        detail = exc.detail if isinstance(exc, HTTPException) else "Runner operation failed. See the runner journal."
        update(status="failed", detail=detail, finished=now())
    finally:
        with _guard:
            _active = False

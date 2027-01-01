"""Schedule selected candidates and track their individual run states."""
import copy
from datetime import datetime, timezone
import json
import logging
import os
import threading
import time
from uuid import uuid4

from fastapi import HTTPException

from . import runner, results, audit, oneshot, checker_config

_guard = threading.RLock()
_changed = threading.Condition(_guard)
_git = threading.Lock()
_cancelled_logs = set()
_retiring = None
_cancel_loop = False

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


def parallel_limit(state):
    return state.get("once_limit") or runner.runtime()["max_containers"]


def status():
    with _guard:
        state = _read()
        if state["status"] == "running" and not _active:
            state.update(status="interrupted", detail="Runner restarted. Check the last candidate before retrying.")
            _save(state)
        if state["status"] == "running":
            current = parallel_limit(state)
            extra = 0 if _cancel_loop or state.get("failure") else max(0, len(upcoming(state, 100)) - len(upcoming(state, current)))
            state["capacity"] = {"current": current, "maximum": min(100, current + extra),
                                 "default": runner.runtime()["max_containers"]}
        return state


def settings(name, cand, stage=None, reset=False):
    with _guard:
        if reset and _active:
            raise HTTPException(409, "Wait for the current loop to finish before resetting a session")
        return runner.configure_candidate(name, cand, stage, reset)


def cancel(loop_id, scope, log_url=None):
    global _cancel_loop
    if scope == "direct":
        if loop_id != "direct" or not log_url:
            raise HTTPException(400, "Provide the exact direct run log URL")
        job = next((job for job in runner.health()["running"]
                    if job["log_url"] == log_url and job.get("can_cancel_direct")), None)
        if not job:
            raise HTTPException(409, "Direct run has changed")
        runner.stop_candidate(job["candidate"], job["log"], direct=True)
        return {"status": "cancelling", "log_url": log_url}
    with _guard:
        state = _read()
        if not _active or state["id"] != loop_id or state["status"] != "running":
            raise HTTPException(409, "Loop is no longer active")
        jobs = state.get("active_runs", [])
        if scope not in ("loop", "candidate"):
            raise HTTPException(400, "Invalid cancellation scope")
        if scope == "candidate":
            jobs = [job for job in jobs if job.get("log_url") == log_url and log_url
                    and job["phase"] in ("Running Pi", "Running Vibe", "Running Hermes")]
            if len(jobs) != 1:
                raise HTTPException(409, "Candidate run has changed")
        if scope == "loop":
            _cancel_loop = True
            state["cancelling"] = "loop"
        for job in jobs:
            if job["phase"] in ("Running Pi", "Running Vibe", "Running Hermes"):
                if _retiring and job["log_url"] == _retiring.log:
                    _retiring.cancel()
                else:
                    runner.stop_candidate(job["candidate"], job["log_url"].rsplit("/", 1)[1])
                _cancelled_logs.add(job["log_url"])
                state["cancelled_logs"] = sorted(_cancelled_logs)
        _changed.notify_all()
        _save(state)
        return state


def change_mode(loop_id, mode, runs, remaining=False):
    with _guard:
        state = _read()
        if (not _active or state.get("id") != loop_id or state["status"] != "running"
                or _cancel_loop or state.get("queue_size") == 0):
            raise HTTPException(409, "Loop is no longer available")
        if state.get("stage_range") and not (remaining and mode == "loop" and runs == 0):
            raise HTTPException(409, "Finish the active stage sequence before changing modes")
        if remaining and mode == "loop" and type(runs) is int and runs == 0:
            # The cursor counts dispatched slots, including every active worker.
            # Freeze it under the scheduler lock without interrupting publication.
            total = state.get("position", 0)
            state.update(mode="loop", total=total,
                         rounds=max(1, (total + state["queue_size"] - 1) // state["queue_size"]))
        else:
            set_mode(state, mode, runs)
            if remaining and mode == "loop":
                state["total"] = max(1, state.get("position", 0)) + runs
                state["rounds"] = (state["total"] + state["queue_size"] - 1) // state["queue_size"]
        _save(state)
        _changed.notify_all()
        return state


def continue_completed(loop_id, mode, turns):
    """Continue the last single-candidate run only after its successful commit."""
    global _active, _cancel_loop
    with _guard:
        state = _read()
        if (state.get("id") != loop_id or state.get("status") != "succeeded"
                or state.get("completed") != 1 or state.get("total") != 1
                or "mode" in state or _active):
            raise HTTPException(409, "Completed run has changed")
        if mode not in ("loop", "infinite") or type(turns) is not int or not 0 <= turns <= 100:
            raise HTTPException(400, "Invalid continuation")
        project = runner.load_project(state["project"])
        candidate = next((c for c in project["candidates"] if c["name"] == state["candidate"]), None)
        if candidate is None:
            raise HTTPException(409, "Candidate no longer exists")
        require_model(candidate)
        queue = [(state["project"], state["candidate"])]
        state.pop("finished", None)
        state.update(status="running", phase="Queued", mode=mode, queue_size=1,
                     rounds=1 + turns, total=None if mode == "infinite" else 1 + turns)
        _save(state)
        _active, _cancel_loop = True, False
        threading.Thread(target=_execute, args=(copy.deepcopy(state), queue, 1), daemon=True).start()
        return state


def set_mode(state, mode, runs):
    if mode not in ("once", "loop", "infinite") or type(runs) is not int or not 1 <= runs <= 100:
        raise HTTPException(400, "Select a run mode and 1 to 100 rounds")
    state.pop("once_limit", None)
    state.update(mode=mode, rounds=runs)
    if mode == "once":
        # Finish one round of selected candidates, including any already running.
        size = state["queue_size"]
        state["rounds"] = max(1, (state.get("position", 0) + size - 1) // size)
        state["total"] = state["rounds"] * size
    elif mode == "infinite":
        state["total"] = None
    else:
        state["total"] = runs * state["queue_size"]


def require_model(candidate, stage=None):
    runner.require_enabled(candidate)
    level = candidate.get("stage", 0) if stage is None else stage
    if candidate.get("model") == "" and not candidate.get("stage_model", {}).get(str(level)):
        raise HTTPException(409, f"{candidate['name']} needs a model for stage {level}")


def start(runs, projects, commit=True, candidates=None, scheme=False, mode="loop", stage_range=None):
    if stage_range is not None:
        first, last = stage_range.get("first"), stage_range.get("last")
        if (mode != "loop" or type(first) is not int or type(last) is not int
                or not 0 <= first <= last or last - first >= 100):
            raise HTTPException(400, "Choose an ascending range of up to 100 stages in Loop mode")
        runs = last - first + 1
    global _active, _cancel_loop
    if type(runs) is not int or not 1 <= runs <= 100 or not isinstance(projects, list) or not projects:
        raise HTTPException(400, "Select a project and 1 to 100 rounds")
    if commit is not True:
        raise HTTPException(400, "Each loop includes a private Git commit")
    if candidates is not None and (not isinstance(candidates, dict) or set(candidates) != set(projects)):
        raise HTTPException(400, "Select candidates for each project")
    with _guard:
        if _active:
            raise HTTPException(409, "Another loop is already running")
        deselected = _read().get("deselected", [])
        queue = []
        durable = True
        for name in dict.fromkeys(projects):
            project = runner.load_project(name)
            project_durable = oneshot.enabled(project)
            available = {candidate["name"] for candidate in project["candidates"]}
            wanted = {c["name"] for c in project["candidates"] if c.get("enabled", True)}
            wanted -= {item["candidate"] for item in deselected if item["project"] == name}
            if candidates is not None:
                selection = candidates[name]
                if not isinstance(selection, list) or not selection or not all(isinstance(s, str) and s in available for s in selection):
                    raise HTTPException(400, "Invalid candidate selection")
                wanted = set(selection)
            for candidate in project["candidates"]:
                if candidate["name"] in wanted:
                    if not project_durable:
                        durable = durable and not stage_range and checker_config.effective(
                            name, candidate["name"], candidate.get("stage", 0))["enabled"]
                    if not stage_range:
                        require_model(candidate)
                    if stage_range:
                        files = runner.stage_files(project)
                        planned = runner.planned_stages(candidate)
                        for level in range(first, last + 1):
                            if checker_config.effective(name, candidate["name"], level)["enabled"]:
                                raise HTTPException(409, "Checked candidates require manual stage selection")
                            if level not in planned:
                                raise HTTPException(409, f"Add stage {level} to the plan for {name}/{candidate['name']} first")
                            require_model(candidate, level)
                            if (level not in files
                                    or not files[level].read_text().strip()):
                                raise HTTPException(409, f"{name}/{candidate['name']} needs an enabled stage{level}.txt")
                    elif project.get("stages_dir"):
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
        state["durable"] = durable
        if stage_range:
            state["stage_range"] = stage_range
        state["queue_size"] = len(queue)
        state["queue"] = queue
        state["deselected"] = deselected
        reselect(state, queue)
        set_mode(state, mode, runs)
        _save(state)
        _cancel_loop = False
        _active = True
        try:
            threading.Thread(target=_execute, args=(copy.deepcopy(state), queue), daemon=True).start()
        except RuntimeError:
            _active = False
            _changed.notify_all()
            raise
        return state


def upcoming(state, maximum):
    """Return immediately runnable queue positions in order."""
    queue = state.get("queue", [])
    active = state.get("active_runs", [])
    busy = {job["candidate"] for job in active}
    owned_logs = {job.get("log_url") for job in active}
    external = [job for job in runner.health()["running"] if job["log_url"] not in owned_logs]
    busy.update(job["candidate"] for job in external)
    slots = maximum - len(active) - len(external)
    position = state.get("position", 0)
    ready = []
    while queue and len(ready) < slots and (state["total"] is None or position < state["total"]):
        project, candidate = queue[position % len(queue)]
        if candidate in busy:
            break
        ready.append((project, candidate))
        busy.add(candidate)
        position += 1
    return ready


def reselect(state, pairs):
    selected = set(map(tuple, pairs))
    state["deselected"] = [item for item in state.get("deselected", [])
                           if (item["project"], item["candidate"]) not in selected]


def remove_from_queue(state, target):
    """Remove unissued turns while preserving the next turn and existing slot IDs."""
    queue = state["queue"]
    cursor = state.get("position", 0) % len(queue)
    state.setdefault("position", 0)
    rotation = [pair for pair in queue[cursor:] + queue[:cursor] if tuple(pair) != target]
    offset = state["position"] % len(rotation) if rotation else 0
    state["queue"] = rotation[-offset:] + rotation[:-offset] if offset else rotation
    state["queue_size"] = len(rotation)
    if state["total"] is not None:
        # Only remove this plot's unissued slots. An active peer may
        # already have started the next round by the time this failure arrives.
        left = max(0, state["total"] - state["position"])
        cycles, tail = divmod(left, len(queue))
        order = queue[cursor:] + queue[:cursor]
        state["total"] -= cycles + sum(tuple(pair) == target for pair in order[:tail])


def withdraw(state, job):
    target = (job["project"], job["candidate"])
    remove_from_queue(state, target)
    state.setdefault("deselected", []).append(dict(project=target[0], candidate=target[1],
                                                   event=f"{state['id']}:{job['slot']}"))


def enroll(state, additions):
    """Put new candidates next in line while preserving the previous rotation."""
    queue = list(state["queue"])
    cursor = state["position"] % len(queue)
    reselect(state, additions)
    rotation = additions + queue[cursor:] + queue[:cursor]
    offset = state["position"] % len(rotation)
    state["queue"] = rotation[-offset:] + rotation[:-offset] if offset else rotation
    state["queue_size"] = len(rotation)
    if state["total"] is not None:
        state["total"] += len(additions)
        state["rounds"] = max(state["rounds"], (state["total"] + len(rotation) - 1) // len(rotation))


def edit_waiting(state, waiting, maximum, preview, expected):
    """Replace only the unstarted suffix of a single round under the scheduler lock."""
    cursor = state["position"]
    queue = state["queue"]
    if state["mode"] != "once" or state["rounds"] != 1 or cursor > len(queue):
        raise HTTPException(409, "The run mode changed. Reload the candidate list.")
    if maximum < len(state.get("active_runs", [])):
        raise HTTPException(409, "Running candidates must keep their slots")
    fixed = queue[:cursor]
    seen = set(map(tuple, fixed))
    for name, cand in waiting:
        if (name, cand) in seen:
            raise HTTPException(409, "Candidate already started or selected twice")
        seen.add((name, cand))
        project = runner.load_project(runner.safe_id(name))
        candidate = next((c for c in project["candidates"] if c["name"] == cand), None)
        if candidate is None:
            raise HTTPException(409, "Candidate selection has changed")
        require_model(candidate)
        if project.get("stages_dir"):
            prompt = runner.stage_files(project).get(candidate.get("stage"))
            if not prompt or not prompt.read_text().strip():
                raise HTTPException(409, f"Missing stage prompt for {name}/{cand}")
    updated = fixed + [list(pair) for pair in waiting]
    if not updated:
        raise HTTPException(409, "At least one candidate is required")
    offer = dict(loop=state["id"], previous=parallel_limit(state), maximum=maximum,
                 position=cursor, previous_queue=queue, queue=updated)
    state.update(queue=updated, queue_size=len(updated), total=len(updated), once_limit=maximum)
    offer["jobs"] = [list(pair) for pair in upcoming(state, maximum)]
    if preview:
        return offer
    if expected != offer:
        raise HTTPException(409, "The queue changed. Review the candidate list again.")
    reselect(state, waiting)
    _save(state)
    _changed.notify_all()
    return {"max_containers": maximum}


def capacity(maximum, preview=False, expected=None, additions=(), loop_id=None, waiting=None):
    if type(maximum) is not int or not 1 <= maximum <= 100:
        raise HTTPException(400, "Choose between 1 and 100 parallel runs")
    with _changed:
        state = _read()
        running = state["status"] == "running" and _active
        current = parallel_limit(state) if running else runner.runtime()["max_containers"]
        if running and state.get("stage_range") and (waiting is not None or additions):
            raise HTTPException(409, "Stage sequences use a fixed selection")
        if waiting is not None:
            if (not running or state["id"] != loop_id or _cancel_loop or state.get("failure")
                    or additions):
                raise HTTPException(409, "Run has changed")
            return edit_waiting(state, waiting, maximum, preview, expected)
        if running and maximum < current:
            raise HTTPException(409, "Only increases are available during a loop")
        if additions:
            if not running or state["id"] != loop_id or not state["queue"] or _cancel_loop or state.get("failure"):
                raise HTTPException(409, "Run has changed")
            known = {tuple(pair) for pair in state["queue"]}
            for name, cand in additions:
                project = runner.load_project(runner.safe_id(name))
                candidate = next((c for c in project["candidates"] if c["name"] == cand), None)
                if (name, cand) in known or candidate is None:
                    raise HTTPException(409, "Candidate selection has changed")
                require_model(candidate)
                known.add((name, cand))
            enroll(state, list(additions))
        jobs = upcoming(state, maximum) if running and (maximum > current or additions) and not _cancel_loop and not state.get("failure") else []
        if state.get("mode") != "infinite" and additions and not {tuple(pair) for pair in additions} <= set(jobs):
            raise HTTPException(409, "Select only candidates that fit the available slots")
        if running and maximum > current and len(jobs) < maximum - current:
            raise HTTPException(409, "There are no more selected candidates ready to run")
        offer = dict(loop=state.get("id") if running else None, previous=current, maximum=maximum,
                     jobs=[list(job) for job in jobs], additions=[list(pair) for pair in additions])
        if preview:
            return offer
        if expected != offer and (expected is not None or jobs):
            raise HTTPException(409, "The queue changed. Review the parallel run count again.")
        if maximum != current:
            if running and state.get("once_limit"):
                state["once_limit"] = maximum
            else:
                runner.save_runtime({"max_containers": maximum})
        if additions or (running and state.get("once_limit")):
            _save(state)
        _changed.notify_all()
        return {"max_containers": maximum}


def recover():
    """Reconnect to user jobs before the first socket request can start another loop."""
    global _active, _cancel_loop
    with _changed:
        state = _read()
        handles = oneshot.recover(state)
        if state.get("status") != "running" or not state.get("durable"):
            return
        _active = True
        _cancel_loop = state.get("cancelling") == "loop"
        _cancelled_logs.update(state.get("cancelled_logs", []))
        threading.Thread(target=_execute, args=(state, state["queue"], state.get("position", 0), handles),
                         daemon=True).start()


def _execute(state, candidates, position=0, recovered=None):
    global _active
    active = {job["slot"]: job for job in state.get("active_runs", [])} if recovered is not None else {}
    rounds_by_candidate = state.setdefault("candidate_rounds", {})
    state.update(queue=candidates, position=position)
    failure = state.get("failure")

    def persist(*, withdrawn=None, **fields):
        disk = _read()
        for key in ("total", "rounds", "mode", "cancelling", "queue", "queue_size", "deselected"):
            if key in disk:
                state[key] = disk[key]
        state["once_limit"] = disk.get("once_limit")
        state["active_runs"] = list(active.values())
        state["cancelled_logs"] = sorted(_cancelled_logs)
        if active:
            state.pop("checker", None)
            state.update(next(iter(active.values())))
        state.update(fields)
        if withdrawn is not None:
            withdraw(state, withdrawn)
        _save(state)

    def observe(job, handle):
        row = handle.state
        with _changed:
            job.update({k: row["settings"][k] for k in ("model", "platform", "stage", "access", "thinking")})
            job["blender_mcp"] = row["settings"].get("blender_mcp", False)
            job.update(unit=row["unit"], log_url="/api/logs/" + row["run_id"] + ".log",
                       step_started=row["started"], phase=row["phase"])
            persist()

        def progress(phase, detail):
            with _changed:
                job.update(phase=phase, collection_progress=detail)
                persist()

        code = handle.wait(progress)
        with _changed:
            if _cancel_loop:
                return
            if job["log_url"] in _cancelled_logs:
                return
            if handle.state.get("checker"):
                job["checker"] = handle.state["checker"]
                state["checker"] = job["checker"]
                if handle.state.get("publication_error"):
                    raise HTTPException(502, handle.state["publication_error"])
            if code:
                job.update(phase=handle.state["phase"])
                raise HTTPException(502, handle.state.get("detail", "User OneShot failed."))
            entry = handle.state["entry"]
            job["output"] = entry["path"]
            return entry

    def perform(job, restoring=False):
        nonlocal failure
        name, cand = job["project"], job["candidate"]
        reason = None
        audit_id = None
        entry_to_commit = None
        managed = False
        try:
            if restoring:
                handle = recovered.get(job["slot"])
                if handle:
                    audit_id = handle.state["run_id"]
                    managed = True
                    entry_to_commit = observe(job, handle)
                    return
                if job.get("log_url"):
                    raise HTTPException(409, "Run record unavailable. The agent will not be started twice.")
            predecessor = _retiring
            if predecessor and job["slot"] == 1:
                predecessor.observe(job, persist)
                with _changed:
                    if not _cancel_loop and job["log_url"] not in _cancelled_logs:
                        state["completed"] += 1
                        state["recent"] = (state["recent"] + predecessor.recent)[-10:]
                    elif not _cancel_loop:
                        state["skipped"] = state.get("skipped", 0) + 1
                return
            project = runner.load_project(name)
            candidate = next((c for c in project["candidates"] if c["name"] == cand), None)
            if candidate is None:
                raise HTTPException(409, f"Candidate {name}/{cand} is no longer configured")
            if span := state.get("stage_range"):
                project = copy.deepcopy(project)
                candidate = next(c for c in project["candidates"] if c["name"] == cand)
                level = span["first"] + job["round"] - 1
                if level > span["last"] or level not in runner.planned_stages(candidate):
                    raise HTTPException(409, "Scheduled stage is no longer available")
                candidate["stage"] = level
            checked = checker_config.effective(name, cand, candidate.get("stage", 0))["enabled"]
            if oneshot.enabled(project) or checked:
                with _changed:
                    if _cancel_loop:
                        return
                    started, handle = runner.start_candidate(name, cand, project_snapshot=project,
                        scheme=state.get("scheme", False), assignment=dict(loop_id=state["id"],
                        round=job["round"], slot=job["slot"]), sequence=bool(span), expected_check=checked)
                    audit_id = started["run_id"]
                    job.update(log_url="/api/logs/" + started["log"], unit=started["unit"])
                    persist()
                managed = True
                entry_to_commit = observe(job, handle)
                return
            workspace = runner.child(project["roots"]["workspace"], candidate["workspace"])
            with _git, oneshot.git_lock():
                repo = None if predecessor and not predecessor.done.is_set() else results.private_repo(project)
            before = results.inventory(workspace)
            with _changed:
                if _cancel_loop:
                    return
                started, proc = runner.start_candidate(name, cand, project_snapshot=project,
                                                       scheme=state.get("scheme", False))
                audit_id = started.get("run_id")
                audit.record(audit_id, "settings", "Loop assignment", "recorded", round=job["round"], loop_id=state["id"])
                platform = started.get("platform", "pi")
                job.update(phase={"hermes": "Running Hermes", "vibe": "Running Vibe"}.get(platform, "Running Pi"),
                           platform=platform, blender_mcp=started.get("blender_mcp", False),
                           access=candidate.get("stage_access", {}).get(str(candidate.get("stage")), candidate.get("default_access", "litellm_api")),
                           model=started.get("model", candidate["model"]), stage=started["stage"],
                           log_url="/api/logs/" + started["log"])
                persist()
            code = proc.wait()
            with _changed:
                if _cancel_loop:
                    return
                if job["log_url"] in _cancelled_logs:
                    state["skipped"] = state.get("skipped", 0) + 1
                    return
                if code:
                    detail = runner.model_error(runner.DATA / "logs" / started["log"])
                    # The worker may have failed before the agent even launched.
                    if audit_id:
                        try:
                            phase = audit.page(audit_id, limit=1)["summary"].get("failed_phase")
                            if phase:
                                job["phase"] = phase
                        except (OSError, ValueError):
                            pass
                    raise HTTPException(502, detail or f"{job['phase']} exited with code {code}.")
                audit.record(audit_id, "phase", "Collecting output", "started")
                job.update(phase="Collecting output", collection_progress="Waiting for access to the private repository.")
                persist()
            run_id = f"{state['id']}-{job['round']:03d}"
            meta = dict(project=name, candidate=cand, model=job["model"], stage=job["stage"],
                        started=started["started"], finished=now(), round=job["round"])
            if repo is None:
                predecessor.done.wait()
            with _git, oneshot.git_lock():
                if repo is None:
                    repo = results.private_repo(project, sync=False)
                with _changed:
                    job["collection_progress"] = "Checking the workspace for new and changed files."
                    persist()
                last_report = 0.0

                def progress(copied, total):
                    nonlocal last_report
                    current = time.monotonic()
                    if copied not in (0, total) and current - last_report < 1:
                        return
                    last_report = current
                    with _changed:
                        job["collection_progress"] = f"Copied {copied} of {total} changed files."
                        persist()

                directory, count = results.snapshot(workspace, before, repo, name, cand, run_id, meta, progress=progress)
                with _changed:
                    job.update(phase="Publishing to GitHub", output=str(directory))
                    persist()
                audit.record(audit_id, "phase", "Publishing to GitHub", "started", file_count=count)
                sha = results.publish_snapshot(repo, directory)
                audit.record(audit_id, "publication", "Private Git commit " + sha[:12], "published", commit=sha)
            with _changed:
                entry = dict(candidate=cand, round=job["round"], files=count, commit=sha, path=str(directory))
                state["completed"] += 1
                state["recent"] = (state["recent"] + [entry])[-10:]
        except Exception as exc:
            logging.exception("Benchmark candidate failed")
            with _changed:
                reason = exc.detail if isinstance(exc, HTTPException) else "Candidate failed. See the runner journal."
                state.setdefault("failed_runs", []).append({**job, "detail": reason})

        finally:
            with _changed:
                if _retiring and job["slot"] == 1:
                    _retiring.done.set()
                cancelled = job.get("log_url") in _cancelled_logs
                if cancelled or _cancel_loop:
                    audit.record(audit_id, "outcome", "Cancellation requested", "cancelled", cancelled=True)
                elif reason:
                    audit.record(audit_id, "outcome", job["phase"], "failed", failed_phase=job["phase"])
                # Save the receipt and retire its slot in the same scheduler write.
                if managed and not _cancel_loop:
                    if cancelled:
                        state["skipped"] = state.get("skipped", 0) + 1
                    elif entry_to_commit:
                        state["completed"] += 1
                        state["recent"] = (state["recent"] + [entry_to_commit])[-10:]
                _cancelled_logs.discard(job.get("log_url"))
                del active[job["slot"]]
                remove = not _cancel_loop and (reason is not None or
                    (cancelled and (_read().get("mode") == "infinite" or "stage_range" in state)))
                if reason and job.get("checker", {}).get("status") in ("rejected", "no_change"):
                    remove = job["checker"]["stop"]
                if reason is not None:
                    state["skipped"] = state.get("skipped", 0) + 1
                persist(withdrawn=job if remove else None)
                if remove and not state["queue"] and (not state["completed"] or state["total"] is None):
                    failure = reason or "No candidates remain in this loop."
                _changed.notify_all()

    with _changed:
        try:
            persist()
            for existing in list(active.values()):
                threading.Thread(target=perform, args=(existing, True), daemon=True).start()
            while True:
                persist()
                ready = [] if _cancel_loop or failure else upcoming(state, parallel_limit(state))
                for name, cand in ready:
                    position = state["position"]
                    key = f"{name}/{cand}"
                    rounds_by_candidate[key] = rounds_by_candidate.get(key, 0) + 1
                    job = dict(slot=position + 1, project=name, candidate=cand, round=rounds_by_candidate[key],
                               phase="Preparing", step_started=now(), log_url=None, stage=None, model=None, output=None)
                    active[position + 1] = job
                    state["position"] += 1
                    # Persist the slot before dispatch. Recovery matches it to its immutable run record.
                    persist()
                    try:
                        threading.Thread(target=perform, args=(job,), daemon=True).start()
                    except RuntimeError:
                        del active[position + 1]
                        failure = "Cannot start candidate worker"
                        break
                persist()
                if not active:
                    if state["queue"] and not failure and not _cancel_loop and (state["total"] is None or state["position"] < state["total"]):
                        _changed.wait(timeout=1)
                        continue
                    break
                _changed.wait()
            outcome = ("cancelled" if _cancel_loop else "failed" if failure else
                       "finished_with_skips" if state.get("skipped") else "succeeded")
            persist(status=outcome, phase="Cancelled" if _cancel_loop else "Failed" if failure else "Finished",
                    detail=failure, finished=now())
        finally:
            _active = False
            _changed.notify_all()

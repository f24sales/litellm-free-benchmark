"""A durable run record and one rootless systemd unit per candidate launch."""
from contextlib import contextmanager, ExitStack
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from fastapi import HTTPException

from . import audit, candidate_job, results, runner


def enabled(project):
    if "execution" not in project:
        return False
    config = project["execution"]
    flags = {"user", "collect", "resume_monitoring"}
    if (not isinstance(config, dict) or set(config) != flags | {"type"}
            or config["type"] != "systemd-oneshot" or any(config[k] is not True for k in flags)
            or project.get("remove_container_after_run") is not True):
        raise HTTPException(409, "Expected a disposable user OneShot with collection and monitoring enabled")
    return True


def write(path, data):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


@contextmanager
def git_lock():
    """Serialize Git operations across independent units, including direct launches."""
    runner.DATA.mkdir(parents=True, exist_ok=True)
    with (runner.DATA / "benchmark-git.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def unit_alive(unit):
    result = subprocess.run(["systemctl", "--user", "show", "-p", "LoadState", "-p", "ActiveState", unit],
                            text=True, capture_output=True, timeout=10)
    # A user bus outage is not proof of completion.
    if "LoadState=not-found" in result.stdout:
        return False
    return result.returncode != 0 or not ({"ActiveState=inactive", "ActiveState=failed"} & set(result.stdout.splitlines()))


class Handle:
    """Track a service by immutable launch ID, even after the broker exits."""
    def __init__(self, path):
        self.path = path
        self.last_check = 0
        self.state = self.read()

    def read(self):
        return json.loads(self.path.read_bytes())

    def poll(self):
        if "exit_code" in self.state:
            return self.state["exit_code"]
        self.state = self.read()
        if "exit_code" not in self.state and time.monotonic() - self.last_check > 15:
            self.last_check = time.monotonic()
            try:
                if not unit_alive(self.state["unit"]):
                    finalize(self.path, "Unit ended without a completion record")
                    self.state = self.read()
            except (OSError, subprocess.TimeoutExpired):
                pass
        return self.state.get("exit_code")

    def wait(self, changed):
        phase = None
        while self.poll() is None:
            current = (self.state["phase"], self.state.get("collection_progress"))
            if current != phase:
                changed(*current)
                phase = current
            time.sleep(1)
        return self.state["exit_code"]

    def stop(self):
        if self.poll() is not None:
            return
        if self.state["phase"] in ("Collecting output", "Publishing to GitHub"):
            raise HTTPException(409, "The agent has finished. Publication is in progress.")
        result = subprocess.run(["systemctl", "--user", "stop", self.state["unit"]], capture_output=True, timeout=120)
        if result.returncode and self.poll() is None:
            raise HTTPException(502, "Cannot stop the candidate service")


def launch(plan, project, candidate, log, started, settings, assignment, *, checker=None, recheck=None):
    directory = runner.DATA / "oneshots"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (log.stem + ".json")
    project_name, name = runner.safe_id(project["name"]), runner.safe_id(candidate["name"])
    unit = f"benchmark-{project_name}-{log.stem}.service"
    if len(unit) > 255 or not audit.RUN.fullmatch(log.stem):
        raise HTTPException(409, "Invalid benchmark unit name")
    runtime = "benchmark-pi-" + plan[0]
    state = dict(unit=unit, run_id=log.stem, candidate=name, container=plan[0], settings=dict(settings, unit=unit),
                 started=started.isoformat(), direct=assignment is None, phase="Preparing",
                 assignment=assignment or dict(loop_id=uuid4().hex, round=1, slot=1))
    if checker:
        state["checking"] = True
        state["judge_model"] = checker["model"]
    # Only the worker reads the private plan. No prompt or bearer in the command line.
    write(path.with_suffix(".plan"), dict(plan=plan[:5], candidate=candidate, checker=checker, recheck=recheck,
          roots={k: project["roots"][k] for k in ("workspace", "git")},
          ephemeral=runner.session_mode(project) == "ephemeral", podman=runner.PODMAN))
    write(path, state)
    log.with_suffix(".event").write_text(f"{state['started']} started {settings['stage']}\n")
    audit.record(log.stem, "settings", "User OneShot", "recorded", unit=unit, **state["assignment"])
    command = [
        "systemd-run", "--user", "--collect", "--no-block", "--quiet", "--service-type=oneshot",
        "--unit", unit, "--working-directory", str(runner.ROOT),
        "-p", "TimeoutStartSec=infinity", "-p", "UMask=0077", "-p", "RuntimeDirectory=" + runtime,
        "-p", "RuntimeDirectoryMode=0700", "-p", "StandardOutput=null" if checker else "StandardOutput=append:" + str(log),
        "-p", "StandardError=inherit", "--setenv=ORCHESTRATOR_DATA=" + str(runner.DATA),
        "--setenv=ORCHESTRATOR_PROJECTS=" + str(runner.PROJECTS),
        "--setenv=BENCHMARK_AUDIT_DIR=" + str(audit.ROOT),
        "-p", f"ExecStopPost={sys.executable} -m app.oneshot finalize {log.stem}",
        "--", sys.executable, "-m", "app.oneshot", "run", log.stem,
    ]
    if checker:
        command[1:1] = ["-p", "EnvironmentFile=-" + str(runner.DATA.resolve() / "checker.env")]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        if not unit_alive(unit):
            finalize(path, "User OneShot launch failed")
            raise HTTPException(502, "Could not launch user OneShot") from None
    return Handle(path)


def recover(active):
    """Match the persisted slot even if the broker died before saving the log URL."""
    handles = {}
    wanted = {(active["id"], job["slot"]) for job in active.get("active_runs", [])} if active.get("status") == "running" else set()
    for path in (runner.DATA / "oneshots").glob("*.json"):
        handle = Handle(path)
        row = handle.state
        key = (row["assignment"]["loop_id"], row["assignment"]["slot"])
        if not row["direct"] and key in wanted:
            handles[key[1]] = handle
        if handle.poll() is not None:
            continue
        settings = row["settings"]
        runner._running[row["candidate"]] = dict(proc=handle, settings=settings, project=settings["project"],
            container=row["container"], disposable=True, direct=row["direct"],
            stage=int(settings["stage"][5:-4]), started=datetime.fromisoformat(row["started"]),
            log=str(runner.DATA / "logs" / (row["run_id"] + ".log")))
    return handles


def run(path):
    row = json.loads(path.read_bytes())
    run_id = row["run_id"]
    def update(**fields):
        row.update(fields)
        write(path, row)

    stack = ExitStack()
    try:
        payload = path.with_suffix(".plan")
        spec = json.loads(payload.read_bytes())
        payload.unlink()
        item, settings, assignment = spec["candidate"], row["settings"], row["assignment"]
        name = settings["project"]
        project = dict(name=name, roots=spec["roots"])
        workspace = runner.child(spec["roots"]["workspace"], item["workspace"])
        if spec.get("checker"):
            from . import checker, checker_store
            store = stack.enter_context(checker_store.locked(checker_store.directory(name, item["name"])))
        with git_lock():
            repo = results.private_repo(project)
        before = results.inventory(workspace)
        phase = {"hermes": "Running Hermes", "vibe": "Running Vibe"}.get(settings["platform"], "Running Pi")
        update(phase="Checking delivery" if spec.get("recheck") else phase)
        if spec.get("checker"):
            verdict, delivery = checker.execute(store, spec, workspace, row, update)
            audit.record(run_id, "checker", "Checker decision", verdict["status"], checker=verdict)
            update(checker=verdict)
            if verdict["status"] != "accepted":
                update(detail=verdict["reason"], result_code=1)
                return 1
            if delivery["scene"]:
                from .gallery_publish import publish_pass
                source = workspace / delivery["scene"]
                publish_pass(name + "/" + item["name"], settings["stage"], settings["model"], source,
                             {v: source.with_name(f"{source.stem}_{v}.png") for v in delivery["views"]})
            code = 0
        else:
            code = candidate_job.execute(spec["podman"], spec["plan"], spec["ephemeral"], run_id)
        if code:
            reason = runner.model_error(runner.DATA / "logs" / (run_id + ".log"))
            update(detail=reason or f"{row['phase']} exited with code {code}.", result_code=code)
            return code
        if settings["stage"] == "stage0.txt":
            from .gallery_job import completed_plan
            completed_plan(name, project, item)
        update(phase="Collecting output", collection_progress="Waiting for the private repository.")
        audit.record(run_id, "phase", row["phase"], "started")
        number = assignment["round"]
        target = f"{assignment['loop_id']}-{number:03d}"
        meta = dict(project=name, candidate=item["name"], model=settings["model"], stage=settings["stage"],
                    started=row["started"], finished=audit.now(), round=number)
        if "checker" in row:
            meta["checker"] = row["checker"]
        last = 0
        def progress(done, total):
            nonlocal last
            if done in (0, total) or time.monotonic() - last >= 1:
                last = time.monotonic()
                update(collection_progress=f"Copied {done} of {total} changed files.")

        with git_lock():
            directory, count = results.snapshot(workspace, before, repo, name, item["name"], target, meta, progress)
            update(phase="Publishing to GitHub", output=str(directory), collection_progress=None)
            audit.record(run_id, "phase", row["phase"], "started", file_count=count)
            sha = results.publish_snapshot(repo, directory)
            audit.record(run_id, "publication", "Private Git commit " + sha[:12], "published",
                         commit=sha, output=str(directory), file_count=count)
            update(entry=dict(candidate=item["name"], round=number, files=count, commit=sha, path=str(directory),
                              **({"checker": row["checker"]} if "checker" in row else {})),
                   result_code=0)
        return 0
    except candidate_job.DeliveryError as exc:
        update(phase=exc.phase, detail=str(exc), result_code=1)
        return 1
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else f"{row['phase']} failed ({type(exc).__name__})."
        if row.get("checker", {}).get("status") == "accepted":
            # Never recast an accepted decision as a rejected build on a Git outage.
            update(publication_error=detail, result_code=0)
            audit.record(run_id, "publication", "Accepted output could not be published", "failed",
                         publication_error=detail)
            return 0
        update(detail=detail, result_code=1)
        audit.record(run_id, "phase", row["phase"], "failed", error_type=type(exc).__name__)
        return 1

    finally:
        stack.close()


def finalize(path, reason=None):
    """ExecStopPost survives a killed worker. A missing result never implies success."""
    row = json.loads(path.read_bytes())
    if "exit_code" in row:
        return
    path.with_suffix(".plan").unlink(missing_ok=True)
    if row.get("checking"):
        from . import checker, checker_store
        root = checker_store.directory(row["settings"]["project"], row["candidate"])
        if not row.get("checker"):
            with checker_store.locked(root):
                verdict = checker_store.load(root / (row["run_id"] + ".json"))
            if not verdict:
                verdict = checker.empty_record(row["run_id"], {"model": row["judge_model"]},
                                               int(row["settings"]["stage"][5:-4]))
                verdict["reason"] = row.get("detail") or reason or "Worker interrupted."
            row["checker"] = verdict
            audit.record(row["run_id"], "checker", "Checker decision", verdict["status"], checker=verdict)
        row["result_code"] = int(row["checker"]["status"] != "accepted")
        if not row["result_code"] and not row.get("entry"):
            row.setdefault("publication_error", "Accepted before publication was interrupted.")
    code = row.get("result_code", 1)
    if code and not row.get("detail"):
        row["detail"] = reason or "User OneShot interrupted."
    if code:
        audit.record(row["run_id"], "outcome", row["detail"], "failed", failed_phase=row["phase"])
    event = runner.DATA / "logs" / (row["run_id"] + ".event")
    runner.record_exit(code, event, datetime.fromisoformat(row["started"]))
    row.update(exit_code=code, finished=audit.now())
    write(path, row)


if __name__ == "__main__":
    action, identifier = sys.argv[1:]
    if not audit.RUN.fullmatch(identifier):
        raise SystemExit(2)
    record = runner.DATA / "oneshots" / (identifier + ".json")
    if action == "run":
        sys.exit(run(record))
    cidfile = Path(os.environ["RUNTIME_DIRECTORY"]) / "container.id"
    try:
        candidate_job.blender_clients.stop_hermes(runner.PODMAN, cidfile.parent)
        candidate_job.blender_quadlet.stop(cidfile.parent)
        for path in (cidfile, cidfile.with_name("checker.cid")):
            if path.is_file():
                subprocess.run([runner.PODMAN, "rm", "--ignore", "--force", "--cidfile", str(path)],
                               timeout=75, check=True)
    finally:
        finalize(record)

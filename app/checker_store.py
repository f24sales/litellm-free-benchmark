"""One private journal per candidate. Only accepted trees enter the live workspace."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
from uuid import uuid4
import shutil
import stat

from fastapi import HTTPException

from . import audit, runner
from .oneshot import write


def directory(project, candidate):
    root = runner.DATA.resolve() / "checker" / runner.safe_id(project) / runner.safe_id(candidate)
    if root.resolve() != root:
        raise HTTPException(409, "Invalid checker state directory")
    return root


def load(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def verify_tree(root):
    # No links, devices or FIFOs in either snapshot. Never follow builder-controlled paths.
    if root.resolve() != root or not root.is_dir():
        raise ValueError("Invalid snapshot directory")
    for path in root.rglob("*"):
        info = path.lstat()
        if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
            raise ValueError("Unsafe workspace entry")


def sync(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root):
        self.root = root
        self.journal = root / "journal.json"
        self.state = root / "state.json"

    def begin(self, workspace, record, source):
        write(self.journal, dict(workspace=str(workspace), record=record, source=str(source), swap=uuid4().hex))
        sync(self.root)

    def finish(self, record, state):
        job = load(self.journal)
        job.update(record=record, state=state)
        write(self.journal, job)
        sync(self.root)
        self.recover()

    def recover(self):
        if not self.journal.exists():
            return
        job = load(self.journal)
        record = job["record"]
        run = record["run_id"]
        source = Path(job["source"])
        dest = Path(job["workspace"])
        if "state" not in job:
            # The worker died before deciding. Never promote an incomplete build.
            state = load(self.state)
            if (source / "ready.json").is_file():
                record["stem"] = load(source / "ready.json")["stem"]
                record["pending"] = True
                state["pending"] = run
            record.update(reason="Worker interrupted before the decision.", status="error", stop=True)
            job.update(state=state)
            write(self.journal, job)
            sync(self.root)
        state = job["state"]
        if record["status"] == "accepted":
            incoming = dest.with_name(".incoming-" + job["swap"])
            backup = dest.with_name(".previous-" + job["swap"])
            if not job.get("prepared"):
                if incoming.exists():
                    shutil.rmtree(incoming)
                shutil.copytree(source / "workspace", incoming)
                sync(dest.parent)
                job["prepared"] = True
                write(self.journal, job)
                sync(self.root)
            # If incoming is gone, the second rename has already succeeded.
            if incoming.exists():
                if not backup.exists():
                    dest.rename(backup)
                incoming.rename(dest)
                sync(dest.parent)
        else:
            archive = self.root / ("pending" if record.get("pending") else "rejected") / run
            archive.parent.mkdir(exist_ok=True)
            if source != archive and source.exists():
                source.rename(archive)
                sync(archive.parent)
            if record["status"] in ("rejected", "no_change"):
                # Keep the new export set, not a copy of every previous build.
                meta = load(archive / "ready.json")
                if meta.get("scene"):
                    scene = archive / "workspace" / meta["scene"]
                    for path in scene.parent.glob(scene.stem + "*"):
                        path.rename(archive / path.name)
                    sync(archive)
                    if (archive / "workspace").exists():
                        shutil.rmtree(archive / "workspace")
                    for name in ("old.blend", "stage.txt", "spec.json", "ready.json"):
                        (archive / name).unlink(missing_ok=True)
        state["last"] = record
        write(self.root / (run + ".json"), record)
        write(self.state, state)
        sync(self.root)
        if record["status"] == "accepted":
            for folder in (backup, source):
                if folder.exists():
                    shutil.rmtree(folder)
        self.journal.unlink()
        sync(self.root)


@contextmanager
def locked(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HTTPException(409, "Candidate decision already in progress") from None
        store = Store(root)
        store.recover()
        yield store


def preflight(name, cand, retry=None):
    root = directory(name, cand)
    if not root.exists() and not retry:
        return
    with locked(root) as store:
        pending = load(store.state).get("pending")
        if pending != retry or (retry and not audit.RUN.fullmatch(retry)):
            raise HTTPException(409, "Re-check the current pending run before starting a new build")
        if retry:
            return load(root / "pending" / retry / "ready.json")

"""Publish a complete renderer output to the local gallery, including standalone runs."""
from datetime import datetime, timezone
import fcntl
import filecmp
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import tempfile
from uuid import uuid4

from .candidate_runner import safe_id
from .rpc import MAX_IMAGE


def publish(project, candidate, snapshot, images, *, stage, model=None, review=None):
    """Atomically switch views after the last PNG is closed. Never serve workspace paths."""
    from . import gallery

    settings = project / "gallery.json"
    if not settings.is_file() or settings.is_symlink():
        return False
    config = json.loads(settings.read_bytes())
    if not images or set(images) != set(config["views"]):
        return False
    root = gallery.cache_folder(project.name, candidate)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if snapshot.resolve() != snapshot or not snapshot.is_file():
        return False
    preview = review is not None
    source = snapshot.stat().st_mtime_ns
    if preview:
        # A review may be based on an old Git checkout, unlike the working export.
        if review.resolve() != review or not review.is_file() or not filecmp.cmp(
                review, snapshot, shallow=False):
            return False
        if any(f.stat().st_mtime_ns > source for f in snapshot.parent.glob("*.blend") if not f.is_symlink()):
            return False
    stamps = {key: path.stat().st_mtime_ns for key, path in images.items()}
    if not preview and min(stamps.values()) < source:
        return False
    finished = max(stamps.values())
    marker = root / "latest.json"
    with (root / ".publish.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=root) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = json.loads(marker.read_bytes()) if marker.exists() else {}
        # A low-resolution review of the previous run must never replace a newer build.
        if old:
            old_source = old.get("snapshot_ns", old["source_ns"])
            if old_source > source or (old_source == source and (
                    (preview and old.get("kind") == "export") or
                    (old.get("kind") == ("preview" if preview else "export") and
                     old.get("image_ns", 0) >= finished))):
                return False
        base = Path(tmp)
        output = base / "output"
        output.mkdir()
        for key, path in images.items():
            dest = output / (safe_id(key) + ".png")
            if path.resolve() != path:
                return False
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
                info = os.fstat(src.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_IMAGE:
                    return False
                dest.write_bytes(src.read(MAX_IMAGE + 1))
            if not gallery.valid_png(dest) or dest.stat().st_size != info.st_size:
                return False
        if snapshot.stat().st_mtime_ns != source or any(
                path.stat().st_mtime_ns != stamps[k] for k, path in images.items()):
            return False
        job = uuid4().hex
        # A verified review supersedes the older archive for that same scene.
        info = {"id": job, "source_ns": finished if preview else source, "snapshot_ns": source,
                "image_ns": finished, "snapshot": snapshot.name,
                "kind": "preview" if preview else "export", "stage": stage, "model": model,
                "finished": datetime.fromtimestamp(finished / 1e9, timezone.utc).isoformat()}
        (base / "latest.json").write_text(json.dumps(info))
        output.rename(root / job)
        (base / "latest.json").replace(marker)
        previous = old.get("id", "")
        if len(previous) == 32 and all(ch in "0123456789abcdef" for ch in previous):
            shutil.rmtree(root / previous, ignore_errors=True)
    return True


def publish_pass(owner, stage, model, source, images, *, review=None):
    """Gallery failures must not invalidate a completed candidate pass."""
    try:
        from . import runner
        name, candidate = owner.split("/")
        project = runner.PROJECTS / safe_id(name)
        publish(project, candidate, source, images, stage=stage, model=model, review=review)
    except Exception:
        logging.exception("Could not publish the rendering for %s", owner)

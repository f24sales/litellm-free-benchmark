"""One isolated Blender preview at a time, independent of agent containers."""
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from uuid import uuid4

from fastapi import HTTPException

from . import gallery, project_prompt, runner
from .candidate_runner import area_path, child, safe_id

_lock = threading.Lock()
_active = None
_errors = {}


def _inputs(name, cand):
    project = runner.load_project(safe_id(name))
    candidate = next((c for c in project["candidates"] if c["name"] == safe_id(cand)), None)
    root = runner.PROJECTS / name
    config_path = root / "gallery.json"
    if not candidate or config_path.resolve() != config_path or not config_path.is_file():
        raise HTTPException(404, "Gallery unavailable")
    config = json.loads(config_path.read_bytes())
    if config.get("render_now") is not True:
        raise HTTPException(403, "Manual rendering is disabled")
    stage = f"stage{candidate.get('stage', 0)}.txt"
    directory = Path(project_prompt.render(config["directory"], stage, project_prompt.read_env(root)))
    workspace = child(project["roots"]["workspace"], candidate["workspace"])
    folder = workspace / directory.relative_to("/workspace")
    if folder.resolve() != folder:
        raise HTTPException(400, "Invalid export directory")
    source = max((p for p in folder.glob("*.blend") if not p.is_symlink() and p.is_file()),
                 key=lambda p: (p.stat().st_mtime_ns, p.name), default=None)
    return project, candidate, config, source


def status(name, cand, start=False):
    global _active
    key = (name, cand)
    project, candidate, config, source = _inputs(name, cand)
    root = runner.PROJECTS / name
    with _lock:
        if _active == key:
            return {"status": "rendering"}
        latest = gallery.latest(root, cand, config)
        meta = latest[0] if latest else {}
        if source is None:
            return {"status": "no_snapshot", "revision": meta.get("revision")}
        stamp = source.stat().st_mtime_ns
        if meta:
            if meta["kind"] == "live":
                previous = json.loads((gallery.cache_folder(*key) / "latest.json").read_text())["source_ns"]
            else:
                previous = int(datetime.fromisoformat(meta["finished"]).timestamp() * 1e9)
            if stamp <= previous:
                return {"status": "current", "message": "Already newest render", "revision": meta["revision"]}
        if not start:
            return {"status": "newer", "revision": meta.get("revision"), "error": _errors.get(key)}
        if _active:
            raise HTTPException(409, "Another preview is rendering. Try again shortly.")
        _active = key
        _errors.pop(key, None)
        try:
            threading.Thread(target=_worker, args=(key, project, candidate, config, source, stamp),
                             daemon=True).start()
        except Exception:
            _active = None
            raise
        return {"status": "rendering"}


def render_now(name, cand):
    return status(name, cand, start=True)


def _worker(key, project, candidate, config, source, stamp):
    global _active
    try:
        render(key, project, candidate, config, source, stamp)
    except Exception as error:
        logging.warning("Gallery job failed for %s (%s)", key, type(error).__name__)
        with _lock:
            _errors[key] = "Preview failed. Check the saved scene and its audit, then retry."
    finally:
        with _lock:
            _active = None


def render(key, project, candidate, config, source, stamp):
    root = gallery.cache_folder(*key)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    job = uuid4().hex
    script = runner.PROJECTS / key[0] / "render"
    area = area_path(runner.ROOT, project, candidate)
    audit = source.with_name(source.stem + "_audit.json")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        base = Path(tmp)
        output = base / "output"
        output.mkdir()
        # Copy a stable save. Neither the live workspace nor the agent's
        # credentials, session volumes or network are mounted in the renderer.
        src = base / "previous.blend"
        if source.is_symlink() or source.stat().st_mtime_ns != stamp:
            raise ValueError("Save changed")
        shutil.copyfile(source, src, follow_symlinks=False)
        if src.is_symlink() or source.stat().st_mtime_ns != stamp or source.stat().st_size != src.stat().st_size:
            raise ValueError("Save changed while copying")
        inputs = {src: "/instructions/previous.blend", script / "render.py": "/instructions/render.py",
                  script / "render.json": "/instructions/render.json", area / "spec.json": "/data/spec.json"}
        if audit.is_file() and not audit.is_symlink():
            snapshot = base / "previous_audit.json"
            shutil.copyfile(audit, snapshot, follow_symlinks=False)
            inputs[snapshot] = "/instructions/previous_audit.json"
        container = "gallery-" + job
        # Map the rootless caller to the image builder. MCprep textures live in its private home.
        argv = [runner.PODMAN, "run", "--rm", "--pull=never", "--name", container,
                "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--userns=keep-id:uid=1000,gid=1000", "--user=1000:1000", "--read-only", "--image-volume=ignore", "--cpus=1", "--memory=5g",
                "--env", "HOME=/tmp", "--env", "LP_NUM_THREADS=2", "--workdir=/tmp"]
        for path, target in inputs.items():
            if path.resolve() != path or not path.is_file():
                raise ValueError("Invalid render input")
            argv.extend(["-v", f"{path}:{target}:ro"])
        argv.extend(["-v", f"{output}:/run/benchmark-preview:rw", project["image"], "blender",
                     "--background", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
                     "--python", "/instructions/render.py", "--", "/instructions/previous.blend",
                     safe_id(area.name), "--preview"])
        try:
            subprocess.run(argv, check=True, timeout=1800, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            subprocess.run([runner.PODMAN, "rm", "--force", "--ignore", container], timeout=30)
            raise
        views = config["views"]
        if not views or not all(gallery.valid_png(output / (safe_id(v) + ".png")) for v in views):
            raise ValueError("Incomplete preview")
        marker = root / "latest.json"
        old = json.loads(marker.read_text())["id"] if marker.exists() else None
        info = {"id": job, "source_ns": stamp, "finished": datetime.now(timezone.utc).isoformat()}
        (base / "latest.json").write_text(json.dumps(info))
        output.rename(root / job)
        (base / "latest.json").replace(marker)
        if old and old != job and len(old) == 32 and all(c in "0123456789abcdef" for c in old):
            shutil.rmtree(root / old, ignore_errors=True)

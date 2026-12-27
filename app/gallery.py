"""Select complete project views from both standalone runs and published archives."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re

from fastapi import HTTPException

from . import project_prompt, runner
from .candidate_runner import safe_id
from .rpc import MAX_IMAGE

PNG = b"\x89PNG\r\n\x1a\n"
END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


def valid_png(path):
    if path.is_symlink() or not path.is_file() or not 45 <= path.stat().st_size <= MAX_IMAGE:
        return False
    with path.open("rb") as stream:
        if stream.read(16) != PNG + b"\x00\x00\x00\rIHDR":
            return False
        stream.seek(-len(END), 2)
        return stream.read() == END


def natural_order(stem):
    return tuple(int(s) if s.isdigit() else s for s in re.split("([0-9]+)", stem))


def archived(project, cand, config):
    """Select by completion time, then natural filename order within a run."""
    views = config["views"]
    if not isinstance(views, dict) or not views or not all(
            isinstance(v, str) and v.strip() and safe_id(k) for k, v in views.items()):
        raise ValueError("Invalid gallery views")
    first = "_" + next(iter(views)) + ".png"
    extra = config.get("companions", [])
    if not isinstance(extra, list) or not all(re.fullmatch(r"[._a-zA-Z0-9-]+", suffix) for suffix in extra):
        raise ValueError("Invalid companion suffix")
    variables = project_prompt.read_env(project)
    history = []
    for path in (project / "candidates" / safe_id(cand) / "runs").glob("*/run.json"):
        if path.resolve() != path:
            continue
        try:
            item = json.loads(path.read_bytes())
            if item["project"] == project.name and item["candidate"] == cand:
                history.append((datetime.fromisoformat(item["finished"]).timestamp(), path.parent, item))
        except (ValueError, KeyError, TypeError, OSError):
            continue
    for _, run, item in sorted(history, reverse=True):
        if preview := config.get("preview_directory"):
            folder = run.parent.parent / safe_id(preview) / run.name
            images = {key: folder / (key + ".png") for key in views}
            if folder.resolve() == folder and all(valid_png(p) for p in images.values()):
                return describe(project, cand, run, item, views, "preview", images)
        stage = item.get("stage") or ""
        relative = Path(project_prompt.render(config["directory"], stage, variables)).relative_to("/workspace")
        folder = run / "files" / relative
        if ".." in relative.parts or folder.resolve() != folder:
            continue
        files = {Path(p).name for p in item["files"] if Path(p).parent == relative}
        stems = [p[:-len(first)] for p in files if p.endswith(first) and len(p) > len(first)]
        for stem in sorted(stems, key=natural_order, reverse=True):
            if not all(stem + suffix in files and (folder / (stem + suffix)).is_file()
                       and not (folder / (stem + suffix)).is_symlink() for suffix in extra):
                continue
            images = {key: folder / f"{stem}_{key}.png" for key in views}
            if all(p.name in files and valid_png(p) for p in images.values()):
                return describe(project, cand, run, item, views, "export", images)


def describe(project, cand, run, item, views, kind, images):
    identity = [run.name, kind, list(views.items()), [(p.name, p.stat().st_size) for p in images.values()]]
    revision = sha256(json.dumps(identity).encode()).hexdigest()[:20]
    return ({"name": project.name, "cand": cand, "stage": item.get("stage"), "model": item.get("model"),
             "finished": item["finished"], "revision": revision, "kind": kind,
             "views": [{"id": key, "label": label} for key, label in views.items()]}, images)


def cache_folder(name, cand):
    path = runner.DATA / "renderings" / safe_id(name) / safe_id(cand)
    if path.resolve() != path:
        raise HTTPException(400, "Invalid rendering directory")
    return path


def use_plan(config, stage):
    return stage == 0 and config.get("floor_plan") is True


def latest(project, cand, config, stage=None):
    plan = None
    if config.get("floor_plan") is True:
        root = cache_folder(project.name, cand)
        try:
            info = json.loads((root / "plan.json").read_bytes())
            folder = root / safe_id(info["id"])
            image = folder / "plan.png"
            if folder.resolve() == folder and valid_png(image):
                plan = describe(project, cand, folder, info, {"plan": "Ground plan"}, "live", {"plan": image})
        except (OSError, KeyError, ValueError, TypeError):
            pass
        if use_plan(config, stage):
            return plan
    result = archived(project, cand, config)
    root = cache_folder(project.name, cand)
    try:
        info = json.loads((root / "latest.json").read_text())
        folder = root / safe_id(info["id"])
        if result and datetime.fromisoformat(result[0]["finished"]).timestamp() >= info["source_ns"] / 1e9:
            return result
        images = {safe_id(k): folder / (k + ".png") for k in config["views"]}
        if images and folder.resolve() == folder and all(valid_png(p) for p in images.values()):
            return describe(project, cand, folder, info, config["views"], info.get("kind", "live"), images)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return result or plan


def sets(name=None, cand=None):
    if name:
        safe_id(name)
    if cand:
        safe_id(cand)
    for path in sorted(runner.PROJECTS.glob("*/gallery.json")):
        root = path.parent
        if name is not None and name != root.name:
            continue
        if path.resolve() != path or not path.is_file():
            continue
        try:
            project = runner.load_project(root.name)
            config = json.loads(path.read_bytes())
        except (HTTPException, ValueError, OSError):
            continue
        for candidate in project["candidates"]:
            if cand is not None and cand != candidate["name"]:
                continue
            try:
                result = latest(root, candidate["name"], config, candidate.get("stage"))
                if result:
                    result[0]["can_refresh"] = candidate.get("enabled", True) and config.get("render_now") is True
                    yield result
                elif candidate.get("enabled", True) and config.get("render_now") is True:
                    yield {"name": root.name, "cand": candidate["name"], "views": [], "can_refresh": True}, {}
            except (HTTPException, KeyError, TypeError, ValueError, OSError):
                # A misconfigured project must not hide another project's gallery.
                continue


def list_renderings(name=None, cand=None):
    return [meta for meta, _ in sets(name, cand)]


def get_rendering(name, cand, view, revision=None):
    safe_id(name)
    safe_id(cand)
    safe_id(view)
    for meta, images in sets(name, cand):
        if revision is not None and revision != meta.get("revision"):
            raise HTTPException(409, "New renderings available. Reopen the gallery.")
        if view in images:
            return images[view].read_bytes()
    raise HTTPException(404, "Rendering unavailable")

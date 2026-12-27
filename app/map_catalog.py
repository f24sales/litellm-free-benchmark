"""Private map inventory and exclusive plot assignments shared by all projects."""
import json
import re
from pathlib import Path

from fastapi import HTTPException


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", value):
        raise HTTPException(400, "Invalid map or plot ID")
    return value


def enabled_maps(project):
    configured = project.get("maps", [])
    if configured != ["*"]:
        return configured
    root = Path(project["roots"]["git"]).resolve() / "maps"
    if root.is_symlink() or not root.is_dir():
        raise HTTPException(409, "Invalid map catalog")
    return [entry.name for entry in sorted(root.iterdir())
            if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", entry.name)
            and not entry.is_symlink() and (entry / "map.json").is_file()
            and not (entry / "map.json").is_symlink()
            and (entry / "plots").is_dir() and not (entry / "plots").is_symlink()]


def location(project, candidate):
    maps = enabled_maps(project)
    key = candidate.get("map_id")
    if not key and len(maps) == 1:
        key = maps[0]
    if not key or key not in maps:
        raise HTTPException(400, "Choose a map enabled for this project")
    return identifier(key), identifier(candidate.get("plot") or candidate["name"])


def folder(project, key):
    base = Path(project["roots"]["git"]).resolve() / "maps" / identifier(key)
    if base.resolve() != base:
        raise HTTPException(409, "Map folders cannot be symbolic links")
    return base


def plot_path(project, candidate):
    key, plot = location(project, candidate)
    path = folder(project, key) / "plots" / plot
    if path.resolve() != path or (path / "spec.json").is_symlink():
        raise HTTPException(409, "Invalid plot directory")
    return path


def claims(projects):
    taken = {}
    for project in projects:
        if project.get("maps"):
            for c in project.get("candidates", []):
                if not c.get("enabled", True):
                    continue
                slot = location(project, c)
                taken.setdefault(slot, []).append((project["name"], c["name"]))
    return taken


def choices(project, taken):
    result = []
    for key in enabled_maps(project):
        base = folder(project, key)
        meta = base / "map.json"
        if not meta.is_file() or meta.is_symlink() or (base / "plots").is_symlink():
            raise HTTPException(409, f"Invalid map catalog for {key}")
        label = json.loads(meta.read_bytes())["name"]
        plots = [p.name for p in sorted((base / "plots").iterdir())
                 if not p.is_symlink() and (p / "spec.json").is_file()
                 and not (p / "spec.json").is_symlink() and (key, p.name) not in taken
                 and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", p.name)]
        result.append(dict(id=key, name=label, plots=plots))
    return result


def check(project, candidate, taken):
    if not project.get("maps"):
        if candidate.get("map_id"):
            raise HTTPException(400, "This project has no map catalog")
        return
    slot = location(project, candidate)
    owner = (project["name"], candidate["name"])
    others = [pair for pair in taken.get(slot, []) if pair != owner]
    if others:
        raise HTTPException(409, f"{slot[0]}: {slot[1]} is already assigned to {' / '.join(others[0])}")
    base = folder(project, slot[0])
    if ((base / "map.json").is_symlink() or not (base / "map.json").is_file()
            or not (plot_path(project, candidate) / "spec.json").is_file()):
        raise HTTPException(400, "Select a prepared plot on the chosen map")


def check_move(project, current, proposed):
    """Never reuse a previous building, plan or archive on a different survey."""
    if location(project, current) == location(project, proposed):
        return
    archive = Path(project["roots"]["git"]) / "projects" / project["name"] / "candidates" / current["name"] / "runs"
    workspace = Path(current["workspace"])
    if archive.is_dir() or not workspace.is_dir() or any(workspace.iterdir()):
        raise HTTPException(409, "This candidate has existing work. Use a new candidate for a different plot.")

"""Start benchmark-owned Podman containers and prepare non-interactive Pi runs."""
import hashlib
import json
import re
import shlex
import subprocess
from pathlib import Path

from fastapi import HTTPException


def safe_id(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", value):
        raise HTTPException(400, "Invalid candidate ID")
    return value


def child(root, value):
    root, path = Path(root).resolve(), Path(value).resolve()
    if not path.is_relative_to(root) or path == root:
        raise HTTPException(400, "Path is outside the configured directory")
    return path


def select_stage(workspace, candidate):
    names = {candidate["name"], candidate["plot"]}
    selected = [path for path in workspace.rglob("passfile.json") if path.parent.name in names]
    if len(selected) != 1:
        raise HTTPException(409, "Expected one passfile for this plot")
    pf = selected[0].resolve()
    child(workspace, pf)
    level = json.loads(pf.read_bytes()).get("next_open_level")
    if type(level) is not int or level < 0:
        raise HTTPException(409, "Passfile has no open stage")
    stage = child(workspace, pf.with_name(f"stage{level}.txt"))
    if not stage.is_file() or not stage.read_text().strip():
        raise HTTPException(409, f"Missing or empty stage {level} prompt")
    return stage


def prepare(root, project, candidate):
    name = safe_id(candidate["name"])
    runners = root / "custom" / safe_id(project["name"]) / "podman.json"
    profiles = json.loads(runners.read_bytes()) if runners.is_file() else {}
    profile = profiles.get(name)
    if not profile:
        raise HTTPException(409, "Candidate has no installed Podman profile")
    workspace = child(project["roots"]["workspace"], candidate.get("workspace") or
                      Path(project["roots"]["workspace"]) / f"workspace_{name}")
    env = child(root / "pi-env", root / "pi-env" / f"{name}.env")
    if not env.is_file() or not workspace.is_dir():
        raise HTTPException(409, "Candidate environment or workspace is missing")
    if env.stat().st_mode & 0o077:
        raise HTTPException(409, "Candidate credentials must be private")
    stage = select_stage(workspace, candidate)
    config = dict(line.split("=", 1) for line in env.read_text().splitlines()
                  if line.strip() and not line.lstrip().startswith("#"))
    provider = config["PI_PROVIDER_ALIAS"]
    model = candidate["model"]
    container = safe_id(profile["name"])
    args = ["--pull=never", "--name", container, "--env-file", str(env),
            "-e", "PI_OFFLINE=1", "-e", "PI_MODEL=" + model, "-v", f"{workspace}:/workspace:rw"]
    if profile["workspace"] != str(workspace):
        raise HTTPException(409, "Workspace differs from the installed candidate profile")
    catalog = Path(profile["models"])
    models = json.loads(catalog.read_bytes())["providers"][provider]["models"]
    if model not in {row["id"] for row in models}:
        raise HTTPException(409, "Candidate model is missing from its Pi catalog")
    args.extend(profile["options"])
    model_mount = f"{catalog}:/home/builder/.pi/agent/models.json:ro"
    if profile.get("catalog_mount", model_mount) != model_mount:
        raise HTTPException(409, "Pi catalog mount differs from the installed model file")
    args.extend(["-v", model_mount])
    args.append(project["image"])
    owner = project["name"] + "/" + name
    # Podman captures the inode of a single-file bind when creating the container.
    stat = catalog.stat()
    digest = hashlib.sha256(json.dumps([args, stat.st_dev, stat.st_ino]).encode()
                            + env.read_bytes()).hexdigest()
    argv = shlex.split(project["exec_command"])
    if argv == ["pi", "%stage_txt%"]:
        argv = ["pi", "--provider", provider, "--model", model, "--print", stage.read_text()]
    else:
        argv = [arg.replace("%stage_txt%", stage.read_text()) for arg in argv]
    return container, owner, digest, args, argv, stage


def ensure_runner(podman, plan, cidfile=None):
    name, owner, digest, args = plan[:4]
    def call(*cmd):
        return subprocess.run([podman, *cmd], capture_output=True, timeout=180)
    def checked(*cmd):
        result = call(*cmd)
        if result.returncode:
            raise HTTPException(502, f"Podman {cmd[0]} failed for {name} (exit {result.returncode})")
        return result.stdout
    exists = call("container", "exists", name)
    if exists.returncode not in (0, 1):
        raise HTTPException(503, "Podman is unavailable")
    if not exists.returncode:
        info = json.loads(checked("inspect", name))[0]
        labels = info["Config"].get("Labels") or {}
        if labels.get("benchmark.owner") != owner:
            raise HTTPException(409, "Container name is already in use outside this project")
        if cidfile is not None and info["State"]["Running"]:
            raise HTTPException(409, "Candidate container is already running")
        if labels.get("benchmark.config") == digest:
            if not info["State"]["Running"]:
                if cidfile is not None:
                    cidfile.write_text(info["Id"])
                checked("start", info["Id"])
        else:
            if info["State"]["Running"]:
                checked("exec", "--user", "builder", name, "flock", "-n", "/tmp/benchmark-pi-run.lock", "true")
            checked("rm", "--force", name)
            exists = None
    if exists is None or exists.returncode == 1:
        cleanup = ["--rm", "--cidfile", str(cidfile)] if cidfile is not None else []
        checked("run", "-d", *cleanup, "--label", "benchmark.owner=" + owner,
                "--label", "benchmark.config=" + digest, *args)

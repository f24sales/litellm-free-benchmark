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


def select_stage(workspace, plot):
    matches = sorted(workspace.rglob("passfile.json"))
    scoped = [p for p in matches if p.parent.name == plot]
    selected = scoped or matches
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
    stage = select_stage(workspace, candidate["plot"])
    config = dict(line.split("=", 1) for line in env.read_text().splitlines()
                  if line.strip() and not line.lstrip().startswith("#"))
    provider = config["PI_PROVIDER_ALIAS"]
    model = candidate["model"]
    container = safe_id(profile["name"])
    args = ["--pull=never", "--name", container, "--env-file", str(env),
            "-e", "PI_MODEL=" + model, "-v", f"{workspace}:/workspace:rw"]
    shared = root / "pi-env/litellm-free"
    if provider == "litellm-free":
        expected = f"{shared}:/opt/benchmark/litellm-free:ro"
        if profile.get("catalog_mount") != expected:
            raise HTTPException(409, "Shared catalog mount is missing from the installed profile")
        args += ["-v", profile["catalog_mount"]]
    if profile["workspace"] != str(workspace):
        raise HTTPException(409, "Workspace differs from the installed candidate profile")
    catalog = shared / "models.json" if provider == "litellm-free" else Path(profile["models"])
    models = json.loads(catalog.read_bytes())["providers"][provider]["models"]
    if model not in {row["id"] for row in models}:
        raise HTTPException(409, "Candidate model is missing from its Pi catalog")
    args.extend(profile["options"])
    args.append(project["image"])
    owner = project["name"] + "/" + name
    digest = hashlib.sha256(json.dumps(args).encode() + env.read_bytes()).hexdigest()
    argv = shlex.split(project["exec_command"])
    if argv == ["pi", "%stage_txt%"]:
        argv = ["pi", "--provider", provider, "--model", model, "--print", stage.read_text()]
    else:
        argv = [arg.replace("%stage_txt%", stage.read_text()) for arg in argv]
    return container, owner, digest, args, argv, stage


def ensure_runner(podman, plan):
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
        if labels.get("benchmark.config") == digest:
            if not info["State"]["Running"]:
                checked("start", name)
        else:
            if info["State"]["Running"]:
                checked("exec", "--user", "builder", name, "flock", "-n", "/tmp/benchmark-pi-run.lock", "true")
            checked("rm", "--force", name)
            exists = None
    if exists is None or exists.returncode == 1:
        checked("run", "-d", "--label", "benchmark.owner=" + owner,
                "--label", "benchmark.config=" + digest, *args)
    if any(arg.endswith(":/opt/benchmark/litellm-free:ro") for arg in args):
        checked("exec", "--user", "builder", name, "python3", "-c", LINK_CATALOG)


LINK_CATALOG = """
import json
import os
from pathlib import Path
from uuid import uuid4

source = Path('/opt/benchmark/litellm-free/models.json')
assert set(json.loads(source.read_text())['providers']) == {'litellm-free'}
profile = Path('/home/builder/.pi/agent')
profile.mkdir(mode=0o700, parents=True, exist_ok=True)
target = profile / 'models.json'
if not (target.is_symlink() and target.readlink() == source):
    if target.exists() and set(json.loads(target.read_text())['providers']) - {'litellm-free'}:
        raise ValueError('Refusing to replace a multi-provider Pi profile')
    temp = profile / ('.models-' + uuid4().hex)
    try:
        temp.symlink_to(source)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
"""

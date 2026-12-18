"""Create isolated Pi candidates from operator-installed project profiles."""
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from .candidate_runner import image_models, safe_id, stage_files

Effort = Literal["low", "medium", "high"]


class StageChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    access: Literal["litellm_api", "mistral_oauth"] = "litellm_api"
    platform: Literal["pi", "vibe"] = "pi"
    model: str | None = None
    thinking: Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None


class StagePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stages: dict[int, StageChoice]
    starting_stage: int | None = None


class NewPlot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    profile: str
    model: str
    stage: int
    thinking: Effort | None = None
    stage_zero: Effort | None = None


def profiles(root, project):
    path = root / "custom" / project["name"] / "podman.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


def catalog(root, profile, name):
    lines = (root / "pi-env" / (safe_id(name) + ".env")).read_text().splitlines()
    env = dict(line.split("=", 1) for line in lines if line and not line.startswith("#") and "=" in line)
    provider = env["PI_PROVIDER_ALIAS"].strip('"\'')
    return env, image_models(profile, provider, "pi")


def choices(root, project):
    result = []
    installed = profiles(root, project)
    for candidate in project["candidates"]:
        name = candidate["name"]
        if name in installed:
            env, models = catalog(root, installed[name], name)
            images = {"pi": project["image"]}
            available = {"pi": models}
            if installed[name].get("vibe_image"):
                provider = env["PI_PROVIDER_ALIAS"].strip("\"'")
                available["vibe"] = image_models(installed[name], provider, "vibe")
                images["vibe"] = installed[name]["vibe_image"]
            access = {}
            for agent, ids in available.items():
                access[agent] = {"litellm_api": {"models": ids}}
            oauth = installed[name].get("access", {}).get("mistral_oauth")
            if oauth and "vibe" in access:
                access["vibe"]["mistral_oauth"] = {"models": list(oauth["models"]), "thinking": oauth["thinking"]}
            result.append(dict(name=name, models=models, default_model=candidate["model"], images=images,
                               models_by_platform=available, access=access))
    return result


def write_json(path, data):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as file:
        json.dump(data, file, indent=2)
        file.write("\n")
    os.replace(file.name, path)


def create(root, source, project, item):
    name = safe_id(item.name)
    if len(name) > 64 or item.stage not in stage_files(project):
        raise HTTPException(400, "Invalid candidate ID or stage")
    areas = root / "data/areas" / project["name"]
    if areas.is_dir() and not (areas / name).is_dir():
        raise HTTPException(400, "Select a prepared candidate data directory")
    installed = profiles(root, project)
    candidates = {c["name"] for c in project["candidates"]}
    if item.profile not in installed or item.profile not in candidates:
        raise HTTPException(400, "Select an installed runner profile")
    template = installed[item.profile]
    env, models = catalog(root, template, item.profile)
    if item.model not in models:
        raise HTTPException(400, "Select a model available in this profile")
    workspace = Path(project["roots"]["workspace"]) / ("workspace_" + name)
    env_path = root / "pi-env" / (name + ".env")
    if name in candidates or name in installed or env_path.exists() or workspace.exists():
        raise HTTPException(409, "Candidate ID or workspace already exists")
    # Transfer only the model connection. Private workspace, session and listener
    # credentials belong to the new candidate; host mounts are never cloned.
    model_env = {key:env[key] for key in ("OPENAI_V1_URL","OPENAI_V1_KEY","PI_PROVIDER_ALIAS")}
    model_env.update(PI_MODEL=item.model, BLENDER_API_TOKEN=secrets.token_urlsafe(36))
    options = []
    args = iter(template["options"])
    for arg in args:
        if arg in ("--network", "--userns", "--user"):
            options.extend((arg, next(args)))
        elif arg.startswith(("--systemd=", "--cpus=")):
            options.append(arg)
    profile = dict(name="blender_" + name, workspace=str(workspace), models=template["models"], options=options)
    entry = dict(name=name, plot=name, model=item.model, stage=item.stage, session_volume=project["name"]+"_"+name)
    if item.thinking:
        entry["thinking"] = item.thinking
    if item.stage_zero:
        entry["stage_thinking"] = {"0":item.stage_zero}
    raw = json.loads(source.read_bytes())
    raw["candidates"].append(entry)
    profile_path = root / "custom" / project["name"] / "podman.json"
    workspace.mkdir(mode=0o700)
    env_created = profile_written = False
    try:
        with open(env_path, "x", opener=lambda path, flags:os.open(path, flags, 0o600)) as file:
            env_created = True
            file.writelines(f"{key}={value}\n" for key,value in model_env.items())
        write_json(profile_path, {**installed, name:profile})
        profile_written = True
        write_json(source, raw)
    except Exception:
        if profile_written:
            write_json(profile_path, installed)
        if env_created:
            env_path.unlink()
        workspace.rmdir()
        raise

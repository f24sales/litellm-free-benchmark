"""Create isolated Pi candidates from operator-installed project profiles."""
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import blender_clients
from .candidate_runner import profile_access, api_models, candidate_env, safe_id, stage_files

Effort = Literal["low", "medium", "high"]


class StageChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    access: str = "litellm_api"
    platform: Literal["pi", "vibe", "hermes"] = "pi"
    blender_mcp: bool = Field(False, strict=True, description="Connect the selected agent to the active Blender scene. Check plot-options for eligible agents and stages. Required for Hermes.")
    model: str | None = None
    thinking: Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None


class StagePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    map_id: str | None = None
    plot: str | None = None
    stages: dict[int, StageChoice]
    starting_stage: int | None = None
    removed_stages: tuple[int, ...] = ()


class NewPlot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    map_id: str | None = None
    plot: str | None = None
    platform: Literal["pi", "vibe", "hermes"] = "pi"
    blender_mcp: bool = Field(False, strict=True, description="Required for Hermes. Check the stage in plot-options.")
    profile: str = Field(description="Runner template name or installed Pi access ID from plot-options.")
    access: str | None = Field(default=None, description="Access ID under profiles[].access[platform]. Omit for a unique model match.")
    model: str | None = Field(default=None, description="Omit to create a blank stage 0. Assign its model later with stage-plan.")
    stage: int = Field(default=0, ge=0, description="Initial stage. Defaults to stage 0. No later prompts are added automatically.")
    thinking: Effort | None = None
    stage_zero: Effort | None = None


def profiles(root, project):
    path = root / "custom" / project["name"] / "podman.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


def catalog(root, project, profile, name):
    path = profile.get("_template_env") or candidate_env(root, project, name)
    lines = path.read_text().splitlines()
    env = dict(line.split("=", 1) for line in lines if line and not line.startswith("#") and "=" in line)
    provider = env["PI_PROVIDER_ALIAS"].strip('"\'')
    return env, api_models(profile, provider)


def creation_templates(root, project):
    """Use only the operator's project-scoped profiles, independent of plot occupancy."""
    base = root / "custom" / safe_id(project["name"]) / "templates"
    templates = {}
    if not base.is_dir():
        return templates
    if base.is_symlink():
        raise HTTPException(409, "Invalid profile directory")
    for folder in sorted(base.iterdir()):
        if not folder.is_dir():
            continue
        config = folder / "profile.json"
        env = folder / ".env"
        if (folder.is_symlink() or config.is_symlink() or env.is_symlink()
                or not config.is_file() or not env.is_file() or env.stat().st_mode & 0o077):
            raise HTTPException(409, "Missing or insecure runner template")
        templates[safe_id(folder.name)] = dict(json.loads(config.read_bytes()), _template_env=env)
    return templates


def choices(root, project, project_dir=None):
    clients = blender_clients.options(project, project_dir or root / "data/projects" / project["name"])
    result = []
    installed = profiles(root, project)
    templates = creation_templates(root, project)
    rows = [(c["name"], installed[c["name"]], c["model"]) for c in project["candidates"]
            if c["name"] in installed]
    rows.extend((name, profile, "") for name, profile in templates.items())
    for name, profile, default in rows:
        env, models = catalog(root, project, profile, name)
        images = {"pi": project["image"]}
        available = {"pi": models}
        if profile.get("vibe_image"):
            available["vibe"] = models
            images["vibe"] = profile["vibe_image"]
        provider = env["PI_PROVIDER_ALIAS"].strip("\"'")
        access = {agent: profile_access(profile, provider, agent) for agent in available}
        if "hermes" in clients:
            options = profile_access(profile, provider, "hermes")
            if options:
                images["hermes"] = project["image"]
                access["hermes"] = options
                available["hermes"] = list(dict.fromkeys(m for item in options.values() for m in item["models"]))
        result.append(dict(name=name, template="_template_env" in profile, models=models,
                           default_model=default, images=images,
                           blender_mcp={k: v for k, v in clients.items() if k in access},
                           models_by_platform=available, access=access))
    return result


def write_json(path, data):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as file:
        json.dump(data, file, indent=2)
        file.write("\n")
    os.replace(file.name, path)


def resolve_profile(root, project, installed, candidates, item):
    """Match only project-approved templates and Pi catalogs, never a client path."""
    templates = creation_templates(root, project)
    if not templates:
        templates = {k: v for k, v in installed.items() if k in candidates}
    name, access = item.profile, item.access
    if item.model is None:
        if name not in templates:
            raise HTTPException(400, "Select a runner profile from plot-options")
        if item.stage or access or item.thinking or item.stage_zero or item.blender_mcp or item.platform != "pi":
            raise HTTPException(400, "A blank candidate starts at stage 0 without execution settings")
        template = templates[name]
        env, _ = catalog(root, project, template, name)
        return template, env, None
    if name not in templates:
        # A standalone Pi profile may be shared by multiple container templates.
        matches = [(key, template, candidate) for candidate, template in templates.items()
                   for key in template.get("pi_profiles", {})
                   if name in (key, key.removesuffix("_litellm"))]
        if not matches:
            raise HTTPException(400, "Select a runner or Pi access ID from plot-options")
        if len({(k, t["pi_profiles"][k]) for k, t, _ in matches}) != 1:
            raise HTTPException(400, "Select a specific runner template and access ID")
        key, _, name = min(matches, key=lambda match: (bool(match[1].get("vibe_image")), match[2]))
        if access is not None and access != key:
            raise HTTPException(400, "Profile and access ID disagree")
        access = key
    template = templates[name]
    env, _ = catalog(root, project, template, name)
    provider = env["PI_PROVIDER_ALIAS"].strip('"\'')
    if item.platform == "vibe" and not ("_template_env" in template and template.get("vibe_image")):
        raise HTTPException(400, "Select a Vibe runner template")
    available = profile_access(template, provider, item.platform)
    allowed = {"litellm_api", *template.get("pi_profiles", {})}
    if item.platform == "vibe":
        allowed = {"litellm_api", "mistral_oauth"}
    options = {k: v for k, v in available.items() if k in allowed}
    if access is None:
        matches = [k for k, v in options.items() if item.model in v["models"]]
        if "litellm_api" in matches:
            access = "litellm_api"
        elif len(matches) == 1:
            access = matches[0]
        elif matches:
            raise HTTPException(400, "Multiple Pi profiles offer this model. Specify access")
    option = options.get(access)
    if not option or item.model not in option["models"]:
        raise HTTPException(400, "Select a model listed for this access in plot-options")
    if option.get("thinking") and any(level not in option["thinking"]
                                      for level in (item.thinking, item.stage_zero or item.thinking)):
        raise HTTPException(400, "Select an available thinking level")
    return template, env, access


def create(root, source, project, item):
    name = safe_id(item.name)
    if len(name) > 64 or item.stage not in stage_files(project):
        raise HTTPException(400, "Invalid candidate ID or stage")
    areas = root / "data/areas" / project["name"]
    if not project.get("maps") and areas.is_dir() and not (areas / name).is_dir():
        raise HTTPException(400, "Select a prepared candidate data directory")
    blender_clients.validate(project, source.parent, item.stage, item.platform, item.blender_mcp)
    installed = profiles(root, project)
    candidates = {c["name"] for c in project["candidates"]}
    template, env, access = resolve_profile(root, project, installed, candidates, item)
    workspace = Path(project["roots"]["workspace"]) / ("workspace_" + name)
    env_path = candidate_env(root, project, name)
    if name in candidates or name in installed or env_path.exists() or workspace.exists():
        raise HTTPException(409, "Candidate ID or workspace already exists")
    # Transfer only the model connection. Private workspace, session and listener
    # credentials belong to the new candidate; host mounts are never cloned.
    model_env = {key:env[key] for key in ("OPENAI_V1_URL","OPENAI_V1_KEY","PI_PROVIDER_ALIAS")}
    reusable = "_template_env" in template
    model_env["BLENDER_API_TOKEN"] = secrets.token_urlsafe(36)
    if not reusable and item.model is not None:
        model_env["PI_MODEL"] = item.model
    options = []
    args = iter(template["options"])
    for arg in args:
        if arg in ("--network", "--userns", "--user"):
            options.extend((arg, next(args)))
        elif arg.startswith(("--systemd=", "--cpus=")):
            options.append(arg)
    container = "blender_" + (project["name"] + "_" if project.get("maps") else "") + name
    profile = dict(name=container, workspace=str(workspace), models=template["models"], options=options)
    if reusable and template.get("vibe_image"):
        profile["vibe_image"] = template["vibe_image"]
        oauth = template.get("access", {}).get("mistral_oauth")
        if oauth:
            profile["access"] = {"mistral_oauth": oauth}
    if template.get("pi_profiles"):
        profile["pi_profiles"] = template["pi_profiles"]
    entry = dict(name=name, plot=name, model=item.model or "", stage=item.stage, session_volume=project["name"]+"_"+name)
    if project.get("maps"):
        entry.update(map_id=item.map_id, plot=item.plot or name)
    stage = str(item.stage)
    if reusable and item.model is not None:
        # Keep all other stages unconfigured, including their access and model.
        entry.update(model="", stage_model={stage: item.model}, stage_access={stage: access})
    elif access and access != "litellm_api":
        entry["default_access"] = access
    if item.model is not None and (reusable or item.platform != "pi"):
        entry["stage_platform"] = {stage: item.platform}
    if item.blender_mcp:
        entry["stage_blender_mcp"] = {stage: True}
    if item.thinking:
        if reusable:
            entry["stage_thinking"] = {stage: item.thinking}
        else:
            entry["thinking"] = item.thinking
    if item.stage_zero:
        entry.setdefault("stage_thinking", {})["0"] = item.stage_zero
    raw = json.loads(source.read_bytes())
    raw["candidates"].append(entry)
    profile_path = root / "custom" / project["name"] / "podman.json"
    env_path.parent.mkdir(mode=0o700, exist_ok=True)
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

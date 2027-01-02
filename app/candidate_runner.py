"""Start benchmark-owned Podman containers and prepare non-interactive Pi runs."""
import hashlib
import os
import shutil
import tempfile
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL
import json
import re
import shlex
import subprocess
from pathlib import Path

from fastapi import HTTPException

from . import blender_clients, map_catalog, project_prompt
from .prompt_options import SCHEME_PROMPT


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


def stage_files(project):
    if not project.get("stages_dir"):
        return {}
    # The standard workspace bind mirrors the private checkout. Use its
    # source directly so listing projects never waits for a network workspace.
    roots = project["roots"]
    name = project.get("name")
    folder = None
    if name and roots.get("git") and project["stages_dir"] in ("stages", f"custom/{name}/stages"):
        private = Path(roots["git"]) / "projects" / safe_id(name)
        source = private / "stages"
        if private.is_symlink() or source.is_symlink():
            raise HTTPException(409, "Private stage directories cannot be symbolic links")
        if source.is_dir():
            folder = source
    if folder is None:
        root = Path(roots["workspace"])
        folder = child(root, root / project["stages_dir"])
    return {int(path.stem[5:]): path for path in folder.glob("stage*.txt")
            if re.fullmatch(r"stage(?:0|[1-9][0-9]*)", path.stem)
            and not path.is_symlink() and path.is_file()}


PI_HOME = "/home/builder/.pi"
RUN_SESSION = "/tmp/benchmark-session"


def session_mode(project):
    mode = project.get("session_mode", "persistent")
    if mode not in ("persistent", "ephemeral"):
        raise HTTPException(409, "Expected persistent or ephemeral session_mode")
    if mode == "ephemeral" and project.get("remove_container_after_run") is not True:
        raise HTTPException(409, "Ephemeral sessions require remove_container_after_run")
    return mode


def initialize_session(root, project, candidate, podman):
    """Provide one inspectable named volume per project/candidate pair."""
    volume = safe_id(candidate["session_volume"])
    if volume != f"{safe_id(project['name'])}_{safe_id(candidate['name'])}":
        raise HTTPException(409, "Unexpected candidate session volume")
    directory = root / "data/pi-sessions" / volume
    sessions = directory / "sessions"
    sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
    (directory / "agent").mkdir(exist_ok=True)
    options = {"type": "none", "o": "bind", "device": str(directory)}
    cmd = [podman, "volume", "create", "--ignore"]
    for key, value in options.items():
        cmd.extend(["--opt", f"{key}={value}"])
    subprocess.run([*cmd, volume], check=True, capture_output=True, timeout=30)
    info = subprocess.check_output([podman, "volume", "inspect", volume], timeout=30)
    if json.loads(info)[0].get("Options") != options:
        raise HTTPException(409, "Candidate volume already uses a different storage location")
    if (sessions / ".reset").exists() or any(sessions.glob("*.jsonl")):
        return
    profiles = json.loads((root / "custom" / project["name"] / "podman.json").read_bytes())
    for mount in profiles[candidate["name"]]["options"]:
        source, _, destination = mount.partition(":")
        if not Path(source).is_absolute() or destination.split(":")[0] != PI_HOME + "/agent":
            continue
        legacy = Path(source) / "sessions/--workspace--"
        files = [p for p in legacy.glob("*.jsonl") if not p.is_symlink() and p.is_file()]
        if files:
            latest = max(files, key=lambda p: p.stat().st_mtime_ns)
            with tempfile.NamedTemporaryFile(dir=sessions, delete=False) as tmp:
                try:
                    with latest.open("rb") as stream:
                        shutil.copyfileobj(stream, tmp)
                    tmp.flush()
                    os.replace(tmp.name, sessions / latest.name)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        return


def candidate_env(root, project, name):
    base = root / "pi-env"
    scoped = base / safe_id(project["name"])
    # Preserve explicitly installed, shared host profiles for older projects.
    if project.get("maps") and project.get("roots", {}).get("pi_env") != str(base):
        if scoped.is_symlink():
            raise HTTPException(409, "Invalid project profile directory")
        base = scoped
    return child(base, base / (safe_id(name) + ".env"))


def area_path(root, project, candidate):
    if project.get("maps"):
        return map_catalog.plot_path(project, candidate)
    return root / "data" / "areas" / safe_id(project["name"]) / safe_id(candidate.get("plot") or candidate["name"])


def api_models(profile, provider):
    rows = json.loads(Path(profile["models"]).read_bytes())["providers"][provider]["models"]
    return sorted({row["id"] for row in rows}, key=str.casefold)


def oauth_option(profile, platform):
    if platform == "vibe":
        return profile.get("access", {}).get("mistral_oauth")


def installed_pi_profile(directory):
    """Read an operator-installed profile without exposing its environment to clients."""
    folder = Path(directory)
    if not folder.is_absolute() or not all((folder / f).is_file() for f in
                                           ("settings.json", "models.json", "access.json", ".env")):
        raise ValueError("Incomplete Pi profile")
    if (folder / ".env").stat().st_mode & 0o077:
        raise ValueError("Pi credentials must be private")
    settings = json.loads((folder / "settings.json").read_bytes())
    catalog = json.loads((folder / "models.json").read_bytes())["providers"]
    provider = settings["defaultProvider"]
    if set(catalog) != {provider}:
        raise ValueError("Expected one provider in the selected Pi profile")
    config = json.loads((folder / "access.json").read_bytes())["pi"]["litellm_api"]
    models = [m["id"] for m in catalog[provider]["models"]]
    if settings["defaultModel"] not in models:
        raise ValueError("Missing default Pi model")
    return dict(label=config["label"], models=models, thinking=config.get("thinking"), pi_provider=provider)


def pi_options(options, folder):
    """Keep container resources and workspace settings, excluding previous Pi credentials."""
    result = []
    pairs = iter(options)
    for arg in pairs:
        if arg != "-v":
            result.append(arg)
            continue
        volume = next(pairs)
        target = volume.split(":")[1]
        if not any(target == home or target.startswith(home + "/") for home in (PI_HOME, "/root/.pi")):
            result.extend(["-v", volume])
    return [*result, "-v", f"{folder}/settings.json:{PI_HOME}/agent/settings.json:ro"]


def profile_access(profile, provider, platform):
    if platform == "hermes":
        # Hermes uses API credentials only. Never copy a Pi or Vibe login.
        entries = profile_access(profile, provider, "pi")
        return {key: dict(item, thinking=[x for x in ("low", "medium", "high")
                                         if not item.get("thinking") or x in item["thinking"]])
                for key, item in entries.items() if not item.get("provider")}
    catalog = Path(profile["models"])
    file = catalog.with_name("access.json")
    configured = json.loads(file.read_bytes()).get(platform) if file.is_file() else None
    oauth = oauth_option(profile, platform)
    if configured is None:
        configured = {"litellm_api": {"label": provider}}
        if oauth:
            configured["mistral_oauth"] = {"label": "Mistral AI"}
    choices = {}
    for key, definition in configured.items():
        option = {"label": definition.get("label", key)}
        if key == "mistral_oauth" and oauth:
            option.update(models=list(oauth["models"]), thinking=oauth["thinking"])
        elif key == "litellm_api" or key in profile.get("key_files", {}):
            if key != "litellm_api" and not Path(profile["key_files"][key]).is_file():
                continue
            option["models"] = api_models(profile, provider)
        elif platform == "pi" and definition.get("provider"):
            auth_file = catalog.with_name("auth.json")
            if not auth_file.is_file() or auth_file.is_symlink():
                continue
            credential = json.loads(auth_file.read_bytes()).get(definition["provider"])
            if not isinstance(credential, dict) or not any(credential.get(k) for k in ("key", "refresh", "access")):
                continue
            option.update(provider=definition["provider"], models=definition.get("models", []))
        else:
            continue
        if definition.get("thinking"):
            option["thinking"] = definition["thinking"]
        choices[key] = option
    if platform == "pi":
        for key, folder in profile.get("pi_profiles", {}).items():
            if key in configured or key in profile.get("key_files", {}):
                raise HTTPException(409, "Conflicting Pi access ID")
            try:
                choices[key] = installed_pi_profile(folder)
            except (OSError, KeyError, ValueError, TypeError):
                # Missing optional credentials must not prevent use of the main profile.
                continue
    return choices


def validate_access(profile, provider, platform, access, model, effort):
    option = profile_access(profile, provider, platform).get(access)
    if not option or model not in option["models"]:
        raise HTTPException(400, "Select a model available with this access")
    if option.get("thinking") and effort not in option["thinking"] and not (platform == "hermes" and effort is None):
        raise HTTPException(400, "Select an available thinking level")
    return option


def prepare(root, project, candidate, *, scheme=False):
    name = safe_id(candidate["name"])
    runners = root / "custom" / safe_id(project["name"]) / "podman.json"
    profiles = json.loads(runners.read_bytes()) if runners.is_file() else {}
    profile = profiles.get(name)
    if not profile:
        raise HTTPException(409, "Candidate has no installed Podman profile")
    workspace = child(project["roots"]["workspace"], candidate.get("workspace") or
                      Path(project["roots"]["workspace"]) / f"workspace_{name}")
    env = candidate_env(root, project, name)
    if not env.is_file() or not workspace.is_dir():
        raise HTTPException(409, "Candidate environment or workspace is missing")
    if env.stat().st_mode & 0o077:
        raise HTTPException(409, "Candidate credentials must be private")
    if project.get("stages_dir"):
        stage = stage_files(project).get(candidate.get("stage"))
        if stage is None or not stage.read_text().strip():
            raise HTTPException(409, "Selected stage is unavailable")
        if stage.is_relative_to(workspace):
            raise HTTPException(409, "The private stage directory must be outside the candidate workspace")
    else:
        stage = select_stage(workspace, candidate)
    config = dict(line.split("=", 1) for line in env.read_text().splitlines()
                  if line.strip() and not line.lstrip().startswith("#"))
    provider = config["PI_PROVIDER_ALIAS"]
    stage_key = stage.stem.removeprefix("stage")
    model = candidate.get("stage_model", {}).get(stage_key, candidate["model"])
    platform = candidate.get("stage_platform", {}).get(stage_key, "pi")
    if platform not in ("pi", "vibe", "hermes"):
        raise HTTPException(409, "Unsupported stage platform")
    access = candidate.get("stage_access", {}).get(stage_key, candidate.get("default_access", "litellm_api"))
    effort = candidate.get("stage_thinking", {}).get(stage_key, candidate.get("thinking"))
    selected = validate_access(profile, provider, platform, access, model, effort)
    if selected.get("pi_provider"):
        folder = Path(profile["pi_profiles"][access])
        provider = selected["pi_provider"]
        env = folder / ".env"
        profile = dict(profile, models=str(folder / "models.json"), options=pi_options(profile["options"], folder))
        profile.pop("catalog_mount", None)
    native = selected.get("provider")
    if native:
        provider = native
    if access in profile.get("key_files", {}):
        env = Path(profile["key_files"][access])
        if env.stat().st_mode & 0o077:
            raise HTTPException(409, "Candidate credentials must be private")
    oauth = oauth_option(profile, platform) if access == "mistral_oauth" else None
    container = safe_id(profile["name"])
    args = ["--pull=never", "--name", container, *([] if oauth or native else ["--env-file", str(env)]),
            "-e", "PI_OFFLINE=1", "-e", "PI_MODEL=" + model, "-v", f"{workspace}:/workspace:rw"]
    stage_target = f"/instructions/{stage.name}"
    args.extend(["-v", f"{stage}:{stage_target}:ro"])
    prompt = f"Read {stage_target} with your file tool, then carry out the selected stage in /workspace."
    helper = stage.parent / "mcprep_ready.py"
    if project.get("stages_dir") and helper.is_file() and not helper.is_symlink():
        args.extend(["-v", f"{helper}:/instructions/mcprep_ready.py:ro"])
    area = area_path(root, project, candidate)
    if project.get("maps") or area.parent.is_dir():
        if not area.is_dir():
            raise HTTPException(409, "Candidate data directory is missing")
        args.extend(["-v", f"{area}:/data:ro", "-e", "BENCHMARK_DATA_DIR=/data"])
        inputs = [f"/data/{name}" for name in ("spec.json", "passfile.json", "init.txt", "INFRAPROMPT.txt")
                  if (area / name).is_file()]
        if inputs:
            prompt += " Read-only candidate references: " + ", ".join(inputs) + ". Follow the selected stage for this pass."
        for shared in workspace.glob("gen-map_Export_*/areas"):
            if shared.is_dir():
                args.extend(["--tmpfs", f"/workspace/{shared.relative_to(workspace)}:ro,size=4k"])
    instructions = Path(os.environ.get("ORCHESTRATOR_PROJECTS", root / "data/projects")) / safe_id(project["name"])
    mcp = candidate.get("stage_blender_mcp", {}).get(stage_key, False)
    blender_clients.validate(project, instructions, int(stage_key), platform, mcp)
    if mcp:
        args.extend(["-e", "BLENDER_MCP_ENABLED=1", "-v",
                     f"{Path(__file__).with_name('blender.mjs')}:{blender_clients.PI_EXTENSION}:ro"])
    instruction_files = []
    if (instructions / "prompt.txt").exists():
        if not area.is_dir():
            raise HTTPException(409, "The project prompt requires candidate data.")
        prompt = project_prompt.render(project_prompt.read(instructions), stage.name, project_prompt.read_env(instructions))
        for filename in ("infra.txt", "mcprep_skill.txt"):
            source = instructions / filename
            if source.is_symlink() or not source.is_file():
                raise HTTPException(409, f"Missing project instruction file: {filename}")
            instruction_files.append(source.stat().st_ino)
            args.extend(["-v", f"{source}:/instructions/{filename}:ro"])
    if project.get("stages_dir"):
        for path in workspace.rglob("stage*.txt"):
            match = re.fullmatch(r"stage([0-9]+)\.txt", path.name)
            if match and int(match[1]) > candidate["stage"]:
                target = path.relative_to(workspace)
                if path.is_symlink() or ":" in str(target):
                    raise HTTPException(409, "Unsafe future stage in workspace")
                args.extend(["-v", f"/dev/null:/workspace/{target}:ro"])
    if profile["workspace"] != str(workspace):
        raise HTTPException(409, "Workspace differs from the installed candidate profile")
    catalog = Path(profile["models"])
    ephemeral = session_mode(project) == "ephemeral"
    volume = None if ephemeral else candidate.get("session_volume")
    if volume:
        if safe_id(volume) != f"{project['name']}_{name}":
            raise HTTPException(409, "Unexpected candidate session volume")
        args.extend(["-v", f"{volume}:{PI_HOME}:nocopy"])
    args.extend(profile["options"])
    if native and not any(opt.split(":")[1:2] == [PI_HOME + "/agent"] for opt in profile["options"]):
        args.extend(["-v", f"{catalog.parent}:{PI_HOME}/agent:rw"])
    model_mount = f"{catalog}:/home/builder/.pi/agent/models.json:ro"
    if profile.get("catalog_mount", model_mount) != model_mount:
        raise HTTPException(409, "Pi catalog mount differs from the installed model file")
    args.extend(["-v", model_mount])
    # The default API profile may only supply models.json in podman.json.
    # Keep settings independent of the session volume, including ephemeral runs.
    settings_bind = None
    if platform == "pi" and not native:
        target = f"{PI_HOME}/agent/settings.json"
        mounts = [value for flag, value in zip(args, args[1:])
                  if flag == "-v" and value.split(":")[1:2] == [target]]
        settings = catalog.with_name("settings.json")
        if settings.is_symlink():
            raise HTTPException(409, "Pi settings must be a regular file")
        if settings.is_file():
            mount = f"{settings}:{target}:ro"
            if not mounts:
                args.extend(["-v", mount])
            elif mounts != [mount]:
                raise HTTPException(409, "Pi settings mount differs from the selected profile")
            metadata = settings.stat()
            settings_bind = (metadata.st_dev, metadata.st_ino)
    image = project["image"]
    if platform == "vibe":
        image = profile.get("vibe_image")
        if not image:
            raise HTTPException(409, "No Vibe image installed for this profile")
        volume_name = safe_id(project["name"]) + "_" + name + "_vibe"
        if ephemeral:
            session = str(uuid4())
            args.extend(["-e", "VIBE_SESSION_LOGGING__SAVE_DIR=" + RUN_SESSION])
        else:
            session = str(UUID(profile["vibe_session"])) if profile.get("vibe_session") else str(uuid5(NAMESPACE_URL, volume_name))
        if oauth:
            provider = oauth["models"][model]
            config_file = oauth["config"]
            tasks = instructions / "tasks.json"
            if ephemeral and tasks.is_file() and not tasks.is_symlink():
                # Only the project's generic subscription choice follows Vibe's
                # account catalog. Preserve explicit pins and resumed sessions.
                agent = json.loads(tasks.read_bytes()).get("agent", {})
                if agent.get("vibe_subscription_default") == model:
                    provider = ""
                    config_file = Path(__file__).with_name("vibe_subscription.toml")
            args.extend(["-e", "BENCHMARK_VIBE_OAUTH=1",
                         "-v", f"{safe_id(oauth['volume'])}:/home/builder/.vibe:nocopy",
                         "-v", f"{config_file}:/home/builder/.vibe/config.toml:ro"])
            if not ephemeral:
                args.extend(["-v", f"{oauth['sessions']}:/home/builder/.vibe/logs/session:rw"])
        else:
            args.extend(["-e", "VIBE_MODEL=" + model, "-e", "VIBE_PROVIDER_ALIAS=" + provider])
            if not ephemeral:
                args.extend(["-v", f"{volume_name}:/home/builder/.vibe:nocopy"])
        args.extend([
                     "-v", f"{root}/app/vibe_stage.py:/usr/local/lib/benchmark-vibe-stage.py:ro"])
        # Podman creates a fresh named volume owned by root. The provisioned
        # Vibe home must be writable by the builder account.
    preprocessing = project.get("image_preprocessing")
    adapter = "/usr/local/lib/benchmark-images"
    if preprocessing is not None:
        if (not isinstance(preprocessing, dict) or type(preprocessing.get("min_pixels")) is not int
                or not 1 <= preprocessing["min_pixels"] <= 65536
                or preprocessing.get("resampling") != "nearest"):
            raise HTTPException(409, "Invalid project image preprocessing policy")
        args.extend(["-v", f"{Path(__file__).resolve().parent}/image_preprocessing:{adapter}:ro",
                     "-e", f"BENCHMARK_MIN_IMAGE_PIXELS={preprocessing['min_pixels']}"])
        if platform == "vibe":
            args.extend(["-e", f"PYTHONPATH={adapter}"])
    args.append(image)
    owner = project["name"] + "/" + name
    # Podman captures the inode of a single-file bind when creating the container.
    stat = catalog.stat()
    digest = hashlib.sha256(json.dumps([args, instruction_files, stat.st_dev, stat.st_ino, settings_bind, stage.stat().st_ino,
                                     helper.stat().st_ino if helper.is_file() else None]).encode()
                            + env.read_bytes()).hexdigest()
    if ephemeral:
        # A stopped container would still point at the previous job's mounts.
        digest = uuid4().hex
    if scheme:
        prompt = prompt.rstrip() + "\n\n" + SCHEME_PROMPT
    argv = shlex.split(project["exec_command"])
    if mcp:
        prompt += ("\n\nFor this run use Blender MCP instead of the blender-run shell command in infra.txt. "
                   "Start with get_scene_info. Read and edit files in /workspace. "
                   "Use execute_blender_code to run the saved build script inside this same Blender session. "
                   "Keep the required delivery paths. Do not start another Blender process.")
    if platform == "hermes":
        argv = ["hermes", "--model", model, "--reasoning", effort or "", prompt]
    elif platform == "vibe":
        effort = candidate.get("stage_thinking", {}).get(stage_key, candidate.get("thinking"))
        argv = ["python3", "/usr/local/lib/benchmark-vibe-stage.py", session, provider, effort or "", prompt]
    elif argv == ["pi", "%stage_txt%"]:
        argv = ["pi", "--provider", provider, "--model", model]
        if mcp:
            argv.extend(["--extension", blender_clients.PI_EXTENSION])
        if preprocessing is not None:
            argv.extend(["--extension", f"{adapter}/images.mjs"])
        overrides = candidate.get("stage_thinking", {})
        if not isinstance(overrides, dict):
            raise HTTPException(409, "Expected thinking levels keyed by stage")
        effort = overrides.get(stage.stem.removeprefix("stage"), candidate.get("thinking"))
        if effort is not None:
            if effort not in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
                raise HTTPException(409, "Unsupported Pi thinking level")
            argv.extend(["--thinking", effort])
        if ephemeral:
            argv.extend(["--session-dir", RUN_SESSION])
        elif volume:
            argv.extend(["--session-dir", PI_HOME + "/sessions", "--continue", "--name", "default"])
        argv.extend(["--print", prompt])
    else:
        if ephemeral:
            raise HTTPException(409, "Ephemeral sessions require a managed agent command")
        argv = [arg.replace("%stage_txt%", prompt) for arg in argv]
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

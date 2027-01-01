"""Optional per-pass renderer supplied by the private project, never by the workspace."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess

from . import project_prompt
from .gallery_publish import publish_pass
from .candidate_runner import safe_id


class DeliveryError(RuntimeError):
    """Safe to expose to operators. Never include untrusted file content or names."""

    def __init__(self, message, *, phase="Check delivery"):
        super().__init__(message)
        self.phase = phase


def next_delivery_stem(stage, month, names):
    prefix = f"stage{int(stage[5:-4]):02d}_{month}"
    # Reserve even incomplete and legacy (YYYY.MM_N) passes. Never echo names
    # from the writable workspace into the agent prompt or the operator log.
    pattern = re.compile(re.escape(prefix) + r"[._]([0-9]+)_")
    used = (int(m[1]) for name in names if (m := pattern.match(name)))
    return f"{prefix}.{max(used, default=0) + 1}_build"


def snapshots(folder):
    files = {}
    for path in folder.glob("*.blend"):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            files[path.name] = (stat.st_mtime_ns, stat.st_size)
    return files


def configure_pi_vision(args, argv, runtime, config, views):
    """Enable image tools independently of automatic prompt attachments."""
    if argv[:1] != ["pi"] or "--provider" not in argv or "--model" not in argv:
        return
    provider = argv[argv.index("--provider") + 1]
    model = argv[argv.index("--model") + 1]
    effort = argv[argv.index("--thinking") + 1] if "--thinking" in argv else None
    target = ":/home/builder/.pi/agent/models.json:ro"
    index = next((i for i, arg in enumerate(args) if arg.endswith(target)), None)
    if index is None:
        return
    catalog = json.loads(Path(args[index].removesuffix(target)).read_bytes())
    models = catalog["providers"].get(provider, {}).get("models", [])
    entry = next((m for m in models if m["id"] == model), None)
    if entry is None:
        return
    # Some gateway aliases advertise no modalities. Only enable known vision
    # tiers for this job, without editing the shared, periodically synced file.
    if "input" not in entry:
        tiers = config.get("pi_vision_tiers", {}).get(provider, {}).get(model, [])
        if effort in tiers:
            entry["input"] = ["text", "image"]
            overlay = runtime / "models.json"
            overlay.write_text(json.dumps(catalog))
            overlay.chmod(0o600)
            args[index] = f"{overlay}{target}"
    if "pi" in config.get("attach_images", []) and "image" in entry.get("input", []):
        argv[-1:-1] = [f"@/review/{view}.png" for view in views]


def configure_review(project, args, argv, runtime, config, views, stage):
    filename = config.get("review_prompt")
    if not filename:
        return
    if not re.fullmatch(r"[a-zA-Z0-9_-]+[.]txt", filename):
        raise ValueError("Invalid review prompt filename")
    source = project / filename
    if source.is_symlink() or not source.is_file():
        raise ValueError("Missing or invalid review prompt")
    agents = config.get("attach_images", [])
    vibe = argv[:2] == ["python3", "/usr/local/lib/benchmark-vibe-stage.py"]
    prefix = "@" if vibe and "vibe" in agents else ""
    files = "\n".join(f"{prefix}/review/{name}.png" for name in views)
    variables = {**project_prompt.read_env(project), "REVIEW_IMAGES": files}
    prompt = project_prompt.render(source.read_text(), stage, variables)
    argv[-1] += "\n\n" + prompt.strip()
    if vibe:
        argv.append("--review")
    elif "pi" in agents or config.get("pi_vision_tiers"):
        configure_pi_vision(args, argv, runtime, config, views)


def read_tasks(project, stage):
    """Only predefined actions can run. Project data cannot supply host commands."""
    path = project / "tasks.json"
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("Invalid project task file")
    tasks = json.loads(path.read_text())
    if tasks.get("version") != 1 or type(tasks.get("from_stage")) is not int or tasks["from_stage"] < 0:
        raise ValueError("Invalid project task version or stage")
    for section, key in (("before_agent", "render_previous"), ("after_agent", "render_export")):
        if type(tasks.get(section, {}).get(key)) is not bool:
            raise ValueError(f"Expected a boolean for {section}.{key}")
    if type(tasks["before_agent"].get("isolate_stage", False)) is not bool:
        raise ValueError("Expected a boolean for before_agent.isolate_stage")
    for section, key in (("before_agent", "load_scene"), ("before_agent", "blender_mcp_quadlet"),
                         ("before_agent", "prepare_previous"), ("before_agent", "base_with_previous"),
                         ("after_agent", "audit_scene")):
        if type(tasks[section].get(key, False)) is not bool:
            raise ValueError(f"Expected a boolean for {section}.{key}")
    if tasks["before_agent"].get("prepare_previous") and not tasks["before_agent"]["render_previous"]:
        raise ValueError("prepare_previous requires render_previous")
    scene = tasks["before_agent"].get("base_scene")
    if scene is not None and (not isinstance(scene, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+[.]blend", scene)):
        raise ValueError("Invalid base scene filename")
    if tasks["before_agent"].get("base_with_previous") and not scene:
        raise ValueError("base_with_previous requires a base scene")
    delivery = tasks["after_agent"].get("require_delivery", False)
    if type(delivery) is not bool or (delivery and not tasks["after_agent"]["render_export"]):
        raise ValueError("Delivery checks require a render export")
    agent = tasks.get("agent", {})
    if not isinstance(agent, dict) or not isinstance(agent.get("attach_images", []), list):
        raise ValueError("Invalid agent task settings")
    if any(name not in ("pi", "vibe") for name in agent.get("attach_images", [])):
        raise ValueError("Unsupported image attachment target")
    if stage < tasks["from_stage"]:
        return None
    if tasks["before_agent"]["render_previous"] or tasks["after_agent"]["render_export"]:
        return tasks
    return None


def base_input(project, area, tasks, *, previous):
    """Return a validated, read-only project input for builds and previews."""
    before = tasks["before_agent"] if tasks else {}
    base = before.get("base_scene")
    if not base or (previous and not before.get("base_with_previous")):
        return None
    mapped = area.parent.name == "plots" and area.parents[2].name == "maps"
    scene = (area.parents[1] if mapped else area.parent) / base
    if ((not mapped and scene.parent.name != project.name) or scene.resolve() != scene
            or not scene.is_file() or not scene.stat().st_size):
        raise ValueError("Missing or invalid project base scene")
    return scene


def previous_build(project, candidate, relative, before):
    # Only published candidate runs are eligible. A crashed pass may have left
    # a newer but incomplete snapshot in the writable workspace.
    runs = project / "candidates" / candidate / "runs"
    history = []
    for path in runs.glob("*/run.json"):
        if path.resolve() != path:
            raise ValueError("Invalid run manifest path")
        record = json.loads(path.read_text())
        if record.get("candidate") == candidate and record.get("project") == project.name and record.get("finished"):
            history.append((record["finished"], path.parent, record))
    for _, run, record in sorted(history, reverse=True):
        folder = run / "files" / relative
        if folder.resolve() != folder:
            raise ValueError("Invalid run export path")
        names = snapshots(folder)
        # For a legacy run with several saves, prefer the last workspace
        # save. A Git checkout does not preserve the original timestamps.
        for name in sorted(names, key=lambda n: (before.get(n, (0, 0))[0], n), reverse=True):
            blend = folder / name
            audit = folder / (blend.stem + "_audit.json")
            if audit.is_file() and not audit.is_symlink():
                return blend, audit, record
    return None


@dataclass
class RenderPass:
    plot: str
    export: Path
    host_export: Path
    before: dict
    views: tuple
    render_export: bool
    owner: str
    stage: str
    model: str | None
    review: Path | None = None
    previous: tuple | None = None
    require_delivery: bool = False
    check: dict | None = None
    existing: frozenset = frozenset()
    load_scene: bool = False
    audit_scene: bool = False
    blender_mcp_quadlet: bool = False
    mcp_client: bool = False
    agent_input: Path | None = None

    def open_scene(self, podman, container, delivery=None):
        # The in-container API accepts workspace scripts only. Its execution
        # takes place in the same Blender process as MCP and the preview pass.
        target = str(self.export / delivery) if delivery else (
            "/instructions/previous.blend" if self.previous else "/instructions/base.blend")
        code = ("import runpy\nrunpy.run_path('/instructions/render.py')['load_plot']("
                + repr(target) + ", audit=" + repr(bool(delivery)) + ")\n")
        launch = """
import socket, subprocess, sys, tempfile, time
if sys.argv[1] == "1":
    for attempt in range(90):
        try:
            with socket.create_connection(("127.0.0.1", 8000), timeout=1):
                break
        except OSError:
            time.sleep(1)
    else:
        raise SystemExit("Blender MCP unavailable")
with tempfile.NamedTemporaryFile(mode="w", dir="/workspace", prefix=".scene-", suffix=".py") as f:
    f.write(sys.stdin.read())
    f.flush()
    raise SystemExit(subprocess.run(["blender-run", f.name]).returncode)
"""
        result = subprocess.run([podman, "exec", "-i", "--user", "builder", "--workdir", "/workspace",
                                 container, "python3", "-c", launch, str(int(self.blender_mcp_quadlet or self.mcp_client))],
                                input=code.encode(), timeout=300)
        if result.returncode:
            if not delivery:
                raise DeliveryError("Unable to load the selected Blender scene.", phase="Load scene")
            raise DeliveryError("Scene audit failed. Check the project geometry requirements.")


    def prepare_review(self, args, runtime, project, candidate, relative, *, prepare_previous=False):
        source = self.check["previous"] if self.check else previous_build(project, candidate, relative, self.before)
        if not source:
            print(f"No prior build for {self.plot}; skipping preview.", flush=True)
            return
        self.review = runtime / "review"
        staging = runtime / "preview"
        self.review.mkdir(mode=0o700)
        staging.mkdir(mode=0o700)
        blend, audit, record = source
        self.previous = (blend, record)
        if prepare_previous:
            # The preview runs before the agent. Only a per-run copy is ever mounted.
            # Keep the Blender service's fixed snapshot, plot, --preview contract.
            (staging / "prepare-input").mkdir(mode=0o700)
            self.agent_input = runtime / "previous.blend"
            shutil.copyfile(blend, self.agent_input)
            blend = self.agent_input
        print(f"Preparing {self.plot} review from {blend.name}", flush=True)
        args[-1:-1] = [
            "-v", f"{blend}:/instructions/previous.blend:ro",
            "-v", f"{audit}:/instructions/previous_audit.json:ro",
            "-v", f"{staging}:/run/benchmark-preview:rw",
            "-v", f"{self.review}:/review:ro",
        ]

    def preview(self, podman, container):
        if self.review is None:
            return 0
        code = self.blender(podman, container, "/instructions/previous.blend", "--preview")
        if code:
            return code
        if self.agent_input:
            prepared = self.review.parent / "preview" / "prepare-input" / "prepared.blend"
            if prepared.resolve() != prepared or not prepared.is_file() or not prepared.stat().st_size:
                raise DeliveryError("Missing prepared scene.", phase="Preview")
            # Preserve the inode already bound read-only inside the container.
            shutil.copyfile(prepared, self.agent_input)
            prepared.unlink()
        # The host publishes the images into the read-only mount before the
        # agent starts. Neither directory is part of the workspace or Git.
        for view in self.views:
            source = self.review.parent / "preview" / (view + ".png")
            if source.is_symlink() or not source.is_file() or not source.stat().st_size:
                raise RuntimeError(f"Missing preview for {view}")
            source.replace(self.review / source.name)
        # Attribute the review to the source build, never to the incoming agent.
        previous, record = self.previous
        if not self.check and previous.is_file():
            publish_pass(self.owner, record.get("stage"), record.get("model"),
                         self.host_export / previous.name,
                         {v: self.review / (v + ".png") for v in self.views}, review=previous)
        print(f"{len(self.views)} review images ready for {self.plot}", flush=True)
        return 0

    def check_delivery(self):
        if self.host_export.resolve() != self.host_export:
            raise ValueError("The export directory changed during the build")
        current = snapshots(self.host_export)
        changed = [name for name, stamp in current.items() if stamp != self.before.get(name)]
        if not self.require_delivery:
            if not changed:
                raise DeliveryError("No new or changed Blender snapshot. Export skipped.")
            return max(changed, key=lambda n: (current[n], n))

        prefix = f"stage{int(self.stage[5:-4]):02d}_"
        pattern = re.escape(prefix) + r"\d{4}\.(?:0[1-9]|1[0-2])\.\d+_[a-z0-9_-]+\.blend"
        fresh = [n for n in changed if n not in self.existing and re.fullmatch(pattern, n)]
        if not fresh:
            if any(n not in self.existing for n in changed):
                raise DeliveryError(f"Invalid delivery filename. A new Blender snapshot exists; expected {prefix}YYYY.MM.N_subject.blend (dot before pass number). Export skipped.")
            raise DeliveryError(f"Missing delivery. Expected a new {prefix}*.blend, _build.py and _audit.json. Export skipped.")
        if self.check and (fresh != [self.check["stem"] + ".blend"] or len(changed) != 1):
            raise DeliveryError("Expected exactly the reserved delivery.")
        name = max(fresh, key=lambda n: (current[n], n))
        scene = self.host_export / name
        script = scene.with_name(scene.stem + "_build.py")
        audit = scene.with_name(scene.stem + "_audit.json")
        for path, label in ((scene, ".blend"), (script, "_build.py"), (audit, "_audit.json")):
            if (path.name in self.existing or path.is_symlink() or not path.is_file()
                    or not path.stat().st_size):
                raise DeliveryError(f"Incomplete delivery. Expected a new, nonempty {label} for the same build. Export skipped.")
        with scene.open("rb") as stream:
            # Blender saves may be uncompressed, gzip or Zstandard.
            if not stream.read(8).startswith((b"BLENDER", b"\x1f\x8b", b"\x28\xb5\x2f\xfd")):
                raise DeliveryError("Invalid Blender snapshot header. Export skipped.")
        try:
            if audit.stat().st_size > 8 * 1024 * 1024:
                raise ValueError
            record = json.loads(audit.read_bytes())
            if not isinstance(record, dict) or not record:
                raise ValueError
        except (ValueError, RecursionError):
            raise DeliveryError("Invalid delivery audit. Expected a nonempty JSON object. Export skipped.") from None
        return name

    def run(self, podman, container, name=None):
        if name is None:
            name = self.check_delivery()
        print(f"Rendering {self.plot} from {name}", flush=True)
        code = self.blender(podman, container, str(self.export / name))
        if code == 0 and not self.check:
            source = self.host_export / name
            publish_pass(self.owner, self.stage, self.model, source,
                         {v: source.with_name(f"{source.stem}_{v}.png") for v in self.views})
        return code

    def blender(self, podman, container, snapshot, *options):
        return subprocess.run([
            podman, "exec", "--user", "builder", "-e", "HOME=/home/builder",
            "--workdir", "/workspace", container, "blender", "--background",
            "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
            "--python", "/instructions/render.py", "--", snapshot, self.plot, *options,
        ]).returncode


def isolate_stage(args, runtime, mounts, stage):
    """Shadow stale selectors for this job only. Never edit shared or archived files."""
    level = int(stage[5:-4])
    area = mounts["/data"]
    workspace = mounts["/workspace"]
    plot = safe_id(area.name)
    view = runtime / "passfile.json"
    view.write_text(json.dumps({
        "area": plot, "spec": "spec.json", "selected_stage": level,
        "next_open_level": level, "instructions": f"/instructions/{stage}",
    }) + "\n")
    view.chmod(0o444)
    # Older candidates keep their working plan in area/<plot>. A single-file
    # overlay leaves the rest of the Nextcloud workspace writable.
    for folder, target in ((area, "/data"), (workspace, "/workspace"),
                           (workspace / "area" / plot, f"/workspace/area/{plot}")):
        if not folder.is_dir() or folder.resolve() != folder:
            continue
        for name in ("passfile.json", "prompt.txt", "init.txt", "INFRAPROMPT.txt"):
            path = folder / name
            if path.is_file() and not path.is_symlink():
                source = view if name == "passfile.json" else "/dev/null"
                args[-1:-1] = ["-v", f"{source}:{target}/{name}:ro"]
    args[-1:-1] = ["-e", f"BENCHMARK_STAGE={level}"]


def prepare_render(args, runtime, owner, argv=None, *, check=None):
    # Use the exact stage and candidate mounts frozen for this job, even if the UI
    # changes the project while other candidates are running.
    mounts = {}
    for flag, value in zip(args, args[1:]):
        if flag == "-v":
            parts = value.split(":")
            if len(parts) >= 2:
                mounts[parts[1]] = Path(parts[0])
    guide = mounts.get("/instructions/infra.txt")
    stage = next((Path(p).name for p in mounts if re.fullmatch(r"/instructions/stage[0-9]+\.txt", p)), None)
    if not guide or not stage:
        return None
    tasks = read_tasks(guide.parent, int(stage[5:-4]))
    if tasks is None:
        return None
    directory = guide.parent / "render"
    for filename in ("render.py", "render.json"):
        source = directory / filename
        if directory.is_symlink() or source.is_symlink() or not source.is_file():
            raise ValueError(f"Missing or invalid private renderer file: {filename}")
        args[-1:-1] = ["-v", f"{source}:/instructions/{filename}:ro"]
    export = Path(project_prompt.render("$EXPORT", stage, project_prompt.read_env(guide.parent)))
    relative = export.relative_to("/workspace")
    if ".." in relative.parts:
        raise ValueError("The export directory must be inside /workspace")
    host_export = mounts["/workspace"] / relative
    if host_export.resolve() != host_export:
        raise ValueError("Expected a direct export directory")
    views = tuple(safe_id(key) for key in json.loads((directory / "render.json").read_bytes())["views"])
    if not views:
        raise ValueError("No views configured for rendering")
    model = next((value[11:] for value in args if value.startswith("VIBE_MODEL=")), None)
    if argv and "--model" in argv:
        model = argv[argv.index("--model") + 1]
    job = RenderPass(safe_id(mounts["/data"].name), export, host_export, snapshots(host_export),
                     views, tasks["after_agent"]["render_export"], owner, stage, model)
    job.check = check
    if check:
        check["views"] = views
    job.require_delivery = bool(check) or tasks["after_agent"].get("require_delivery", False)
    if job.require_delivery and host_export.exists():
        job.existing = frozenset(path.name for path in host_export.iterdir())
    if job.require_delivery and argv:
        month = datetime.now(timezone.utc).strftime("%Y.%m")
        stem = check["stem"] if check else next_delivery_stem(stage, month, job.existing)
        argv[-1] += (f"\n\nUse this exact delivery stem: {stem}. Write {stem}.blend, "
                     f"{stem}_build.py and {stem}_audit.json in {export}. "
                     "Use those same paths inside your script and audit, and verify all three files before exiting.")
    if tasks["before_agent"]["render_previous"] or (check and check["previous"]):
        project, _, candidate = owner.partition("/")
        if project != guide.parent.name:
            raise ValueError("Candidate and instruction projects differ")
        job.prepare_review(args, runtime, guide.parent, safe_id(candidate), relative,
                           prepare_previous=tasks["before_agent"].get("prepare_previous", False))
    scene = base_input(guide.parent, mounts["/data"], tasks, previous=bool(job.previous))
    if scene:
        args[-1:-1] = ["-v", f"{scene}:/instructions/base.blend:ro"]
    job.load_scene = tasks["before_agent"].get("load_scene", False)
    job.audit_scene = tasks["after_agent"].get("audit_scene", False)
    job.blender_mcp_quadlet = tasks["before_agent"].get("blender_mcp_quadlet", False)
    job.mcp_client = "BLENDER_MCP_ENABLED=1" in args
    if job.mcp_client and not job.load_scene:
        raise ValueError("Blender MCP clients require scene loading")
    if job.blender_mcp_quadlet and not job.load_scene:
        raise ValueError("Blender MCP requires scene loading")
    if job.load_scene and not (scene or job.previous):
        raise ValueError("Scene loading requires a previous delivery or base scene")
    if tasks["before_agent"].get("isolate_stage"):
        isolate_stage(args, runtime, mounts, stage)
    if job.review and argv:
        configure_review(guide.parent, args, argv, runtime, tasks.get("agent", {}), views, stage)
    return job

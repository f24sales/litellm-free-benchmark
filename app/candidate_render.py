"""Optional per-pass renderer supplied by the private project, never by the workspace."""
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess

from . import project_prompt
from .gallery_publish import publish_pass
from .candidate_runner import safe_id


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

    def prepare_review(self, args, runtime, project, candidate, relative):
        source = previous_build(project, candidate, relative, self.before)
        if not source:
            print(f"No prior build for {self.plot}; skipping preview.", flush=True)
            return
        self.review = runtime / "review"
        staging = runtime / "preview"
        self.review.mkdir(mode=0o700)
        staging.mkdir(mode=0o700)
        blend, audit, record = source
        self.previous = (blend, record)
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
        # The host publishes the images into the read-only mount before the
        # agent starts. Neither directory is part of the workspace or Git.
        for view in self.views:
            source = self.review.parent / "preview" / (view + ".png")
            if source.is_symlink() or not source.is_file() or not source.stat().st_size:
                raise RuntimeError(f"Missing preview for {view}")
            source.replace(self.review / source.name)
        # Attribute the review to the source build, never to the incoming agent.
        previous, record = self.previous
        if previous.is_file():
            publish_pass(self.owner, record.get("stage"), record.get("model"),
                         self.host_export / previous.name,
                         {v: self.review / (v + ".png") for v in self.views}, review=previous)
        print(f"{len(self.views)} review images ready for {self.plot}", flush=True)
        return 0

    def run(self, podman, container):
        if self.host_export.resolve() != self.host_export:
            raise ValueError("The export directory changed during the build")
        current = snapshots(self.host_export)
        changed = [name for name, stamp in current.items() if stamp != self.before.get(name)]
        if not changed:
            raise RuntimeError("The build produced no new or changed Blender snapshot.")
        name = max(changed, key=lambda n: (current[n], n))
        print(f"Rendering {self.plot} from {name}", flush=True)
        code = self.blender(podman, container, str(self.export / name))
        if code == 0:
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


def prepare_render(args, runtime, owner, argv=None):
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
    if tasks["before_agent"]["render_previous"]:
        project, _, candidate = owner.partition("/")
        if project != guide.parent.name:
            raise ValueError("Candidate and instruction projects differ")
        job.prepare_review(args, runtime, guide.parent, safe_id(candidate), relative)
    if job.review and argv:
        configure_review(guide.parent, args, argv, runtime, tasks.get("agent", {}), views, stage)
    return job

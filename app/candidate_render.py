"""Optional per-pass renderer supplied by the private project, never by the workspace."""
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess

from . import project_prompt
from .candidate_runner import safe_id


def snapshots(folder):
    files = {}
    for path in folder.glob("*.blend"):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            files[path.name] = (stat.st_mtime_ns, stat.st_size)
    return files


@dataclass
class RenderPass:
    plot: str
    export: Path
    host_export: Path
    before: dict

    def run(self, podman, container):
        if self.host_export.resolve() != self.host_export:
            raise ValueError("The export directory changed during the build")
        current = snapshots(self.host_export)
        changed = [name for name, stamp in current.items() if stamp != self.before.get(name)]
        if not changed:
            raise RuntimeError("The build produced no new or changed Blender snapshot.")
        name = max(changed, key=lambda n: (current[n], n))
        print(f"Rendering {self.plot} from {name}", flush=True)
        return subprocess.run([
            podman, "exec", "--user", "builder", "-e", "HOME=/home/builder",
            "--workdir", "/workspace", container, "blender", "--background",
            "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
            "--python", "/instructions/render.py", "--", str(self.export / name), self.plot,
        ]).returncode


def prepare_render(args):
    # Use the exact stage and candidate mounts frozen for this job, even if the UI
    # changes the project while other candidates are running.
    mounts = {}
    for flag, value in zip(args, args[1:]):
        if flag == "-v":
            parts = value.split(":")
            if len(parts) >= 2:
                mounts[parts[1]] = Path(parts[0])
    guide = mounts.get("/instructions/infra.txt")
    stage = next((Path(p).name for p in mounts if re.fullmatch(r"/instructions/stage[1-9][0-9]*\.txt", p)), None)
    if not guide or not stage:
        return None
    directory = guide.parent / "render"
    if not directory.exists():
        return None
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
    return RenderPass(safe_id(mounts["/data"].name), export, host_export, snapshots(host_export))

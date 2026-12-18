"""Collect new and changed workspace files in one private Git directory per run."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit

from fastapi import HTTPException


def inventory(workspace):
    files = {}
    def fail(error):
        raise error
    for directory, dirs, names in os.walk(workspace, onerror=fail):
        dirs[:] = [d for d in dirs if not d.startswith(".") and
                   not (Path(directory) / d).is_symlink()]
        for name in names:
            if name.startswith(".") or name.endswith((".env", ".pem", ".key")):
                continue
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                files[path.relative_to(workspace)] = (info.st_size, info.st_mtime_ns)
    return files


def git(repo, *args, error):
    cmd = ["git", "-C", str(repo), *args]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise HTTPException(502, error)
    return result.stdout.strip()


def private_repo(project):
    repo = Path(project["roots"]["git"]).resolve(strict=True)
    remote = git(repo, "remote", "get-url", "--push", "origin", error="Private Git remote unavailable")
    url = urlsplit(remote)
    if url.hostname == "github.com" and url.scheme in {"ssh", "https"}:
        name = url.path.strip("/")
    elif remote.startswith("git@github.com:"):
        name = remote.split(":", 1)[1]
    else:
        raise HTTPException(409, "Expected the private benchmark repository")
    if name.removesuffix(".git") != "f24sales/litellm-free-benchmark-private":
        raise HTTPException(409, "Expected the private benchmark repository")
    if git(repo, "branch", "--show-current", error="Cannot read Git branch") != "main":
        raise HTTPException(409, "Private benchmark checkout must be on main")
    git(repo, "fetch", "--quiet", "origin", "main", error="Cannot refresh the private benchmark checkout")
    if git(repo, "rev-list", "FETCH_HEAD..HEAD", error="Could not compare private Git history"):
        raise HTTPException(409, "Private checkout has unpublished commits. Review them before starting a loop.")
    git(repo, "merge", "--ff-only", "FETCH_HEAD", error="Private checkout could not fast-forward")
    return repo


def snapshot(workspace, before, repo, project, candidate, run_id, metadata, progress=None):
    after = inventory(workspace)
    changed = sorted(path for path, version in after.items() if before.get(path) != version)
    target = repo / "projects" / project / "candidates" / candidate / "runs" / run_id
    if target.resolve() != target or not target.is_relative_to(repo):
        raise HTTPException(409, "Invalid run output directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        if progress:
            progress(0, len(changed))
        for number, path in enumerate(changed, 1):
            src = workspace / path
            if src.resolve() != src or not src.is_file():
                raise HTTPException(409, "Workspace output changed during collection")
            dest = stage / "files" / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest, follow_symlinks=False)
            info = src.lstat()
            if not stat.S_ISREG(info.st_mode) or (info.st_size, info.st_mtime_ns) != after[path]:
                raise HTTPException(409, "Workspace output changed during collection")
            if progress:
                progress(number, len(changed))
        (stage / "run.json").write_text(json.dumps({**metadata, "files": [p.as_posix() for p in changed]},
                                                   indent=2) + "\n")
        stage.rename(target)
    return target.relative_to(repo), len(changed)


def publish_snapshot(repo, directory):
    path = str(directory)
    git(repo, "add", "--", path, error="Could not stage the run directory")
    # Keep unrelated staged files out of the run commit.
    if git(repo, "diff", "--cached", "--name-only", "--", path, error="Could not check staged output"):
        git(repo, "-c", "user.name=Benchmark Runner", "-c", "user.email=benchmark@localhost",
            "commit", "--only", "-m", f"Record benchmark run {directory.name}", "--", path,
            error="Could not commit the run directory")
    sha = git(repo, "log", "-1", "--format=%H", "--", path, error="Cannot read the run commit")
    if not sha:
        raise HTTPException(502, "Run commit is missing")
    git(repo, "push", "origin", "HEAD:refs/heads/main",
        error="Git push failed. The run output is saved in the private checkout.")
    return sha

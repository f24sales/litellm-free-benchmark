"""Collect new and changed workspace files in one private Git directory per run."""
import json
import os
import re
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


def remote_main(repo):
    git(repo, "fetch", "--quiet", "origin", "refs/heads/main", error="Cannot fetch private main")
    return git(repo, "rev-parse", "FETCH_HEAD", error="Cannot identify private main")


def publish_run_commits(repo, tip, remote):
    """Push by immutable SHA; merge remote advances without touching the operator's index."""
    for _ in range(4):
        outgoing = git(repo, "rev-list", f"{remote}..{tip}", error="Cannot compare private commits").splitlines()
        if not outgoing:
            return remote
        for commit in outgoing:
            header = git(repo, "show", "-s", "--format=%P%n%ae%n%s", commit, error="Cannot inspect pending commit")
            parent, email, subject = header.split("\n", 2)
            match = re.fullmatch(r"Record benchmark run ([0-9a-f]{32}-[0-9]{3,})", subject)
            changes = git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "-z", commit,
                          error="Cannot inspect pending run files").rstrip("\0").split("\0")
            paths = [Path(path) for path in changes[1::2]]
            folders = {path.parts[:6] for path in paths}
            if (not match or email != "benchmark@localhost" or len(parent.split()) != 1
                    or set(changes[::2]) != {"A"} or len(folders) != 1):
                raise HTTPException(409, "Private main contains an unrelated local commit. The run output is saved locally.")
            folder = next(iter(folders))
            if (len(folder) != 6 or folder[::2] != ("projects", "candidates", "runs")
                    or folder[-1] != match[1] or Path(*folder, "run.json") not in paths):
                raise HTTPException(409, "Pending commit is outside its run directory")
            if git(repo, "ls-tree", remote, "--", str(Path(*folder)), error="Cannot check remote run directory"):
                raise HTTPException(409, "Run directory already exists in a different commit on GitHub")
        ahead = git(repo, "rev-list", "-1", f"{tip}..{remote}", error="Cannot compare private histories")
        target = tip
        if ahead:
            tree = git(repo, "merge-tree", "--write-tree", remote, tip,
                       error="Private main conflicts with the saved benchmark output")
            target = git(repo, "-c", "user.name=Benchmark Runner", "-c", "user.email=benchmark@localhost",
                         "commit-tree", tree, "-p", remote, "-p", tip, "-m", "Merge benchmark results into private main",
                         error="Cannot prepare benchmark publication")
        try:
            git(repo, "push", "origin", target + ":refs/heads/main",
                error="GitHub rejected the push. The run commit is saved locally.")
            return target
        except HTTPException:
            latest = remote_main(repo)
            if latest == remote:
                raise
            remote = latest
    raise HTTPException(409, "Private main kept advancing. The run commit is saved locally for retry.")


def adopt_matching_project(repo, tip, latest, name):
    """Advance a single already-applied project change without writing the working tree."""
    if not name or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        return False
    path = f"projects/{name}/project.json"
    target = repo / path
    if not target.is_file() or target.resolve() != target:
        return False
    def read(*args):
        return git(repo, *args, error="Cannot compare private project settings")

    # Never disturb staged work, unrelated changes from upstream or a divergent branch.
    if (read("diff", "--cached", "--name-only") or read("merge-base", tip, latest) != tip
            or read("diff", "--name-status", tip, latest) != f"M\t{path}"):
        return False
    try:
        old, new = (json.loads(read("show", f"{ref}:{path}")) for ref in (tip, latest))
        live = json.loads(target.read_bytes())
    except (OSError, ValueError):
        return False
    if not all(isinstance(item, dict) for item in (old, new, live)):
        return False
    # Compare complete changed sections. Never infer a partial match inside a candidate list.
    for key in old.keys() | new.keys():
        if old.get(key) == new.get(key) and (key in old) == (key in new):
            continue
        if key not in new or key not in live or json.dumps(live[key], sort_keys=True) != json.dumps(new[key], sort_keys=True):
            return False
    read("update-ref", "refs/heads/main", latest, tip)
    read("restore", "--staged", "--source=" + latest, "--", path)
    return True


def private_repo(project, *, sync=True):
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
    if not sync:
        return repo
    tip = git(repo, "rev-parse", "HEAD", error="Cannot identify local private main")
    latest = publish_run_commits(repo, tip, remote_main(repo))
    try:
        git(repo, "merge", "--ff-only", latest, error="Cannot update private checkout without changing local edits")
    except HTTPException:
        if not adopt_matching_project(repo, tip, latest, project.get("name")):
            raise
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
    publish_run_commits(repo, sha, remote_main(repo))
    return sha

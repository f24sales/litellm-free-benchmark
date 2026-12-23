"""Append verified publication IDs and more specific diagnoses to closed audits."""

import argparse
from pathlib import Path
import re
import subprocess

from . import audit
from .audit_index import diagnostic


def publications(repo):
    """Match the exact manifest path at its addition to the remote branch."""
    lines = subprocess.check_output(
        [
            "git",
            "-C",
            str(repo),
            "log",
            "origin/main",
            "--format=COMMIT %H %cI",
            "--name-only",
            "--diff-filter=A",
            "--",
            "projects/*/candidates/*/runs/*/run.json",
        ],
        text=True,
    )
    commits = {}
    current = None
    for line in lines.splitlines():
        if line.startswith("COMMIT "):
            _, sha, at = line.split()
            current = (sha, at) if re.fullmatch(r"[a-f0-9]{40,64}", sha) else None
        elif current and line.endswith("/run.json"):
            folder = line.removesuffix("/run.json")
            # A removed and re-added run is ambiguous.
            commits[folder] = None if folder in commits else current
    return commits


def reconcile(run_id, logs, commits):
    summary = audit.page(run_id, limit=1)["summary"]
    if not summary.get("finished"):
        return 0
    count = 0
    publication = commits.get(summary.get("output"))
    if publication and not summary.get("commit"):
        sha, at = publication
        audit.append(
            run_id,
            "publication",
            "Private Git commit " + sha[:12],
            "published",
            at=at,
            commit=sha,
            time_source="git",
        )
        count += 1
    raw = logs / (run_id + ".log")
    if summary.get("exit_code") != 1 or raw.is_symlink() or not raw.is_file():
        return count
    with raw.open("rb") as stream:
        stream.seek(max(0, raw.stat().st_size - 8192))
        tail = stream.read(8192).decode(errors="replace")
    previous = summary.get("last_error")
    for line in reversed(tail.splitlines()):
        entry = diagnostic(line)
        if not entry or entry[0] not in ("http", "error"):
            continue
        kind, reason, status, fields = entry
        if kind == "http" and not summary.get("last_http_code"):
            audit.append(
                run_id,
                kind,
                reason,
                status,
                at=summary["finished"],
                time_source="exit",
                **fields,
            )
            count += 1
        if (
            kind == "error"
            and previous in ("AttributeError", "OSError", "FileExistsError")
            and reason != previous
        ):
            phase = {}
            if (
                reason.startswith("Blender has no active object")
                and tail.startswith("Preparing ")
                and " review from " in tail
                and "review images ready" not in tail
            ):
                phase["failed_phase"] = "Preview"
            audit.append(
                run_id,
                "outcome",
                reason,
                "failed",
                last_error=reason,
                at=summary["finished"],
                time_source="exit",
                **phase,
            )
            count += 1
        break
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--logs", type=Path, default=Path("data/logs"))
    args = parser.parse_args()
    commits = publications(args.repo)
    changes = 0
    for path in audit.ROOT.glob("*/*.jsonl"):
        run_id = path.parent.name + "-" + path.stem
        if audit.RUN.fullmatch(run_id) and not path.is_symlink() and not path.parent.is_symlink():
            changes += reconcile(run_id, args.logs, commits)
    print(f"Appended {changes} audit events.")

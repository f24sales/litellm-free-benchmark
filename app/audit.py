"""One private append-only JSONL timeline per candidate launch."""

from collections import deque
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import time

ROOT = Path(os.environ.get("BENCHMARK_AUDIT_DIR", Path.home() / "data/benchmark-audits"))
RUN = re.compile(r"([a-zA-Z0-9_-]{1,160})-([0-9]{8}T[0-9]{6}Z)")
RETENTION = 30 * 86400
SENSITIVE = re.compile(r"auth|secret|token|key|password|credential|\.env|bearer", re.I)


def now():
    return datetime.now(timezone.utc).isoformat()


def location(run_id):
    match = RUN.fullmatch(run_id)
    if not match:
        raise ValueError("Invalid run ID")
    candidate, stamp = match.groups()
    path = ROOT / candidate / (stamp + ".jsonl")
    if ROOT.is_symlink() or path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Invalid audit location")
    return path


def from_log(log):
    return Path(log).stem


def append(run_id, kind, action, status, *, at=None, **fields):
    """Only accept structured events from trusted collectors, never raw stdout."""
    if not run_id:
        return
    path = location(run_id)
    event = dict(at=at or now(), kind=kind, action=action, status=status, **fields)
    data = (json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n").encode()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+b", buffering=0) as stream:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.fstat(fd).st_mode & 0o777 != 0o600:
            os.fchmod(fd, 0o600)
        if stream.seek(0, 2):
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        if stream.write(data) != len(data):
            raise OSError("Short audit write")


def record(*args, **kwargs):
    """Observability failures must not kill a running job or skip cleanup."""
    try:
        append(*args, **kwargs)
    except (OSError, ValueError, TypeError):
        logging.exception("Could not append benchmark audit event")


def events(path):
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            try:
                event = json.loads(line)
                if isinstance(event, dict) and all(
                    isinstance(event.get(k), str) for k in ("at", "kind", "action", "status")
                ):
                    yield event
            except ValueError:
                continue


def page(run_id, offset=None, limit=100):
    if not 1 <= limit <= 200 or (offset is not None and offset < 0):
        raise ValueError("Invalid audit page")
    path = location(run_id)
    if not path.is_file():
        raise FileNotFoundError
    items = deque(maxlen=limit)
    total = 0
    summary = {}
    worker_failure = None
    for entry in events(path):
        kind = entry["kind"]
        if kind in ("checker", "start", "settings", "prompt", "exit", "publication", "outcome", "capture", "artifacts"):
            summary.update({k: v for k, v in entry.items() if k not in ("at", "action", "status", "kind")})
        if kind == "tool" and entry["status"] == "requested":
            summary["tool_calls"] = summary.get("tool_calls", 0) + 1
        if kind == "retry":
            summary["retries"] = summary.get("retries", 0) + 1
        if kind == "http":
            summary["last_http_code"] = entry.get("http_code")
        if kind == "error":
            summary["last_error"] = entry["action"]
        if kind in ("phase", "exit", "publication", "outcome"):
            summary.pop("render_view", None)
            summary["active_phase"] = entry["action"] if kind == "phase" and entry["status"] == "started" else None
        if kind == "render" and summary.get("active_phase") in ("Preview", "Render export"):
            summary["render_view"] = entry.get("view")
        if kind == "phase" and entry["status"] == "failed" and not worker_failure:
            worker_failure = entry["action"]
        if offset is None or offset <= total < offset + limit:
            items.append(entry)
        total += 1
    # Older loops labeled the entire worker as "Running Pi" or "Running Vibe".
    # The worker knows whether it failed in preview, inference, or final rendering.
    if worker_failure:
        summary["failed_phase"] = worker_failure
    if offset is None:
        offset = total - len(items)
    end = offset + len(items)
    return dict(
        run_id=run_id,
        summary=summary,
        events=list(items),
        total=total,
        offset=offset,
        next_offset=end if end < total else None,
        previous_offset=max(0, offset - limit) if offset else None,
    )


def describe(event):
    return " · ".join([event["at"], event["action"], event["status"]])


def expire(active, clock=None):
    """Expire closed timelines only. Never remove raw logs, workspaces or active runs."""
    cutoff = (time.time() if clock is None else clock) - RETENTION
    for path in ROOT.glob("*/*.jsonl"):
        run_id = path.parent.name + "-" + path.stem
        if not RUN.fullmatch(run_id) or run_id in active or path.is_symlink() or path.parent.is_symlink():
            continue
        for entry in events(path):
            if entry["kind"] == "exit":
                if datetime.fromisoformat(entry["finished"]).timestamp() < cutoff:
                    path.unlink(missing_ok=True)
                break

"""Publish an index of sanitized per-launch events for the isolated web process."""
from datetime import datetime
import json
from pathlib import Path
import re
import time
import logging

from . import audit
from .audit_index import AuditIndex

EVENT = re.compile(r"([a-zA-Z0-9_-]+)-(\d{8}T\d{6}Z)\.event")
START = re.compile(r"(\S+) started (stage\d+\.txt)")
END = re.compile(r"(\S+) finished \(exit (-?\d+)\)")
VIEW = re.compile(r"^Rendering [a-zA-Z0-9_-]+ / ([a-zA-Z0-9_-]{1,48})$", re.M)


def render_step(path):
    """Only expose the view ID from the trusted renderer's progress line."""
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 4096))
        tail = stream.read(4096).decode(errors="replace")
    # The pre-run review and final render share one log.
    current = tail.rsplit("Blender quit", 1)[-1]
    matches = VIEW.findall(current)
    if matches and ("/workspace/" in current or "/instructions/previous.blend" in current):
        return matches[-1]
    return None


def manifests(data):
    index = {}
    for path in (data / "projects").glob("*/candidates/*/runs/*/run.json"):
        try:
            if path.is_symlink():
                continue
            item = json.loads(path.read_bytes())
            key = (item["candidate"], int(datetime.fromisoformat(item["started"]).timestamp()))
            index[key] = dict(project=item["project"], model=item["model"], round=item["round"],
                              files=len(item.get("files", [])), artifacts=item.get("files", []), output=path.parent.relative_to(data).as_posix())
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return index


def read_event(path, metadata):
    match = EVENT.fullmatch(path.name)
    if not match or path.is_symlink() or not path.is_file():
        return None
    text = path.read_text()
    start = START.match(text)
    if not start:
        return None
    candidate = match[1]
    row = dict(candidate=candidate, started=start[1], stage=start[2],
               log_url="/api/logs/" + path.with_suffix(".log").name)
    end = END.search(text)
    if end:
        row.update(finished=end[1], exit_code=int(end[2]), status="failed" if int(end[2]) else "finished")
        key = (candidate, int(datetime.fromisoformat(start[1]).timestamp()))
        if key in metadata:
            row.update(metadata[key])
    else:
        row["status"] = "incomplete"
    return row


class RunHistory:
    def __init__(self, data: Path, destination: Path, *, collect=False):
        self.collector = AuditIndex(data) if collect else None
        self.data = data
        self.destination = destination
        self.signature = None
        self.rows = []

    def publish(self, state):
        active = {j.get("log_url"): j for j in state.get("active_runs", [])}
        paths = sorted((self.data / "logs").glob("*.event"))
        signature = ([(p.name, p.stat().st_mtime_ns) for p in paths], state.get("status"),
                     list(active), state.get("completed"))
        if self.signature != signature:
            metadata = manifests(self.data)
            rows = []
            for path in paths:
                try:
                    row = read_event(path, metadata)
                except (ValueError, OSError):
                    continue
                if row:
                    rows.append(row)
            self.rows = sorted(rows, key=lambda row: row["started"], reverse=True)
            self.signature = signature
        failed = {j.get("log_url"): j for j in state.get("failed_runs", [])}
        index = []
        for record in self.rows:
            row = record.copy()
            url = row["log_url"]
            job = active.get(url) or failed.get(url)
            if job:
                row.update({key: job[key] for key in ("project", "model", "platform", "round") if key in job})
            if url in active:
                row["status"] = "running"
                view = render_step(self.data / "logs" / Path(url).name)
                if view:
                    row["render_view"] = view
            elif url in failed:
                row["status"] = "failed"
            artifacts = row.pop("artifacts", [])
            if self.collector:
                try:
                    self.collector.sync(row, job, state, artifacts)
                except (ValueError, OSError, TypeError):
                    logging.exception("Could not reconcile a run audit")
            index.append(row)
        if self.collector:
            known = {audit.from_log(row["log_url"]) for row in index}
            index.extend(self.collector.archived(known))
            index.sort(key=lambda r:r["started"], reverse=True)
        if self.collector and time.monotonic() >= self.collector.sweep:
            self.collector.sweep = time.monotonic() + 3600
            audit.expire({audit.from_log(url) for url in active if url})
            self.collector.cache = {r["run_id"]:self.collector.cache[r["run_id"]] for r in index
                                    if r.get("run_id") in self.collector.cache}
        content = json.dumps(index)
        if getattr(self, "published", None) != content:
            temp = self.destination.with_suffix(".tmp")
            temp.write_text(content)
            temp.replace(self.destination)
            self.published = content

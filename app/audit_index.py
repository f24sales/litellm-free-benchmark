"""Project archived launch metadata and safe process diagnostics into the audit."""

from datetime import datetime
import re
import time

from . import audit

# Pi prints the status and the sanitized Citadel error as a quoted string.
# Match complete messages only. Raw logs can contain credentials.
HTTP_REASONS = (
    "Upstream rejected request", "Insufficient funds", "Free tier limit reached",
    "Rate limit reached", "Context length exceeded", "Invalid image format",
    "Missing upstream stream", "No healthy deployments",
)
HTTP = re.compile(r'([45]\d{2}) "(' + "|".join(map(re.escape, HTTP_REASONS)) + ')"')
VIEW = re.compile(r"Rendering [\w-]+ / ([a-zA-Z0-9_-]{1,48})")
SAFE_ID = re.compile(r"[a-zA-Z0-9_.:/@+~-]{1,180}")
ERRORS = {
    "AttributeError: 'Context' object has no attribute 'object'": "Blender has no active object after loading the scene",
    "OSError: [Errno 5]": "File system input/output error",
    "FileExistsError: [Errno 17]": "Output already exists",
    "Building exceeds the safe frame": "Building exceeds the safe camera frame",
    "Incomplete render set": "Blender produced an incomplete render set",
    "This model is not available in your subscription tier": "Model unavailable on this subscription tier",
    "invalid_image_format": "Invalid image format",
    "No space left on device": "No space left on device",
    "Too many requests": "Rate limit reached",
    "No healthy deployments": "No healthy deployments",
    "Connection refused": "Connection refused",
    "Permission denied": "Permission denied",
    "No such file or directory": "File not found",
    "The build produced no new or changed Blender snapshot": "No new or changed Blender snapshot",
    "Traceback (most recent call last)": "Python exception",
    "context_length_exceeded": "Context length exceeded",
}


def diagnostic(line):
    if match := HTTP.fullmatch(line.strip()) or re.match(
        r"^Error: API error occurred: Status ([45]\d\d)\b", line
    ):
        code = int(match[1])
        reason = match[2] if match.re is HTTP else "Upstream rejected request"
        if reason == "Upstream rejected request" and code == 429:
            reason = "Rate limit reached"
        return (
            "http",
            f"HTTP {code} · {reason}",
            "failed",
            {"http_code": code},
        )
    if match := VIEW.fullmatch(line.strip()):
        return ("render", "Rendering " + match[1], "started", {"view": match[1]})
    for pattern, reason in ERRORS.items():
        if pattern.lower() in line.lower():
            return ("error", reason, "failed", {})
    if match := re.match(
        r"^(AttributeError|OSError|FileExistsError|RuntimeError|ValueError|TypeError|KeyError|FileNotFoundError):",
        line,
    ):
        return ("error", match[1], "failed", {})
    if re.match(r"^(?:auto[- ]?)?retry(?:ing)?\b", line.strip(), re.I):
        return ("retry", "Retry reported by agent", "observed", {})


def settings(row):
    values = {}
    for key in (
        "project",
        "model",
        "platform",
        "access",
        "thinking",
        "stage",
        "candidate",
    ):
        value = row.get(key)
        if isinstance(value, str) and SAFE_ID.fullmatch(value):
            values[key] = value
    if row.get("blender_mcp"):
        values["blender_mcp"] = True
    if isinstance(row.get("round"), int):
        values["round"] = row["round"]
    return values


def output_file(name):
    if (
        not isinstance(name, str)
        or len(name) > 250
        or audit.SENSITIVE.search(name)
        or not re.fullmatch(r"[a-zA-Z0-9_ ./()-]+", name)
        or any(part.startswith(".") for part in name.split("/"))
        or name.startswith("/")
    ):
        return "[redacted file]"
    return name


class AuditIndex:
    """Import old milestones once and reconcile runner events after restarts."""

    def __init__(self, data):
        self.data = data
        self.cache = {}
        self.sweep = 0
        self.summaries = {}

    def sync(self, row, job, state, files):
        run_id = audit.from_log(row["log_url"])
        path = audit.location(run_id)
        started = datetime.fromisoformat(row["started"])
        finished = datetime.fromisoformat(row["finished"]) if row.get("finished") else None
        if finished and finished.timestamp() < time.time() - audit.RETENTION and row["status"] != "running":
            return
        raw = self.data / "logs" / (run_id + ".log")
        stamp = raw.stat().st_size if raw.is_file() and not raw.is_symlink() else 0
        recent = next(
            (r for r in state.get("recent", []) if row.get("output") and r.get("path") == row["output"]),
            {},
        )
        config = settings({**row, **(job or {})})
        sig = (
            stamp,
            row.get("exit_code"),
            row["status"],
            config,
            row.get("output"),
            recent.get("commit"),
        )
        previous = self.cache.get(run_id)
        if not previous or previous[0] != sig or not path.exists():
            existing = list(audit.events(path)) if path.exists() else []
            kinds = {e["kind"] for e in existing}
            if "start" not in kinds:
                audit.append(
                    run_id,
                    "start",
                    "Run started",
                    "started",
                    at=row["started"],
                    started=row["started"],
                    partial=True,
                    **config,
                )
            known = {
                k: v for e in existing if e["kind"] in ("start", "settings", "prompt") for k, v in e.items()
            }
            if "start" in kinds and any(known.get(k) != v for k, v in config.items()):
                audit.append(run_id, "settings", "Run settings", "recorded", **config)
            if stamp:
                offsets = {e.get("source_byte") for e in existing}
                with raw.open("rb") as stream:
                    if previous and previous[0][0] <= stamp:
                        stream.seek(previous[1])
                    position = stream.tell()
                    for line in stream:
                        if not finished and not line.endswith(b"\n"):
                            break
                        pos, position = position, stream.tell()
                        if pos in offsets or len(line) > 8192:
                            continue
                        entry = diagnostic(line.decode(errors="replace"))
                        if entry:
                            kind, action, status, fields = entry
                            audit.append(
                                run_id,
                                kind,
                                action,
                                status,
                                source_byte=pos,
                                at=row.get("finished"),
                                time_source="exit" if finished else "observed",
                                **fields,
                            )
            else:
                position = 0
            if finished and "exit" not in kinds:
                code = row["exit_code"]
                audit.append(
                    run_id,
                    "exit",
                    f"Process exited with code {code}",
                    "failed" if code else "completed",
                    at=row["finished"],
                    finished=row["finished"],
                    exit_code=code,
                    duration_s=round((finished - started).total_seconds(), 3),
                )
            if row.get("output") and "artifacts" not in kinds:
                safe = [output_file(f) for f in files]
                # Even a 200-event page of maximum-length paths must fit in the 1 MiB broker reply.
                for n in range(0, len(safe), 16):
                    audit.append(run_id, "files", "Output files", "saved", files=safe[n : n + 16])
                audit.append(
                    run_id,
                    "artifacts",
                    f"{len(safe)} output files",
                    "saved",
                    file_count=len(safe),
                    output=row["output"],
                )
            sha = recent.get("commit")
            if "publication" not in kinds and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40,64}", sha):
                audit.append(
                    run_id,
                    "publication",
                    "Private Git commit " + sha[:12],
                    "published",
                    commit=sha,
                )
            if finished and row["status"] == "failed" and row["exit_code"] == 0 and "outcome" not in kinds:
                phase = (job or {}).get("phase")
                label = phase if phase in ("Collecting output", "Publishing to GitHub") else "Post-processing"
                audit.append(run_id, "outcome", label, "failed", failed_phase=label)
            self.cache[run_id] = (sig, position)
        row.update(run_id=run_id, audit_url=f"/api/runs/{run_id}/audit")
        self.project(row)

    def project(self, row):
        run_id = row["run_id"]
        stamp = audit.location(run_id).stat().st_mtime_ns
        if self.summaries.get(run_id, (None,))[0] != stamp:
            self.summaries[run_id] = (stamp, audit.page(run_id, limit=1)["summary"])
        summary = self.summaries[run_id][1]
        if "active_phase" in summary:
            row.pop("render_view", None)
            if summary.get("render_view") and row.get("status") == "running":
                row["render_view"] = summary["render_view"]
        for key in (
            "candidate",
            "project",
            "stage",
            "model",
            "platform",
            "blender_mcp",
            "access",
            "thinking",
            "round",
            "commit",
            "partial",
            "started",
            "finished",
            "exit_code",
            "duration_s",
            "output",
            "direct",
            "failed_phase",
            "last_error",
            "last_http_code",
        ):
            if key in summary:
                row[key] = summary[key]
        if "file_count" in summary:
            row["files"] = summary["file_count"]
        if row.get("status") != "running" and "exit_code" in summary:
            row["status"] = "failed" if summary["exit_code"] or summary.get("failed_phase") else "finished"

    def archived(self, indexed):
        """Keep audits discoverable even if a process log was rotated away."""
        for path in audit.ROOT.glob("*/*.jsonl"):
            run_id = path.parent.name + "-" + path.stem
            if (
                run_id in indexed
                or not audit.RUN.fullmatch(run_id)
                or path.parent.is_symlink()
                or path.is_symlink()
            ):
                continue
            row = dict(
                run_id=run_id,
                status="incomplete",
                log_url=f"/api/logs/{run_id}.log",
                audit_url=f"/api/runs/{run_id}/audit",
            )
            self.project(row)
            if all(key in row for key in ("started", "stage", "candidate")):
                yield row

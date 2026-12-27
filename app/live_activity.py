"""Publish a rolling, sanitized view of tool activity for the current benchmark run."""
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import NAMESPACE_URL, UUID, uuid5

from . import audit
from .run_history import RunHistory, render_step
from .rpc import exchange
from .run_map import direct_jobs, recover_settings

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data/last-loop.json"
SNAPSHOT = Path("/run/benchmark-live/activity.json")
PROGRAMS = {"bash", "blender", "cat", "cd", "cp", "find", "git", "grep", "head", "ls", "mkdir",
            "mv", "pwd", "python", "python3", "rg", "sed", "tail", "wc"}
FLAGS = {"--version", "--background", "--python", "-b", "-P", "-l", "-la", "-al", "-lh",
         "-lah", "-n", "-c", "-i", "-r", "-f"}
FILE = re.compile(r"(?:[\w.-]+/)*[\w.-]{1,80}\.(?:py|blend|txt|md|json|html|png|csv|svg)")
SENSITIVE = re.compile(r"(?:auth|secret|token|key|password|credential|\.env)", re.I)


def public_path(value):
    if not isinstance(value, str) or len(value) > 160 or SENSITIVE.search(value):
        return None
    if value in (".", "/workspace", "/workspace/"):
        return value
    relative = value.removeprefix("/workspace/").removeprefix("./")
    if FILE.fullmatch(relative) and all(not p.startswith(".") for p in relative.split("/")):
        return value
    return None


def command_label(command):
    """Show recognized invocations and safe arguments only. Never echo arbitrary literals."""
    if not isinstance(command, str) or not command.strip():
        return "Shell command"
    stages = []
    for part in re.split(r"\s*\|\s*", command.strip().splitlines()[0])[:4]:
        words = part.split()
        if not words or words[0] not in PROGRAMS:
            stages.append("…")
            break
        public = [words[0]]
        for word in words[1:12]:
            if word in FLAGS or re.fullmatch(r"-?\d{1,4}", word) or public_path(word):
                public.append(word)
            else:
                public.append("…")
                break
        stages.append(" ".join(public))
    label = " | ".join(stages)
    return label if label != "…" else "Shell command"


def tool_label(call):
    name = call.get("name")
    args = call.get("arguments") or {}
    if not isinstance(args, dict):
        return "Tool call"
    if name in ("blender_look", "blender_get_addon_status", "blender_get_scene_info", "blender_get_object_info", "blender_execute_blender_code",
                "blender_get_viewport_screenshot"):
        return "Blender · " + name.removeprefix("blender_")
    if name == "bash":
        return command_label(args.get("command"))
    if name in ("write", "edit", "read", "find", "grep", "ls"):
        path = public_path(args.get("path"))
        return f"{name} {path}" if path else name
    return "Tool call"


class Activity:
    def __init__(self, run_id=None):
        self.run_id = run_id
        self.recorded = None
        self.events = deque(maxlen=12)
        self.pending = {}
        self.offset = 0

    def emit(self, event, call_id=None, tool=None):
        self.events.append(event)
        if self.run_id:
            fields = {}
            if call_id:
                fields["call_id"] = hashlib.sha256(str(call_id).encode()).hexdigest()[:16]
            if isinstance(tool, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", tool) and not SENSITIVE.search(tool):
                fields["tool"] = tool
            if self.recorded is None:
                path = audit.location(self.run_id)
                self.recorded = {(e.get("call_id"), e["at"], e["status"]) for e in audit.events(path)
                                 if e["kind"] == "tool"} if path.exists() else set()
            key = (fields.get("call_id"), event["at"], event["status"])
            if key[0] and key in self.recorded:
                return
            if key[0]:
                self.recorded.add(key)
            audit.record(self.run_id, "tool", **event, **fields)

    def consume(self, entry):
        message = entry.get("message") or {}
        stamp = entry.get("timestamp")
        if not isinstance(stamp, str):
            return
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if when.tzinfo is None:
                return
        except ValueError:
            return
        if entry.get("type") == "model_change":
            model = entry.get("modelId")
            if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9_./:+~-]{1,140}", model) and not SENSITIVE.search(model):
                audit.record(self.run_id, "model", "Agent selected " + model, "observed", at=when.isoformat(), model_id=model)
        if entry.get("type") == "model_error":
            code = entry.get("http_code")
            if type(code) is int and 400 <= code <= 599:
                audit.record(self.run_id, "http", f"HTTP {code}", "failed", at=when.isoformat(), http_code=code)
            else:
                audit.record(self.run_id, "error", "Agent reported a model error", "failed", at=when.isoformat())
        role = message.get("role")
        if role == "assistant":
            for call in message.get("content", []):
                if not isinstance(call, dict) or call.get("type") != "toolCall":
                    continue
                label = tool_label(call)
                self.pending[call.get("id")] = (label, when)
                self.emit(dict(at=when.isoformat(), action=label, status="requested"), call.get("id"), call.get("name"))
        elif role == "toolResult":
            label, begin = self.pending.pop(message.get("toolCallId"), ("Tool call", None))
            elapsed = {"duration_ms": round((when-begin).total_seconds()*1000)} if begin and when >= begin else {}
            self.emit(dict(at=when.isoformat(), action=label, **elapsed,
                           status="failed" if message.get("isError") else "completed"), message.get("toolCallId"))

    def read_new(self, session):
        with session.open("rb") as stream:
            stream.seek(self.offset)
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                self.offset = stream.tell()
                if len(raw) > 8_000_000:
                    continue
                try:
                    self.consume(json.loads(raw))
                except (TypeError, ValueError, AttributeError):
                    continue


def live_feed(state, started):
    """Read only the transient job's sanitized tool list, never an old session."""
    project, candidate = state["project"], state["candidate"]
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", value) for value in (project, candidate)):
        return None
    profiles = ROOT / "custom" / project / "podman.json"
    if not profiles.is_file():
        return None
    name = json.loads(profiles.read_bytes())[candidate]["name"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
        return None
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    feed = runtime / ("benchmark-pi-" + name) / "activity.json"
    if feed.is_file() and not feed.is_symlink() and feed.stat().st_mtime >= started.timestamp():
        return json.loads(feed.read_bytes())
    return None


def session_for(state, started, activity):
    project, candidate, stage = (state[k] for k in ("project", "candidate", "stage"))
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", s) for s in (project, candidate)) or not re.fullmatch(r"stage\d+\.txt", stage):
        return None
    profiles = ROOT / "custom" / project / "podman.json"
    profile = json.loads(profiles.read_bytes()).get(candidate, {}) if profiles.is_file() else {}
    sessions = ROOT / "data/pi-sessions" / f"{project}_{candidate}" / "sessions"
    if sessions.is_dir():
        for path in sessions.glob("*.jsonl"):
            # Filesystem timestamps can be rounded below the first event time.
            if path.is_symlink() or path.stat().st_mtime < started.timestamp() - 1:
                continue
            with path.open("rb") as stream:
                for raw in stream:
                    if not raw.endswith(b"\n"):
                        break
                    entry = json.loads(raw)
                    if (entry.get("message", {}).get("role") == "user"
                            and datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")) >= started):
                        activity.offset = stream.tell()
                        return path
        return None
    mount = next((v.split(":")[0] for v in profile.get("options", [])
                  if isinstance(v, str) and v.split(":")[1:2] == ["/home/builder/.pi/agent"]), None)
    if not mount or not Path(mount).is_absolute():
        return None
    workspace = Path(profile["workspace"]).resolve()
    source = workspace / stage
    if not source.is_file():
        # Legacy passfiles live beside the prompt in the candidate's plot.
        matches = [p for p in workspace.rglob(stage) if p.parent.name == candidate
                   and (p.parent / "passfile.json").is_file()]
        if len(matches) != 1:
            return None
        source = matches[0]
    if source.is_symlink() or not source.resolve().is_relative_to(workspace):
        return None
    prompt = source.read_text().strip()
    folder = Path(mount) / "sessions/--workspace--"
    for path in sorted(folder.glob("*.jsonl"), reverse=True):
        if path.is_symlink() or path.stat().st_mtime < started.timestamp():
            continue
        with path.open("rb") as stream:
            header = json.loads(stream.readline(8192))
            if header.get("type") != "session" or header.get("cwd") != "/workspace":
                continue
            created = datetime.fromisoformat(header["timestamp"].replace("Z", "+00:00"))
            if not 0 <= (created - started).total_seconds() <= 300:
                continue
            for _ in range(24):
                line = stream.readline(512_000)
                if not line:
                    break
                msg = json.loads(line).get("message") or {}
                if msg.get("role") == "user":
                    body = msg.get("content", "")
                    text = body if isinstance(body, str) else "".join(x.get("text", "") for x in body if isinstance(x, dict))
                    if text.strip() == prompt:
                        return path
                    break
    return None


VIBE_SCHEMA = json.loads(Path(__file__).with_name("vibe_activity.json").read_bytes())


class VibeActivity(Activity):
    def __init__(self, started, run_id=None):
        super().__init__(run_id)
        self.started_ms = started.timestamp() * 1000
        self.segment = None
        self.seen = deque(maxlen=128)

    def consume(self, record):
        if record.get("type") != VIBE_SCHEMA["record_type"]:
            return
        for change in record["payload"]["delta"]:
            entry = change.get("entry") or {}
            detail = entry.get("detail") or {}
            if detail.get("kind") != VIBE_SCHEMA["entry_kind"]:
                continue
            stamp = entry.get("updatedAt")
            state = entry.get("state") or {}
            status = VIBE_SCHEMA["statuses"].get(state.get("status"))
            if state.get("status") == "completed" and (state.get("output") or {}).get("type") == "error":
                status = "failed"
            if not status or not isinstance(stamp, int) or not self.started_ms <= stamp <= 253402300799000:
                continue
            key = (entry.get("id"), status)
            if key in self.seen:
                continue
            self.seen.append(key)
            name = VIBE_SCHEMA["tools"].get(detail.get("toolName"))
            label = tool_label({"name": name, "arguments": detail.get("input")})
            if status == "requested":
                self.pending[entry.get("id")] = stamp
            begin = self.pending.pop(entry.get("id"), None) if status != "requested" else None
            elapsed = {"duration_ms":stamp-begin} if begin and stamp>=begin else {}
            self.emit(dict(at=datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat(),
                           action=label, status=status, **elapsed), entry.get("id"), detail.get("toolName"))

    def follow(self, journal):
        for segment in sorted(journal.glob("*.jsonl")):
            if (not segment.stem.isdigit() or segment.is_symlink()
                    or self.segment and segment.name < self.segment
                    or segment.stat().st_mtime * 1000 < self.started_ms):
                continue
            if self.segment != segment.name:
                self.segment, self.offset = segment.name, 0
            self.read_new(segment)


def vibe_journal(state, started):
    project, candidate = state["project"], state["candidate"]
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", value) for value in (project, candidate)):
        return None
    profiles = json.loads((ROOT / "custom" / project / "podman.json").read_bytes())
    profile = profiles[candidate]
    volume = f"{project}_{candidate}_vibe"
    session = str(UUID(profile["vibe_session"]) if profile.get("vibe_session") else uuid5(NAMESPACE_URL, volume))
    volumes = Path(os.environ.get("BENCHMARK_PODMAN_VOLUMES", Path.home() / ".local/share/containers/storage/volumes"))
    roots = []
    access = state.get("access")
    if access != "mistral_oauth":
        roots.append(volumes / volume / "_data/logs/session")
    oauth = profile.get("access", {}).get("mistral_oauth", {})
    if access in (None, "mistral_oauth") and oauth.get("sessions"):
        roots.append(Path(oauth["sessions"]))
    matches = []
    for root in roots:
        journal = root / "unified" / session / "journal"
        if root.is_absolute() and journal.resolve().is_relative_to(root.resolve()) and any(
                p.stat().st_mtime >= started.timestamp() for p in journal.glob("*.jsonl") if not p.is_symlink()):
            if not any(journal.samefile(existing) for existing in matches):
                matches.append(journal)
    return matches[0] if len(matches) == 1 else None


def observed_jobs(state, previous):
    active = state.get("active_runs", [state]) if state["status"] == "running" else []
    health = exchange("health", {}, 3).get("result")
    if health is None:
        raise OSError("Runner unavailable")
    running = {r["log_url"]:r for r in health["running"]}
    active = [{**running.get(j.get("log_url"), {}), **j} for j in active]
    direct = {}
    for job in direct_jobs(health, active, previous):
        url = job["log_url"]
        if not job.get("platform"):
            try:
                job.update(recover_settings(job, STATE.parent, exchange("projects", {}, 5)["result"]))
            except (OSError, ValueError, KeyError, TypeError):
                pass
            job["phase"] = {"pi": "Running Pi", "vibe": "Running Vibe", "hermes": "Running Hermes"}.get(job.get("platform"), "Running")
        direct[url] = job
    return active + list(direct.values()), direct


def main():
    archive = RunHistory(STATE.parent, SNAPSHOT.with_name("runs.json"), collect=True)
    readers = {}
    published = None
    history = {}
    loop_id = None
    direct = {}
    while True:
        try:
            journal = STATE.with_name("rollover-loop.json")
            source = journal if journal.exists() else STATE
            state = json.loads(source.read_bytes()) if source.exists() else {"status": "idle"}
            jobs, direct = observed_jobs(state, direct)
            try:
                archive.publish(dict(state, active_runs=jobs))
            except (OSError, ValueError):
                pass
            if state.get("id") != loop_id:
                loop_id = state.get("id")
                history.clear()
            waiting = {}
            outgoing = json.loads(STATE.read_bytes()) if journal.exists() else {}
            logs = {}
            current = {}
            views = {}
            for job in jobs:
                log = job.get("log_url")
                if job.get("phase") not in ("Running Pi", "Running Vibe", "Running Hermes", "Collecting output", "Publishing to GitHub") or not log:
                    continue
                if (job["phase"] == "Collecting output" and outgoing.get("id") == state["id"]
                        and outgoing.get("status") == "running" and job.get("slot", 1) != 1):
                    waiting[log] = outgoing["candidate"]
                key = log
                run_id = audit.from_log(log)
                stamp = log.rsplit("-", 1)[-1]
                started = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ.log").replace(tzinfo=timezone.utc)
                if key in readers:
                    activity, session = readers[key]
                else:
                    activity = VibeActivity(started) if job.get("platform") == "vibe" or job["phase"] == "Running Vibe" else Activity()
                    session = None
                try:
                    feed = live_feed(job, started)
                    if feed is not None:
                        # New disposable jobs write their own audit before teardown.
                        # Older jobs only have the rolling feed.
                        if isinstance(feed, list):
                            existing = list(activity.events)
                            for event in feed:
                                if event not in existing:
                                    audit.record(run_id, "tool", **event)
                            activity.events.clear()
                            activity.events.extend(feed)
                    elif session is None and job.get("platform") != "hermes":
                        session = (vibe_journal(job, started) if isinstance(activity, VibeActivity)
                                   else session_for(job, started, activity))
                    if feed is None and session:
                        activity.run_id = run_id
                        if isinstance(activity, VibeActivity):
                            activity.follow(session)
                        else:
                            activity.read_new(session)
                except (OSError, ValueError, KeyError, TypeError):
                    session = None
                current[key] = (activity, session)
                try:
                    page = audit.page(run_id, limit=12)
                    logs[log] = page["events"]
                    summary = page["summary"]
                    view = summary.get("render_view")
                    if "active_phase" not in summary:
                        view = render_step(STATE.parent / "logs" / Path(log).name)
                    if view:
                        views[log] = view
                except (ValueError, OSError):
                    logs[log] = []
                if logs[log] and job.get("round") and job.get("project"):
                    result_key = f"{job['project']}/{job['candidate']}/{job['round']}"
                    history[result_key] = logs[log]
            keep = {f"{j.get('project')}/{j.get('candidate')}/{j.get('round')}"
                    for j in state.get("active_runs", [state])}
            for result in state.get("recent", []):
                parts = Path(result["path"]).parts
                if len(parts) >= 2:
                    keep.add(f"{parts[1]}/{result['candidate']}/{result['round']}")
            history = {key: events for key, events in history.items() if key in keep}
            readers = current
            payload = dict(loop=state.get("id"), logs=logs, waiting=waiting, history=history,
                           direct=direct, views=views)
            if payload != published:
                temp = SNAPSHOT.with_suffix(".tmp")
                temp.write_text(json.dumps(payload))
                os.replace(temp, SNAPSHOT)
                published = payload
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(2)


if __name__ == "__main__":
    main()

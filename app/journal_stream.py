"""Read disposable journals inside the container and emit only tool event fields."""

import json
from pathlib import Path
import re
import select
import sys


def tool_events(record, vibe):
    if vibe:
        if record.get("type") != "projection_delta":
            return
        for change in record["payload"]["delta"]:
            entry = change.get("entry") or {}
            detail = entry.get("detail") or {}
            if detail.get("kind") != "tool":
                continue
            state = entry.get("state") or {}
            tool = {
                "kind": "tool",
                "toolName": detail.get("toolName"),
                "input": arguments(detail.get("input")),
            }
            output = {"type": (state.get("output") or {}).get("type")}
            event = {
                "id": entry.get("id"),
                "updatedAt": entry.get("updatedAt"),
                "detail": tool,
                "state": {"status": state.get("status"), "output": output},
            }
            yield {"type": record["type"], "payload": {"delta": [{"entry": event}]}}
        return
    msg = record.get("message") or {}
    if record.get("type") == "model_change":
        yield dict(timestamp=record.get("timestamp"), type="model_change", modelId=record.get("modelId"))
    if msg.get("role") == "assistant":
        if msg.get("stopReason") == "error":
            code = re.search(
                r"^(?:HTTP(?: error)?[ :]+)?([45][0-9]{2})(?![0-9])", str(msg.get("errorMessage", ""))[:60]
            )
            yield dict(
                timestamp=record.get("timestamp"),
                type="model_error",
                http_code=int(code[1]) if code else None,
            )
        calls = [
            dict(type="toolCall", id=c.get("id"), name=c.get("name"), arguments=arguments(c.get("arguments")))
            for c in msg.get("content", [])
            if isinstance(c, dict) and c.get("type") == "toolCall"
        ]
        if calls:
            yield dict(timestamp=record["timestamp"], message=dict(role="assistant", content=calls))
    elif msg.get("role") == "toolResult":
        yield dict(
            timestamp=record["timestamp"],
            message=dict(
                role="toolResult", toolCallId=msg.get("toolCallId"), isError=bool(msg.get("isError"))
            ),
        )


def arguments(value):
    if isinstance(value, dict) and "file_path" in value and "path" not in value:
        value = dict(value, path=value["file_path"])
    return {
        k: value[k][:512]
        for k in ("path", "command")
        if isinstance(value, dict) and isinstance(value.get(k), str)
    }


def read_events(root, session, offsets):
    folder = root / "unified" / session / "journal" if session else root
    if session and not folder.is_dir():
        # Only the launched UUID is eligible, even if OAuth stores older journals.
        folder = Path.home() / ".vibe/logs/session/unified" / session / "journal"
    for path in sorted(folder.glob("*.jsonl")):
        if (session and not path.stem.isdigit()) or not path.is_file() or path.is_symlink():
            continue
        with path.open("rb") as stream:
            stream.seek(offsets.get(path, 0))
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offsets[path] = stream.tell()
                if len(line) > 8_000_000:
                    continue
                try:
                    yield from tool_events(json.loads(line), bool(session))
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue


if __name__ == "__main__":
    offsets = {}
    final = False
    while True:
        for event in read_events(Path(sys.argv[1]), sys.argv[2], offsets):
            print(json.dumps(event))
        if final:
            break
        final = bool(select.select([sys.stdin], [], [], 0.5)[0])

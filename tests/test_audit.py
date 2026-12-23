from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from app import audit, broker, control_mcp, journal_stream, live_activity, main
from app.run_history import RunHistory


RUN = "plot_02-20261223T100000Z"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "ROOT", tmp_path / "audits")


def test_timeline_survives_exit_rotation_and_reindex(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    target = tmp_path / "runs.json"
    start = datetime.now(timezone.utc)
    finished = start + timedelta(seconds=121)
    for code in (0, 1):
        key = RUN.replace("02-", f"0{code}-")
        (logs / (key + ".event")).write_text(
            f"{start.isoformat()} started stage3.txt\n{finished.isoformat()} finished (exit {code})\n"
        )
        (logs / (key + ".log")).write_text(
            "private text\nRendering plot_01 / lake\n"
            + (
                '429 "Upstream rejected request"\nError: This model is not available in your subscription tier\n'
                if code
                else ""
            )
        )
    for _ in range(2):
        RunHistory(tmp_path, target, collect=True).publish({})
    rows = json.loads(target.read_text())
    assert len(rows) == 2
    for row in rows:
        page = audit.page(row["run_id"])
        assert "private" not in json.dumps(page)
        assert page["summary"]["duration_s"] == 121
        assert page["summary"]["partial"]
        assert page["summary"]["exit_code"] == row["exit_code"]
        assert [x["kind"] for x in page["events"]].count("render") == 1
        if row["exit_code"]:
            assert page["summary"]["last_http_code"] == 429
            assert "subscription" in page["summary"]["last_error"]
    for p in logs.iterdir():
        p.unlink()
    RunHistory(tmp_path, target, collect=True).publish({})
    assert len(json.loads(target.read_text())) == 2


def test_pi_and_vibe_tools_are_sanitized_and_replay_safe():
    when = "2026-12-23T10:00:00+00:00"
    msg = {
        "timestamp": when,
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "toolCall",
                    "id": str(i),
                    "name": "bash",
                    "arguments": {"command": "cat .env | secret"},
                }
                for i in range(35)
            ],
        },
    }
    done = {"timestamp": when, "message": {"role": "toolResult", "toolCallId": "0", "content": "private"}}
    for _ in range(2):
        activity = live_activity.Activity(RUN)
        for record in (msg, done):
            for entry in journal_stream.tool_events(record, False):
                activity.consume(entry)
        assert len(activity.events) == 12
    vibe = live_activity.VibeActivity(datetime.fromtimestamp(0, timezone.utc), RUN)
    entry = {
        "id": "v",
        "updatedAt": 15000,
        "detail": {
            "kind": "tool",
            "toolName": "file_system.edit",
            "input": {"file_path": "model.py", "new_string": "private"},
        },
        "state": {"status": "completed"},
    }
    for event in journal_stream.tool_events(
        {"type": "projection_delta", "payload": {"delta": [{"entry": entry}]}}, True
    ):
        vibe.consume(event)
    page = audit.page(RUN)
    assert page["total"] == 37 and page["summary"]["tool_calls"] == 35
    assert page["events"][-1]["action"] == "edit model.py"
    assert not any(term in json.dumps(page) for term in (".env", "private", "secret"))
    assert page["events"][0]["call_id"] == page["events"][35]["call_id"]
    assert audit.location(RUN).stat().st_mode & 0o777 == 0o600


def test_jsonl_follow_and_final_drain(tmp_path):
    source = Path(journal_stream.__file__).read_text()
    with subprocess.Popen(
        [sys.executable, "-I", "-u", "-c", source, str(tmp_path), ""],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as reader:
        (tmp_path / "a.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": "2026-12-23T12:00:00Z",
                    "message": {"role": "toolResult", "toolCallId": "t", "isError": False},
                }
            )
            + "\n"
        )
        result, _ = reader.communicate(timeout=5)
        assert json.loads(result)["message"]["toolCallId"] == "t"


def test_api_mcp_and_legacy_share_events(monkeypatch):
    monkeypatch.setattr(main, "BEARER", "test-only")
    for mod in (main, control_mcp):
        monkeypatch.setattr(mod, "call", lambda action, **kwargs: broker.ACTIONS[action](**kwargs))
    for i in range(210):
        audit.append(RUN, "tool", f"step {i}", "completed")
    client = TestClient(main.app)
    url = f"/api/runs/{RUN}/audit"
    assert client.get(url).status_code == 401
    client.headers["Authorization"] = "Bearer test-only"
    expected = client.get(url + "?offset=0&limit=20").json()
    assert expected["next_offset"] == 20
    assert client.get(url + "?limit=201").status_code == 422
    assert client.get(url).json()["offset"] == 110
    assert client.get(f"/api/logs/{RUN}.log").json()["lines"][-1].endswith("step 209 · completed")
    response = client.post(
        "/mcp",
        json={
            "id": 1,
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "run_audit", "arguments": {"run_id": RUN, "limit": 20, "offset": 0}},
        },
    )
    actual = json.loads(response.json()["result"]["content"][0]["text"])
    assert actual["events"][0]["action"] == expected["events"][0]["action"]
    assert actual["total"] == expected["total"] == 210


def test_bounds_and_retention(tmp_path):
    with pytest.raises(ValueError):
        audit.location("../outside-20261223T100000Z")
    with pytest.raises(ValueError):
        audit.page(RUN, -1)
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    audit.append(RUN, "exit", "Exit", "completed", finished=old)
    audit.expire({RUN})
    assert audit.location(RUN).is_file()
    link = audit.ROOT / "bad"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        audit.page("bad-20261223T100000Z")
    audit.expire(set())
    assert not audit.location(RUN).exists()

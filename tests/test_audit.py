from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from app import audit, broker, control_mcp, journal_stream, live_activity, main, runner
from app.run_history import RunHistory


RUN = "plot_02-20261223T100000Z"


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        (
            "AttributeError: 'Context' object has no attribute 'object'",
            "Blender has no active object",
        ),
        (
            "Error: The model provider refused this request: This model is not available in your subscription tier",
            "subscription tier",
        ),
        ("Error: API error occurred: Status 404 Content-Type text/plain", "HTTP 404"),
        ("OSError: [Errno 5] Input/output error: /private", "input/output error"),
    ],
)
def test_exit_diagnostic_is_shared_by_the_loop_and_history(tmp_path, line, reason):
    log = tmp_path / "logs" / (RUN + ".log")
    log.parent.mkdir()
    log.write_text("private\n" + line + "\n")
    now = datetime.now(timezone.utc).isoformat()
    log.with_suffix(".event").write_text(f"{now} started stage1.txt\n{now} finished (exit 1)\n")
    audit.append(RUN, "phase", "Preview", "failed", code=1)
    dest = tmp_path / "runs.json"
    RunHistory(tmp_path, dest, collect=True).publish({})
    (row,) = json.loads(dest.read_text())
    assert row["failed_phase"] == "Preview"
    assert reason in runner.model_error(log)
    assert reason in row.get("last_error", f"HTTP {row.get('last_http_code')}")
    assert "private" not in json.dumps(row) + runner.model_error(log)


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
    done = {
        "timestamp": when,
        "message": {"role": "toolResult", "toolCallId": "0", "content": "private"},
    }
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
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "t",
                        "isError": False,
                    },
                }
            )
            + "\n"
        )
        result, _ = reader.communicate(timeout=5)
        assert json.loads(result)["message"]["toolCallId"] == "t"


def test_render_view_is_cleared_between_preview_and_agent():
    audit.append(RUN, "phase", "Preview", "started")
    audit.append(RUN, "render", "Rendering garden", "started", view="garden")
    assert audit.page(RUN)["summary"]["render_view"] == "garden"
    audit.append(RUN, "phase", "Run Vibe", "started")
    audit.append(RUN, "render", "Rendering top", "started", view="top")
    assert "render_view" not in audit.page(RUN)["summary"]
    audit.append(RUN, "phase", "Render export", "started")
    audit.append(RUN, "render", "Rendering lake", "started", view="lake")
    assert audit.page(RUN)["summary"]["render_view"] == "lake"
    audit.append(RUN, "exit", "Process exited", "failed", exit_code=1)
    assert "render_view" not in audit.page(RUN)["summary"]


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
            "params": {
                "name": "run_audit",
                "arguments": {"run_id": RUN, "limit": 20, "offset": 0},
            },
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


def test_reconciliation_is_exact_and_idempotent(tmp_path):
    from app.reconcile_audits import reconcile

    now = datetime.now(timezone.utc).isoformat()
    (tmp_path / (RUN + ".log")).write_text(
        "Preparing plot_02 review from previous.blend\nAttributeError: 'Context' object has no attribute 'object'\n"
    )
    audit.append(RUN, "error", "AttributeError", "failed")
    assert reconcile(RUN, tmp_path, {}) == 0
    audit.append(RUN, "exit", "Process exited", "failed", exit_code=1, finished=now)
    audit.append(RUN, "outcome", "Running Pi", "failed", failed_phase="Running Pi")
    assert reconcile(RUN, tmp_path, {}) == 1
    assert reconcile(RUN, tmp_path, {}) == 0
    assert audit.page(RUN)["summary"]["failed_phase"] == "Preview"

    other = RUN.replace("02-", "03-")
    audit.append(other, "exit", "Process exited", "completed", exit_code=0, finished=now)
    audit.append(other, "artifacts", "Output", "saved", output="projects/exact")
    assert reconcile(other, tmp_path, {"projects/other": ("a" * 40, now)}) == 0
    for expected in [1, 0]:
        assert reconcile(other, tmp_path, {"projects/exact": ("a" * 40, now)}) == expected
    assert audit.page(other)["summary"]["commit"] == "a" * 40

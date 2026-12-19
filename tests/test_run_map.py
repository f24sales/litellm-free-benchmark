import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import control_mcp, live_activity, loops, main, runner
from app.run_history import RunHistory

URL = "/api/logs/plot_01-20261219T095901Z.log"
START = "2026-12-19T09:59:01+00:00"


def mcp(tool, **params):
    return control_mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": tool, "arguments": params}})


def test_adopt_direct_launch_and_keep_settings(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / URL.split("/")[-1]
    path.with_suffix(".event").write_text(f"{START} started stage1.txt\n")
    path.write_text('Read blend: "/instructions/previous.blend"\nRendering plot_01 / top\n')
    monkeypatch.setattr(live_activity, "STATE", tmp_path / "last-loop.json")
    job = dict(candidate="plot_01", started=START, log_url=URL)
    candidate = dict(name="plot_01", stage=2, stage_model={"1": "actual"}, model="next",
                     stage_platform={"1": "vibe"})
    replies = {"projects": [dict(name="demo", candidates=[candidate])], "health": {"running": [job]}}
    monkeypatch.setattr(live_activity, "exchange", lambda action, *_: {"result": replies[action]})
    runs, known = live_activity.observed_jobs({"status": "idle"}, {})
    assert runs[0]["phase"] == "Running Vibe" and runs[0]["model"] == "actual"
    candidate["stage_model"]["1"] = "changed"
    runs, _ = live_activity.observed_jobs({"status": "failed"}, known)
    assert runs[0]["model"] == "actual"
    archive = RunHistory(tmp_path, tmp_path / "index")
    archive.publish({"active_runs": runs})
    record = json.loads(archive.destination.read_text())[0]
    assert record["status"] == "running" and record["render_view"] == "top"
    owned, standalone = live_activity.observed_jobs({"status": "running", "active_runs": [job]}, known)
    assert owned == [job] and not standalone


def test_http_mcp_share_map_and_live_events(monkeypatch, tmp_path):
    job = dict(candidate="plot_01", log_url=URL, started=START, model="actual", platform="vibe")
    other = dict(candidate="plot_02", log_url="/api/logs/other.log")
    data = {"health": {"running": [job, other], "runtime": {"max_containers": 2}},
            "loopStatus": {"status": "running", "active_runs": [other], "id": "test", "queue": []},
            "projects": [{"name": "demo", "candidates": []}]}
    monkeypatch.setattr(main, "call", lambda action: data[action])
    monkeypatch.setattr(main, "BEARER", "example")
    snapshot = tmp_path / "snapshot"
    snapshot.write_text(json.dumps({"logs": {URL: [{"action": "read"}]}, "loop": "another"}))
    monkeypatch.setattr(main, "ACTIVITY", snapshot)
    client = TestClient(main.app)
    assert client.get("/api/loop?map=true").status_code == 401
    client.cookies.set("orchestrator_bearer", "example")
    view = client.get("/api/loop?map=true").json()
    assert view == json.loads(mcp("benchmark_map")["result"]["content"][0]["text"])
    assert view["setup"]["projects"] == data["projects"]
    assert len(view["runs"]) == 2 and view["runs"][1]["live_events"] == [{"action": "read"}]
    data["loopStatus"] = {"status": "failed", "active_runs": []}
    data["health"]["running"] = [job]
    assert client.get("/api/loop?map=true").json()["status"] == "running"
    assert client.get("/api/loop").json()["direct_runs"][0]["log_url"] == URL
    data["health"]["running"] = []
    assert client.get("/api/loop?map=true").json()["runs"] == []


def test_mcp_controls_use_http_validation(monkeypatch):
    monkeypatch.setattr(main, "call", lambda action, **args: dict(action=action, **args))
    assert "error" in mcp("set_runtime", max_containers=0)
    assert "error" in mcp("change_mode", mode="other", runs=1, loop_id="id")
    reply = mcp("set_stage_plan", name="demo", cand="plot", stages={"1": {"platform": "vibe"}})
    assert json.loads(reply["result"]["content"][0]["text"])["action"] == "setStagePlan"
    assert "error" in mcp("run_candidate", name="demo", cand="plot", dry_run="no")


def test_direct_cancel_is_scoped(monkeypatch):
    item = dict(candidate="plot_01", log_url=URL, log=URL.split("/")[-1], can_cancel_direct=True)
    monkeypatch.setattr(runner, "health", lambda: {"running": [item]})
    called = []
    monkeypatch.setattr(runner, "stop_candidate", lambda cand, log, direct: called.append((cand, log, direct)))
    with pytest.raises(HTTPException):
        loops.cancel("direct", "direct", URL + ".old")
    assert not called
    loops.cancel("direct", "direct", URL)
    assert called == [("plot_01", item["log"], True)]

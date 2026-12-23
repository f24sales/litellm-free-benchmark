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


def test_partial_stage_plan_http_and_mcp(tmp_path, monkeypatch):
    from app import broker

    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(main, "call", lambda action, **args: broker.set_stage_plan(**args))
    monkeypatch.setattr(main, "BEARER", "example")
    source = runner.PROJECTS / "demo" / "project.json"
    profile = tmp_path / "custom/demo/podman.json"
    models = tmp_path / "models.json"
    for folder in (source.parent, profile.parent, tmp_path / "stages", tmp_path / "pi-env"):
        folder.mkdir(parents=True)
    for n in range(3):
        (tmp_path / f"stages/stage{n}.txt").write_text("Prompt")
    (tmp_path / "pi-env/plot_02.env").write_text("PI_PROVIDER_ALIAS=example\n")
    profile.write_text(json.dumps({"plot_02": {"models": str(models)}}))
    models.write_text(json.dumps({"providers": {"example": {"models": [{"id": "nemotron"}]}}}))
    other = dict(name="plot_01", stage=2, model="other")
    plot = dict(name="plot_02", stage=1, model="nemotron", stage_model={"0": "retired"})
    source.write_text(json.dumps(dict(name="demo", roots={"workspace": str(tmp_path)},
                                      stages_dir="stages", candidates=[other, plot])))
    client = TestClient(main.app)
    client.cookies.set("orchestrator_bearer", "example")
    url = "/api/projects/demo/candidates/plot_02/stage-plan"
    edit = {"stages": {"1": {"model": "nemotron", "thinking": "medium"}}, "starting_stage": 1}
    assert client.put(url, json=edit).status_code == 200
    project = json.loads(source.read_text())
    assert project["candidates"][0] == other
    saved = project["candidates"][1]
    assert saved["stage_model"] == {"0": "retired", "1": "nemotron"}
    assert saved["stage_platform"] == {"1": "pi"}

    # A future stage may reference a model that has since left the catalog.
    for field, value in (("model", "retired"), ("thinking", "high"), ("platform", "pi"), ("access", "litellm_api")):
        saved["stage_" + field]["2"] = value
    source.write_text(json.dumps(project))
    reply = mcp("set_stage_plan", name="demo", cand="plot_02", stages={"1": {"model": None}})
    assert not reply["result"].get("isError")
    updated = json.loads(source.read_text())["candidates"][1]
    assert updated["stage_model"] == {"0": "retired", "2": "retired"}
    assert updated["stage_thinking"] == {"2": "high"}
    assert updated["stage_platform"] == saved["stage_platform"]
    assert updated["stage_access"] == saved["stage_access"]

    before = source.read_bytes()
    assert client.put(url, json=dict(edit, removed_stages=[1])).status_code == 409
    assert client.put(url, json=dict(edit, starting_stage=9)).status_code == 400
    assert client.put(url, json={"stages": {"1": {"model": "retired"}}}).status_code == 400
    assert source.read_bytes() == before
    assert client.put(url, json=dict(edit, removed_stages=[2])).status_code == 200
    updated = json.loads(source.read_text())["candidates"][1]
    assert updated["excluded_stages"] == [2]
    assert all("2" not in values for key, values in updated.items() if key.startswith("stage_"))


def test_zero_additional_turns_http_and_mcp(monkeypatch):
    monkeypatch.setattr(main, "call", lambda action, **args: dict(action=action, **args))
    monkeypatch.setattr(main, "BEARER", "example")
    client = TestClient(main.app)
    client.cookies.set("orchestrator_bearer", "example")
    params = dict(loop_id="active", mode="loop", remaining=True, runs=0)
    expected = dict(action="changeMode", **params)
    assert client.put("/api/loop/mode", json=params).json() == expected
    assert json.loads(mcp("change_mode", **params)["result"]["content"][0]["text"]) == expected
    for invalid in [dict(remaining=False), dict(mode="once"), dict(mode="infinite")]:
        assert client.put("/api/loop/mode", json={**params, **invalid}).status_code == 422

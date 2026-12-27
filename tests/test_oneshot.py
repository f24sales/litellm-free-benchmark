"""Lifecycle and broker restart tests without Podman, model traffic or external Git."""
import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app import audit, loops, oneshot, runner


@pytest.fixture
def job(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(runner, "DATA", tmp_path)
    monkeypatch.setattr(runner, "_running", {})
    monkeypatch.setattr(loops, "_state_file", tmp_path / "last-loop.json")
    monkeypatch.setattr(loops, "_active", False)
    monkeypatch.setattr(loops, "_cancel_loop", False)
    monkeypatch.setattr(loops, "_cancelled_logs", set())
    monkeypatch.setattr(audit, "ROOT", tmp_path / "audits")
    monkeypatch.setattr(oneshot, "unit_alive", lambda unit: True)
    command = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(oneshot.subprocess, "run", command)
    project = dict(name="island", roots=dict(workspace=str(tmp_path), git=str(tmp_path / "repo")),
                   remove_container_after_run=True, session_mode="ephemeral",
                   execution=dict(type="systemd-oneshot", user=True, collect=True, resume_monitoring=True))
    candidate = dict(name="left", workspace=str(tmp_path / "left"), model="model", stage=1)
    (tmp_path / "left").mkdir()
    log = logs / "left-20261223T000000Z.log"
    log.touch()
    settings = dict(project="island", stage="stage1.txt", platform="pi", model="model", access="api",
                    thinking="high", can_cancel_direct=False)
    plan = ["fixture", "island/left", "hash", ["--env-file", "credential-path"], ["pi", "--print", "test-prompt"]]
    started = datetime.now(timezone.utc)

    def launch(direct=False):
        assignment = None if direct else dict(loop_id="a" * 32, slot=4, round=2)
        return oneshot.launch(plan, project, candidate, log, started, settings, assignment)

    return launch, project, command


def test_fixed_unit_and_private_input(job):
    launch, project, command = job
    assert oneshot.enabled(project) and not oneshot.enabled({})
    for change in (dict(user=False), dict(collect=False), dict(resume_monitoring=1), dict(extra="shell")):
        with pytest.raises(HTTPException):
            oneshot.enabled(dict(project, execution={**project["execution"], **change}))
    handle = launch()
    argv = command.call_args.args[0]
    assert {"--user", "--collect", "--no-block", "--service-type=oneshot"} <= set(argv)
    assert "--wait" not in argv and "--pipe" not in argv
    assert handle.path.with_suffix(".plan").stat().st_mode & 0o777 == 0o600
    for secret in ("test-prompt", "credential-path"):
        assert secret not in str(argv) and secret not in handle.path.read_text()


def test_completed_during_outage_is_counted_once(job, monkeypatch):
    launch, _, _ = job
    handle = launch()
    monkeypatch.setattr(oneshot.candidate_job, "execute", lambda *args: 0)
    monkeypatch.setattr(oneshot.results, "private_repo", lambda project: runner.DATA / "repo")
    snapshot, push = Mock(return_value=("output", 3)), Mock(return_value="commit")
    monkeypatch.setattr(oneshot.results, "snapshot", snapshot)
    monkeypatch.setattr(oneshot.results, "publish_snapshot", push)
    monkeypatch.setattr(runner, "start_candidate", Mock(side_effect=AssertionError("duplicate launch")))
    assert oneshot.run(handle.path) == 0
    oneshot.finalize(handle.path)
    oneshot.finalize(handle.path)
    assert not handle.path.with_suffix(".plan").exists()
    assert snapshot.call_count == push.call_count == 1
    assert snapshot.call_args.args[5] == "a" * 32 + "-002"
    state = dict(id="a" * 32, durable=True, status="running", position=4, total=4,
                 queue=[["island", "right"], ["island", "left"]], mode="loop", rounds=2, queue_size=2,
                 completed=3, recent=[], active_runs=[dict(slot=4, project="island", candidate="left", round=2)])
    loops._save(state)
    loops.recover()
    with loops._changed:
        assert loops._changed.wait_for(lambda: not loops._active, timeout=4)
    loops.recover()
    final = loops.status()
    assert final["status"] == "succeeded" and final["completed"] == 4
    assert [r["commit"] for r in final["recent"]] == ["commit"]
    runner.start_candidate.assert_not_called()


def test_direct_job_survives_and_can_be_stopped_by_exact_unit(job):
    launch, _, command = job
    handle = launch(direct=True)
    loops.recover()
    row, = runner.health()["running"]
    assert row["unit"] == handle.state["unit"]
    runner.stop_candidate("left", row["log"], direct=True)
    assert command.call_args.args[0] == ["systemctl", "--user", "stop", row["unit"]]


def test_agent_failure_does_not_publish(job, monkeypatch):
    launch, _, _ = job
    handle = launch()
    monkeypatch.setattr(oneshot.results, "private_repo", lambda project: runner.DATA)
    monkeypatch.setattr(oneshot.candidate_job, "execute", lambda *args: 7)
    push = Mock()
    monkeypatch.setattr(oneshot.results, "publish_snapshot", push)
    assert oneshot.run(handle.path) == 7
    oneshot.finalize(handle.path)
    assert handle.poll() == 7
    assert audit.page(handle.state["run_id"])["summary"]["exit_code"] == 7
    push.assert_not_called()


def test_missing_unit_is_a_failure_not_a_retry(job, monkeypatch):
    launch, _, _ = job
    handle = launch()
    monkeypatch.setattr(oneshot, "unit_alive", lambda unit: False)
    assert handle.poll() == 1
    assert "without a completion record" in handle.state["detail"]
    assert not handle.path.with_suffix(".plan").exists()


@pytest.mark.parametrize("phase, message", [
    ("Check delivery", "Missing delivery. Export skipped."),
    ("Load scene", "Unable to load the selected Blender scene."),
])
def test_scene_errors_stop_before_collection(job, monkeypatch, phase, message):
    launch, _, _ = job
    handle = launch()
    monkeypatch.setattr(oneshot.results, "private_repo", lambda project: runner.DATA / "repo")
    monkeypatch.setattr(oneshot.candidate_job, "execute",
                        Mock(side_effect=oneshot.candidate_job.DeliveryError(message, phase=phase)))
    snapshot, push = Mock(), Mock()
    monkeypatch.setattr(oneshot.results, "snapshot", snapshot)
    monkeypatch.setattr(oneshot.results, "publish_snapshot", push)
    assert oneshot.run(handle.path) == 1
    oneshot.finalize(handle.path)
    assert handle.poll() == 1
    assert handle.state["phase"] == phase
    assert handle.state["detail"] == message
    assert handle.state["exit_code"] == 1
    snapshot.assert_not_called()
    push.assert_not_called()


@pytest.mark.parametrize("exit_code", [1, 137])
def test_nonzero_exit_skips_only_that_candidate_on_future_turns(job, monkeypatch, exit_code):
    _, project, _ = job
    names = ("left", "middle", "right")
    project["candidates"] = [dict(name=name, model="model", stage=1) for name in names]
    calls = []

    def launch(project_name, candidate, *, assignment, **kwargs):
        turn = assignment["round"]
        calls.append((candidate, turn))
        run_id = f"{candidate}-20261227T00000{turn}Z"
        handle = Mock()
        handle.state = dict(run_id=run_id, unit=run_id + ".service", started=loops.now(),
                            phase="Running Pi", entry={"path": run_id},
                            settings=dict(platform="pi", model="model", stage="stage1.txt",
                                          access="api", thinking="high"))
        handle.wait.return_value = exit_code if (candidate, turn) == ("middle", 2) else 0
        return dict(run_id=run_id, log=run_id + ".log", unit=handle.state["unit"]), handle

    monkeypatch.setattr(runner, "load_project", lambda name: project)
    monkeypatch.setattr(runner, "start_candidate", launch)
    monkeypatch.setattr(runner, "runtime", lambda: {"max_containers": 1})
    monkeypatch.setattr(runner, "health", lambda: {"running": []})
    loops.start(4, ["island"])
    with loops._changed:
        assert loops._changed.wait_for(lambda: not loops._active, timeout=5)

    assert calls == [(name, turn) for turn in range(1, 5) for name in names
                     if name != "middle" or turn <= 2]
    state = loops.status()
    assert state["status"] == "finished_with_skips"
    assert state["completed"] == 9 and state["skipped"] == 1
    assert [row["candidate"] for row in state["deselected"]] == ["middle"]

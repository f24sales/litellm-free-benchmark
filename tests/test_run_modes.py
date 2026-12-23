import copy
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app import loops


def test_switch_modes_and_reload_stage_before_each_run(tmp_path):
    project = {"name": "island", "roots": {"workspace": str(tmp_path)}, "candidates": [
        {"name": "plot", "stage": 2, "model": "sample", "workspace": str(tmp_path / "plot")}
    ]}
    stages = []

    def launch(name, cand, project_snapshot, scheme):
        stage = project_snapshot["candidates"][0]["stage"]
        stages.append(stage)
        proc = Mock()

        def wait():
            if len(stages) == 1:
                loops.change_mode("test", "once", 2)
                loops.change_mode("test", "loop", 2)
                loops.change_mode("test", "infinite", 2)
                project["candidates"][0]["stage"] = 4
            if len(stages) == 3:
                loops.change_mode("test", "once", 2)
            return 0

        proc.wait.side_effect = wait
        return {"stage": f"stage{stage}.txt", "started": loops.now(), "log": "test.log"}, proc

    state = dict(id="test", status="running", completed=0, recent=[], queue_size=1)
    loops.set_mode(state, "loop", 1)
    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops, "_active", True), patch.object(loops, "_cancel_loop", False), \
         patch.object(loops.runner, "load_project", side_effect=lambda name: copy.deepcopy(project)), \
         patch.object(loops.runner, "start_candidate", side_effect=launch), \
         patch.object(loops.results, "private_repo"), patch.object(loops.results, "inventory"), \
         patch.object(loops.results, "snapshot", return_value=(Path("output"), 1)), \
         patch.object(loops.results, "publish_snapshot", return_value="abc"):
        loops._save(state)
        with pytest.raises(HTTPException):
            loops.change_mode("stale", "infinite", 2)
        loops._execute(state, [("island", "plot")])
        assert stages == [2, 4, 4]
        assert loops.status()["completed"] == 3
        assert loops.status()["status"] == "succeeded"


def test_mode_saved_during_old_run_applies_once_after_success(tmp_path):
    from app import mode_handoff as handoff

    state = dict(id="old", status="running", total=1, project="demo", candidate="plot")
    calls = []

    def rpc(action, **params):
        if action == "loopStatus":
            return state.copy()
        calls.append((action, params))

    with patch.object(handoff, "_intent", tmp_path / "mode.json"), patch.object(handoff, "call", rpc):
        assert handoff.choose("old", "infinite", 0)["total"] is None
        assert handoff.choose("old", "once", 0)["total"] == 1
        assert handoff.choose("old", "loop", 3)["total"] == 4
        handoff.reconcile()
        assert calls == []
        state["status"] = "succeeded"
        handoff.reconcile()
        handoff.reconcile()
        assert calls == [("continueCompleted", dict(loop_id="old", mode="loop", turns=3))]


def test_cancelled_run_has_no_continuation(tmp_path):
    from app import mode_handoff as handoff

    state = dict(id="old", status="running", total=1, project="demo", candidate="plot")
    with patch.object(handoff, "_intent", tmp_path / "mode.json"), patch.object(handoff, "call", return_value=state) as rpc:
        handoff.choose("old", "infinite", 0)
        state["status"] = "cancelled"
        handoff.reconcile()
        assert handoff.pending() is None
        assert all(args[0] == "loopStatus" for args, _ in rpc.call_args_list)


@pytest.mark.parametrize("original", ["infinite", "once", "loop"])
def test_finish_active_freezes_dispatched_slots_mid_round(tmp_path, original):
    jobs = [dict(candidate=name, slot=slot) for name, slot in (("left", 6), ("right", 8))]
    state = dict(id="test", status="running", mode=original, queue_size=3, rounds=3, position=8,
                 queue=[["demo", name] for name in ("left", "right", "waiting")],
                 active_runs=jobs, completed=5, total=None if original == "infinite" else 9)
    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops, "_active", True), patch.object(loops, "_cancel_loop", False), \
         patch.object(loops.runner, "health", return_value={"running": []}), \
         patch.object(loops.runner, "stop_candidate") as stop:
        loops._save(state)
        frozen = loops.change_mode("test", "loop", 0, remaining=True)
        assert frozen["active_runs"] == jobs and frozen["total"] == frozen["position"] == 8
        assert frozen["rounds"] == 3 and not loops.upcoming(loops._read(), 10)
        stop.assert_not_called()
        assert loops.change_mode("test", "loop", 2, remaining=True)["total"] == 10
        with pytest.raises(HTTPException):
            loops.change_mode("test", "loop", 0)

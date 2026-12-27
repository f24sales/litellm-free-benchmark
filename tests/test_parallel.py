import threading
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app import loops


@pytest.mark.parametrize("mode", ["loop", "once"])
def test_confirm_raise_and_monitor_two_real_workers(tmp_path, mode):
    entered = {name: threading.Event() for name in ("left", "right")}
    release = threading.Event()
    project = dict(name="demo", roots={"workspace": str(tmp_path)}, candidates=[
        dict(name=name, model="test", workspace=str(tmp_path / name)) for name in entered])

    def launch(name, cand, **kwargs):
        entered[cand].set()
        proc = Mock()
        proc.wait.side_effect = lambda: 0 if release.wait(5) else 1
        return dict(started=loops.now(), log=cand + ".log", stage="stage1.txt"), proc

    capacity = {"max_containers": 1}
    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops.runner, "load_project", return_value=project), \
         patch.object(loops.runner, "runtime", return_value=capacity), \
         patch.object(loops.runner, "save_runtime", side_effect=capacity.update), \
         patch.object(loops.runner, "start_candidate", side_effect=launch), \
         patch.object(loops.results, "private_repo"), patch.object(loops.results, "inventory"), \
         patch.object(loops.results, "snapshot", return_value=("out", 1)), \
         patch.object(loops.results, "publish_snapshot", return_value="abc"):
        state = loops.start(1, ["demo"], mode=mode)
        assert state["total"] == 2
        try:
            assert entered["left"].wait(2)
            offer = loops.capacity(2, preview=True)
            assert offer["jobs"] == [["demo", "right"]]
            assert not entered["right"].is_set()
            with pytest.raises(HTTPException):
                loops.capacity(2, expected={})
            loops.capacity(2, expected=offer)
            assert entered["right"].wait(2)
            jobs = loops.status()["active_runs"]
            assert {j["log_url"] for j in jobs} == {"/api/logs/left.log", "/api/logs/right.log"}
            with pytest.raises(HTTPException):
                loops.capacity(1, preview=True)
        finally:
            release.set()
            with loops._changed:
                assert loops._changed.wait_for(lambda: not loops._active, timeout=3)
        assert loops.status()["completed"] == 2


def test_one_candidate_cannot_be_started_twice_even_in_infinite_mode():
    state = {"position": 1, "queue": [["demo", "plot"]], "total": None,
             "active_runs": [{"candidate": "plot", "log_url": "/api/logs/current"}]}
    assert loops.upcoming(state, 2) == []


def test_add_candidate_to_running_loop_with_free_slot(tmp_path):
    started = {c: threading.Event() for c in ("vibe", "nemotron")}
    release = threading.Event()
    project = dict(name="demo", roots={"workspace": str(tmp_path)}, candidates=[
        dict(name=name, model=name, workspace=str(tmp_path / name)) for name in started])

    def launch(name, cand, **kwargs):
        started[cand].set()
        proc = Mock()
        proc.wait.side_effect = lambda: 0 if release.wait(5) else 1
        return dict(started=loops.now(), log=cand + ".log", stage="stage1.txt"), proc

    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops.runner, "load_project", return_value=project), \
         patch.object(loops.runner, "runtime", return_value={"max_containers": 2}), \
         patch.object(loops.runner, "start_candidate", side_effect=launch), \
         patch.object(loops.results, "private_repo"), patch.object(loops.results, "inventory"), \
         patch.object(loops.results, "snapshot", return_value=("out", 1)), \
         patch.object(loops.results, "publish_snapshot", return_value="abc"):
        run = loops.start(1, ["demo"], candidates={"demo": ["vibe"]})
        try:
            assert started["vibe"].wait(2)
            params = dict(additions=[["demo", "nemotron"]], loop_id=run["id"])
            offer = loops.capacity(2, preview=True, **params)
            assert offer["jobs"] == [["demo", "nemotron"]]
            assert not started["nemotron"].is_set()
            loops.capacity(2, expected=offer, **params)
            assert started["nemotron"].wait(2)
            assert len(loops.status()["active_runs"]) == 2
            with pytest.raises(HTTPException):
                loops.capacity(2, expected=offer, **params)
        finally:
            release.set()
            with loops._changed:
                assert loops._changed.wait_for(lambda: not loops._active, timeout=3)
        assert loops.status()["completed"] == 2


def test_one_run_edits_only_waiting_candidates(tmp_path):
    project = dict(candidates=[dict(name=n) for n in ("left", "right")])
    state = dict(id="live", status="running", mode="once", position=1,
                 queue=[["demo", "left"]], queue_size=1, total=1, rounds=1,
                 active_runs=[{"candidate": "left", "log_url": "/api/logs/left.log"}])
    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops, "_active", True), patch.object(loops, "_cancel_loop", False), \
         patch.object(loops.runner, "load_project", return_value=project), \
         patch.object(loops.runner, "runtime", return_value={"max_containers": 2}), \
         patch.object(loops.runner, "health", return_value={"running": []}):
        loops._save(state)
        params = dict(loop_id="live", waiting=[["demo", "right"]])
        sequential = loops.capacity(1, preview=True, **params)
        parallel = loops.capacity(2, preview=True, **params)
        assert sequential["jobs"] == []
        assert parallel["jobs"] == [["demo", "right"]]
        assert loops._read() == state
        loops.capacity(1, expected=sequential, **params)
        edited = loops._read()
        assert edited["total"] == 2
        assert loops.upcoming(edited, loops.parallel_limit(edited)) == []
        edited["active_runs"] = []
        assert loops.upcoming(edited, loops.parallel_limit(edited)) == [("demo", "right")]
        with pytest.raises(HTTPException):
            loops.capacity(2, expected=parallel, **params)
        with pytest.raises(HTTPException):
            loops.capacity(2, loop_id="live", waiting=[["demo", "left"]], preview=True)
        remove = loops.capacity(1, loop_id="live", waiting=[], preview=True)
        loops.capacity(1, loop_id="live", waiting=[], expected=remove)
        assert loops._read()["queue"] == [["demo", "left"]]
        assert loops._read()["total"] == 1


@pytest.mark.parametrize("limit", [1, 2])
def test_infinite_deselects_failed_candidate_until_manual_retry(tmp_path, limit):
    project = dict(name="demo", roots={"workspace": str(tmp_path)}, candidates=[
        dict(name=name, model=name, workspace=str(tmp_path / name)) for name in ("bad", "good")])
    calls = []
    release = threading.Event()
    entered = threading.Event()
    retried = threading.Event()

    def launch(name, cand, **kwargs):
        calls.append(cand)
        proc = Mock()
        if cand == "bad":
            if calls.count("bad") == 2:
                retried.set()
            proc.wait.return_value = 1
        else:
            entered.set()
            proc.wait.side_effect = lambda: 0 if release.wait(5) else 1
        return dict(started=loops.now(), log=f"{cand}-{len(calls)}.log", stage="stage1.txt"), proc

    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops.runner, "load_project", return_value=project), \
         patch.object(loops.runner, "runtime", return_value={"max_containers": limit}), \
         patch.object(loops.runner, "start_candidate", side_effect=launch), \
         patch.object(loops.results, "private_repo"), patch.object(loops.results, "inventory"), \
         patch.object(loops.results, "snapshot", return_value=("out", 1)), \
         patch.object(loops.results, "publish_snapshot", return_value="abc"):
        run = loops.start(1, ["demo"], mode="infinite")
        try:
            assert entered.wait(2)
            with loops._changed:
                assert loops._changed.wait_for(lambda: loops.status()["queue"] == [["demo", "good"]], timeout=2)
            live = loops.status()
            assert live["status"] == "running" and live["deselected"][0]["candidate"] == "bad"
            assert "failure" not in live
            params = dict(additions=[["demo", "bad"]], loop_id=run["id"])
            offer = loops.capacity(limit, preview=True, **params)
            assert offer["jobs"] == ([["demo", "bad"]] if limit == 2 else [])
            assert calls.count("bad") == 1
            loops.capacity(limit, expected=offer, **params)
            if limit == 1:
                release.set()
            assert retried.wait(2)
            with loops._changed:
                assert loops._changed.wait_for(lambda: len(loops.status()["failed_runs"]) == 2, timeout=2)
            assert loops.status()["deselected"][0]["event"] != live["deselected"][0]["event"]
            loops.change_mode(run["id"], "once", 1)
        finally:
            release.set()
            with loops._changed:
                assert loops._changed.wait_for(lambda: not loops._active, timeout=3)
        assert calls.count("bad") == 2
        with patch.object(loops.threading, "Thread"):
            try:
                assert loops.start(1, ["demo"])["queue"] == [("demo", "good")]
            finally:
                loops._active = False


def test_infinite_stops_when_every_candidate_fails(tmp_path):
    project = dict(name="demo", roots={"workspace": str(tmp_path)},
                   candidates=[dict(name="only", model="m", workspace=str(tmp_path / "only"))])
    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops.runner, "load_project", return_value=project), \
         patch.object(loops.results, "private_repo", side_effect=HTTPException(409, "Test failure")):
        loops.start(1, ["demo"], mode="infinite")
        with loops._changed:
            assert loops._changed.wait_for(lambda: not loops._active, timeout=2)
        state = loops.status()
        assert state["status"] == "failed"
        assert state["queue"] == [] and state["position"] == 1
        assert state["detail"] == "Test failure"


@pytest.mark.parametrize("limit", [1, 2])
def test_failure_withdraws_only_that_plot_and_advances_each_survivor(tmp_path, limit):
    project = dict(name="demo", roots={"workspace": str(tmp_path)}, stages_dir="stages",
                   candidates=[dict(name=name, model=name, stage=4, stage_platform={str(i): "pi" for i in range(1, 4)},
                                    workspace=str(tmp_path / name))
                               for name in ("broken", "one", "two")])
    prompts = {n: tmp_path / f"stage{n}.txt" for n in range(1, 4)}
    for path in prompts.values():
        path.write_text("Build")
    calls = []

    def launch(name, cand, project_snapshot, **kwargs):
        level = next(row["stage"] for row in project_snapshot["candidates"] if row["name"] == cand)
        calls.append((cand, level))
        proc = Mock()
        proc.wait.return_value = int(cand == "broken")
        return dict(started=loops.now(), log=f"{cand}-{level}.log", stage=f"stage{level}.txt"), proc

    with patch.object(loops, "_state_file", tmp_path / "loop.json"), \
         patch.object(loops.runner, "load_project", return_value=project), \
         patch.object(loops.runner, "runtime", return_value={"max_containers": limit}), \
         patch.object(loops.runner, "stage_files", return_value=prompts), \
         patch.object(loops.runner, "start_candidate", side_effect=launch), \
         patch.object(loops.results, "private_repo"), patch.object(loops.results, "inventory"), \
         patch.object(loops.results, "snapshot", return_value=("out", 1)), \
         patch.object(loops.results, "publish_snapshot", return_value="abc"):
        loops.start(1, ["demo"], stage_range={"first": 1, "last": 3})
        with loops._changed:
            assert loops._changed.wait_for(lambda: not loops._active, timeout=5)
        state = loops.status()
        assert state["status"] == "finished_with_skips"
        assert state["total"] == 7 and state["completed"] == 6
        assert [row["candidate"] for row in state["deselected"]] == ["broken"]
        for name in ("one", "two"):
            assert [s for c, s in calls if c == name] == [1, 2, 3]
        assert all(row["stage"] == 4 for row in project["candidates"])

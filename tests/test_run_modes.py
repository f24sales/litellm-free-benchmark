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
         patch.object(loops, "_cancel_candidate", False), \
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

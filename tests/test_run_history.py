import json

from app.run_history import RunHistory


def test_separate_launches_survive_reload_and_do_not_leak_raw_logs(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    target = tmp_path / "runs.json"
    for i in range(13):
        path = logs / f"plot_01-20261219T08{i:02}29Z.event"
        path.write_text(f"2026-12-19T08:{i:02}:29+00:00 started stage1.txt\n"
                        f"2026-12-19T08:{i:02}:31+00:00 finished (exit {i % 2})\n")
        path.with_suffix(".log").write_text("private text")
    path.write_text("2026-12-19T08:12:29+00:00 started stage1.txt\n")
    path.with_suffix(".log").write_text("Rendering plot_01 / top\nBlender quit\nprivate text /workspace/secret\nRendering plot_01 / garden\n")
    current = {"active_runs": [{"log_url": "/api/logs/" + path.with_suffix(".log").name}]}
    RunHistory(tmp_path, target).publish(current)
    rows = json.loads(target.read_text())
    assert len({item["log_url"] for item in rows}) == 13
    assert [item["status"] for item in rows[:3]] == ["running", "failed", "finished"]
    assert rows[0]["render_view"] == "garden"
    assert "private" not in target.read_text() and "secret" not in target.read_text()
    with path.open("a") as out:
        out.write("2026-12-19T08:15:29+00:00 finished (exit 0)\n")
    RunHistory(tmp_path, target).publish({})
    assert json.loads(target.read_text())[0]["status"] == "finished"
    RunHistory(tmp_path, target).publish({"failed_runs": current["active_runs"]})
    assert json.loads(target.read_text())[0]["status"] == "failed"

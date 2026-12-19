import base64
import json
import os
import socketserver
import threading
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app import broker, control_mcp, gallery, gallery_job, rpc, runner

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    root = projects / "example"
    root.mkdir(parents=True)
    workspace = tmp_path / "work"
    (workspace / "workspace_a" / "shots").mkdir(parents=True)
    (root / "project.json").write_text(json.dumps({
        "name": root.name, "roots": {"workspace": str(workspace)}, "candidates": [{"name": "a"}]}))
    (root / "gallery.json").write_text(json.dumps({
        "directory": "$EXPORT", "views": {"west": "West", "east": "East"},
        "companions": [".blend"], "render_now": True}))
    (root / "env.json").write_text('{"EXPORT":"/workspace/shots"}')
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PROJECTS", projects)
    monkeypatch.setattr(runner, "DATA", tmp_path / "data")
    return root


def archive(project, day, names):
    run = project / "candidates/a/runs" / str(day)
    target = run / "files/shots"
    target.mkdir(parents=True)
    for name in names:
        (target / name).write_bytes(PNG if name.endswith(".png") else b"file")
    (run / "run.json").write_text(json.dumps({
        "finished": f"2026-01-{day:02d}T12:00:00+00:00", "candidate": "a", "project": "example",
        "stage": "stage3.txt", "files": ["shots/" + name for name in names]}))
    return target


def complete(stem):
    return [stem + suffix for suffix in (".blend", "_west.png", "_east.png")]


def test_choose_one_complete_set_and_reject_unlisted_files(project):
    old = archive(project, 1, complete("p2") + complete("p10"))
    newer = archive(project, 2, ["a_west.png", "b_east.png", "a.blend"])
    (newer / "a_east.png").write_bytes(PNG)
    meta, images = next(gallery.sets())
    assert images["east"] == old / "p10_east.png"
    assert [v["id"] for v in meta["views"]] == ["west", "east"]
    assert gallery.get_rendering("example", "a", "east") == PNG
    assert not gallery.list_renderings(cand="b")
    with pytest.raises(HTTPException):
        gallery.get_rendering("example", "a", "../project")
    (old / "p10_east.png").unlink()
    (old / "p10_east.png").symlink_to(old / "p2_east.png")
    assert next(gallery.sets())[1]["east"] == old / "p2_east.png"
    with pytest.raises(HTTPException) as changed:
        gallery.get_rendering("example", "a", "east", meta["revision"])
    assert changed.value.status_code == 409
    (old / "p2_east.png").write_bytes(PNG[:-1])
    assert not gallery.list_renderings()[0]["views"]
    (project / "gallery.json").unlink()
    assert not gallery.list_renderings()


def test_only_render_new_saves_and_deduplicate(project, monkeypatch):
    archive(project, 1, complete("scene"))
    source = runner.ROOT / "work/workspace_a/shots/test.blend"
    source.touch()
    os.utime(source, (1, 1))
    with patch.object(gallery_job.threading, "Thread") as thread:
        assert gallery_job.render_now("example", "a")["message"] == "Already newest render"
        thread.assert_not_called()
        os.utime(source, (1900000000, 1900000000))
        monkeypatch.setattr(gallery_job, "_active", None)
        assert gallery_job.status("example", "a")["status"] == "newer"
        assert gallery_job.render_now("example", "a")["status"] == "rendering"
        assert gallery_job.render_now("example", "a")["status"] == "rendering"
        thread.assert_called_once()
    cache = gallery.cache_folder("example", "a")
    (cache / "job").mkdir(parents=True)
    for name in ("west", "east"):
        (cache / "job" / (name + ".png")).write_bytes(PNG)
    (cache / "latest.json").write_text(json.dumps({
        "id": "job", "source_ns": source.stat().st_mtime_ns, "finished": "2031-02-01T12:00:00+00:00"}))
    monkeypatch.setattr(gallery_job, "_active", None)
    assert gallery.list_renderings()[0]["kind"] == "live"
    assert gallery_job.render_now("example", "a")["status"] == "current"


def test_binary_rpc_and_mcp(project, monkeypatch, tmp_path):
    target = archive(project, 1, complete("scene"))
    image = PNG[:-12] + bytes(rpc.MAX_MESSAGE) + PNG[-12:]
    (target / "scene_west.png").write_bytes(image)
    monkeypatch.setattr(rpc, "SOCKET", str(tmp_path / "broker.sock"))
    with socketserver.ThreadingUnixStreamServer(rpc.SOCKET, broker.Request) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            def tool(tool_name, **args):
                return control_mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": tool_name, "arguments": args}})["result"]
            assert "west" in tool("list_renderings")["content"][0]["text"]
            content = tool("get_rendering", name="example", cand="a", view="west")["content"][0]
            assert content["type"] == "image" and content["mimeType"] == "image/png"
            assert base64.b64decode(content["data"]) == image
            assert tool("get_rendering", name="example", cand="a", view="secret")["isError"]
        finally:
            server.shutdown()
            thread.join()

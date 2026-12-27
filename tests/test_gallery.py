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


def test_stage_zero_plan_scoped_cached_and_shared(project):
    config = project / "gallery.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "floor_plan": True}))
    selected = project / "project.json"
    data = json.loads(selected.read_text())
    data["candidates"][0]["stage"] = 0
    selected.write_text(json.dumps(data))
    workspace = runner.ROOT / "work/workspace_a"
    archive(project, 1, complete("earlier"))
    (workspace / "shots/old.blend").touch()
    spec = workspace / "spec.json"
    spec.write_text(json.dumps({"plot": {"centre_m": [100, 200], "size_m": [100, 100]},
                               "ground_plan": {"volumes": [{"name": "Hall", "footprint": {
                                   "x_min": 85, "x_max": 115, "y_min": 170, "y_max": 230}}]}}))
    with patch.object(gallery_job.subprocess, "run", side_effect=AssertionError):
        assert gallery_job.status("example", "a")["status"] == "newer"
        proj = runner.load_project("example")
        gallery_job.completed_plan("example", proj, proj["candidates"][0])
        meta = gallery.list_renderings()[0]
        assert meta["views"] == [{"id": "plan", "label": "Ground plan"}]
        assert gallery.get_rendering("example", "a", "plan").startswith(gallery.PNG)
        spec.touch()
        assert gallery_job.render_now("example", "a")["revision"] == meta["revision"]
        spec.write_text(spec.read_text().replace("Hall", "Library"))
        assert gallery_job.status("example", "a")["status"] == "newer"
        assert gallery_job.render_now("example", "a")["revision"] != meta["revision"]
        spec.unlink()
        spec.symlink_to(selected)
        assert gallery_job.render_now("example", "a")["status"] == "no_snapshot"
    data["candidates"][0]["stage"] = 1
    selected.write_text(json.dumps(data))
    assert gallery.list_renderings()[0]["views"][0]["id"] == "west"


def test_plan_polygon_formats():
    from app.floor_plan import geometry
    plot = {"centre_m": [100, 200], "size_m": [100, 100]}
    points = [[-10, -5], [10, -5], [10, 5], [-10, 5], [-10, -5]]
    _, _, _, _, _, parts = geometry({"plot": plot, "footprint": {"volumes": [{"polygon_local_m": points}]}})
    assert parts[0][2] == 200 and parts[0][1][0] == (90, 195)
    basis = {"floor_plan": {"footprint_poly_m": parts[0][1]}}
    assert geometry({"plot": plot, "design_basis": basis})[-1][0][2] == 200


def test_direct_export_replaces_review_only_as_complete_set(project):
    from app.gallery_publish import publish
    archive(project, 1, complete("archived"))
    shots = runner.ROOT / "work/workspace_a/shots"
    source = shots / "direct.blend"
    source.write_bytes(b"saved scene")
    reference = project / "previous.blend"
    reference.write_bytes(b"old scene")
    images = {k: shots / f"direct_{k}.png" for k in ("east", "west")}
    for file in images.values():
        file.write_bytes(PNG)
    def save(**kwargs):
        return publish(project, "a", source, images, stage="stage2.txt", model="test", **kwargs)
    assert not save(review=reference)
    reference.write_bytes(source.read_bytes())
    assert save(review=reference)
    preview = gallery.list_renderings()[0]
    assert preview["kind"] == "preview"
    images["west"].write_bytes(PNG[:-1])
    assert not save()
    assert gallery.list_renderings()[0] == preview
    images["west"].write_bytes(PNG)
    assert save()
    meta = gallery.list_renderings()[0]
    assert (meta["stage"], meta["model"], meta["kind"]) == ("stage2.txt", "test", "export")
    assert not save(review=reference)
    assert gallery_job.status("example", "a")["status"] == "current"
    source.write_bytes(b"changed")
    os.utime(source, (1900000000, 1900000000))
    assert gallery_job.status("example", "a")["status"] == "newer"
    assert not save()
    assert gallery.list_renderings()[0] == meta


def test_plan_visible_until_first_complete_blender_set(project):
    config = project / "gallery.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "floor_plan": True}))
    root = gallery.cache_folder("example", "a")
    (root / "job").mkdir(parents=True)
    (root / "job/plan.png").write_bytes(PNG)
    (root / "plan.json").write_text(json.dumps({
        "id": "job", "stage": "stage0.txt", "finished": "2026-01-01T10:00:00+00:00"}))
    assert gallery.get_rendering("example", "a", "plan") == PNG
    assert gallery_job.status("example", "a")["status"] == "no_snapshot"
    (runner.ROOT / "work/workspace_a/shots/new.blend").touch()
    assert gallery_job.status("example", "a")["status"] == "newer"
    archive(project, 2, complete("first"))
    assert gallery.list_renderings()[0]["stage"] == "stage3.txt"


def test_manual_preview_mounts_project_base_with_previous(project, monkeypatch):
    from pathlib import Path

    (project / "tasks.json").write_text(json.dumps({
        "version": 1, "from_stage": 1,
        "before_agent": {"render_previous": True, "base_scene": "terrain.blend", "base_with_previous": True},
        "after_agent": {"render_export": True},
    }))
    script = project / "render"
    script.mkdir()
    (script / "render.py").touch()
    (script / "render.json").touch()
    area = runner.ROOT / "areas/example/plot_04"
    area.mkdir(parents=True)
    (area / "spec.json").touch()
    terrain = area.parent / "terrain.blend"
    terrain.write_bytes(b"BLENDER")
    monkeypatch.setattr(gallery_job, "area_path", lambda *args: area)
    source = runner.ROOT / "work/workspace_a/shots/test.blend"
    source.write_bytes(b"BLENDER")

    def render(argv, **kwargs):
        assert f"{terrain}:/instructions/base.blend:ro" in argv
        assert any(arg.endswith(":/instructions/previous.blend:ro") for arg in argv)
        folder = next(arg.split(":")[0] for arg in argv if arg.endswith(":/run/benchmark-preview:rw"))
        (Path(folder) / "west.png").write_bytes(PNG)

    monkeypatch.setattr(gallery_job.subprocess, "run", render)
    gallery_job.render(("example", "a"), {"image": "test"}, {"stage": 5},
                       {"views": ["west"]}, source, source.stat().st_mtime_ns)

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.candidate_render import prepare_render


VIEWS = ("lake", "entrance", "garden", "top")


def install_tasks(project):
    (project / "tasks.json").write_text(json.dumps({
        "version": 1, "from_stage": 1,
        "before_agent": {"render_previous": True},
        "agent": {"review_prompt": "review.txt", "attach_images": ["vibe", "pi"]},
        "after_agent": {"render_export": True},
    }))
    (project / "review.txt").write_text("Inspect these views:\n$REVIEW_IMAGES")
    (project / "render/render.json").write_text(json.dumps({"views": dict.fromkeys(VIEWS, {})}))


class CandidateRenderTest(unittest.TestCase):
    def test_only_opted_in_builds_render_a_fresh_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            args = ["-v", f"{root}:/workspace:rw", "-v", f"{root}/plot_09:/data:ro",
                    "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
                    "-v", f"{project}/stage1.txt:/instructions/stage1.txt:ro", "image"]
            self.assertIsNone(prepare_render(args, root, "project/plot_09"))
            (project / "render").mkdir()
            (project / "render/render.py").touch()
            self.assertIsNone(prepare_render(args, root, "project/plot_09"))
            install_tasks(project)
            (project / "env.json").write_text('{"EXPORT":"/workspace/custom"}')
            self.assertIsNone(prepare_render([a.replace("stage1", "stage0") for a in args], root, "project/plot_09"))
            (root / "custom").mkdir()
            (root / "custom/map.blend").touch()
            job = prepare_render(args, root, "project/plot_09")
            self.assertEqual(args[-1], "image")
            self.assertIn(f"{project}/render/render.py:/instructions/render.py:ro", args)
            with self.assertRaises(RuntimeError):
                job.run("podman", "test")
            (root / "custom/new.blend").touch()
            (root / "custom/new.blend1").touch()
            with patch("app.candidate_render.subprocess.run") as run:
                run.return_value.returncode = 1
                self.assertEqual(job.run("podman", "test"), 1)
                self.assertEqual(run.call_args.args[0][-2:], ["/workspace/custom/new.blend", "plot_09"])

    def test_published_review_is_read_only_and_separate_from_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            (project / "render").mkdir(parents=True)
            for name in ("render.py", "render.json"):
                (project / "render" / name).touch()
            install_tasks(project)
            args = ["-v", f"{root}:/workspace:rw", "-v", f"{root}/plot_09:/data:ro",
                    "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
                    "-v", f"{project}/stage1.txt:/instructions/stage1.txt:ro", "image"]
            for index in range(3):
                run = project / "candidates/plot_09/runs" / str(index)
                folder = run / "files/exports"
                folder.mkdir(parents=True)
                (run / "run.json").write_text(json.dumps({
                    "project": "project", "candidate": "plot_09", "finished": str(index)}))
                (folder / "old.blend").touch()
                if index != 2:
                    (folder / "old_audit.json").touch()
            (root / "exports").mkdir()
            (root / "exports/unpublished.blend").touch()
            # A different candidate can share the plot but must not see its builds.
            sibling = prepare_render(args.copy(), root, "project/other")
            self.assertIsNone(sibling.review)
            argv = ["python3", "/usr/local/lib/benchmark-vibe-stage.py", "id", "alias", "high", "build"]
            job = prepare_render(args, root, "project/plot_09", argv)
            self.assertEqual(argv[-1], "--review")
            self.assertIn("build\n\nInspect these views:\n@/review/lake.png", argv[-2])
            self.assertEqual(argv[-2].count("@/review/"), 4)
            source = project / "candidates/plot_09/runs/1/files/exports"
            self.assertIn(f"{source}/old.blend:/instructions/previous.blend:ro", args)
            self.assertIn(f"{source}/old_audit.json:/instructions/previous_audit.json:ro", args)
            self.assertIn(f"{root}/review:/review:ro", args)
            with patch("app.candidate_render.subprocess.run") as run:
                run.return_value.returncode = 1
                self.assertEqual(job.preview("podman", "test"), 1)
                run.return_value.returncode = 0
                with self.assertRaises(RuntimeError):
                    job.preview("podman", "test")
                for name in ("lake", "entrance", "garden", "top"):
                    (root / "preview" / (name + ".png")).write_bytes(b"image")
                self.assertEqual(job.preview("podman", "test"), 0)
                self.assertEqual(run.call_args.args[0][-3:], ["/instructions/previous.blend", "plot_09", "--preview"])
            self.assertEqual(len(list(job.review.glob("*.png"))), 4)
            self.assertEqual(list((root / "preview").iterdir()), [])
            self.assertEqual(list((root / "exports").glob("*.png")), [])

    def test_agent_between_renders_and_cleanup_on_failure(self):
        from app import candidate_job
        import io
        from unittest.mock import Mock
        for agent in ("pi", "vibe"):
            for preview_code, agent_code in ((0, 0), (1, 0), (0, 1)):
                with self.subTest(agent=agent, preview=preview_code, exit=agent_code), tempfile.TemporaryDirectory() as tmp:
                    events = []
                    plan = ["test", "owner", "digest", [], [agent, "prompt"]]
                    render = Mock()
                    render.preview.side_effect = lambda *_: events.append("preview") or preview_code
                    render.run.side_effect = lambda *_: events.append("export") or 0
                    def execute(cmd, **kwargs):
                        events.append("cleanup" if cmd[1] == "rm" else cmd[-2])
                        return Mock(returncode=0 if cmd[1] == "rm" else agent_code)
                    (Path(tmp) / "container.id").write_text("candidate")
                    with patch.dict("os.environ", RUNTIME_DIRECTORY=tmp), \
                            patch("sys.argv", ["job", "podman"]), patch("sys.stdin", io.StringIO(json.dumps(plan))), \
                            patch.object(candidate_job, "prepare_render", return_value=render), \
                            patch.object(candidate_job, "ensure_runner"), patch("subprocess.run", side_effect=execute):
                        self.assertEqual(candidate_job.main(), preview_code or agent_code)
                    expected = ["preview"]
                    if not preview_code:
                        expected.append(agent)
                        if not agent_code:
                            expected.append("export")
                    self.assertEqual(events, expected + ["cleanup"])

    def test_native_pi_image_arguments_follow_the_selected_model_and_tier(self):
        from app.candidate_render import configure_pi_vision
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "shared.json"
            catalog.write_text(json.dumps({"providers": {"gateway": {"models": [
                {"id": "mixed"}, {"id": "text", "input": ["text"]},
                {"id": "vision", "input": ["text", "image"]},
            ]}}}))
            config = {"attach_images": ["pi"], "pi_vision_tiers": {"gateway": {"mixed": ["medium", "high"], "text": ["high"]}}}
            for model, tier, expected in (("mixed", "low", False), ("mixed", "high", True),
                                          ("mixed", "medium", True), ("vision", "low", True),
                                          ("text", "high", False)):
                with self.subTest(model=model, tier=tier):
                    runtime = root / f"{model}-{tier}"
                    runtime.mkdir()
                    args = ["-v", f"{catalog}:/home/builder/.pi/agent/models.json:ro"]
                    argv = ["pi", "--provider", "gateway", "--model", model, "--thinking", tier, "--print", "prompt"]
                    configure_pi_vision(args, argv, runtime, config, VIEWS)
                    self.assertEqual(argv[-1], "prompt")
                    images = [arg for arg in argv if arg.startswith("@")]
                    self.assertEqual(len(images), 4 if expected else 0)
                    if model == "mixed" and expected:
                        local = runtime / "models.json"
                        self.assertEqual(local.stat().st_mode & 0o777, 0o600)
                        self.assertIn(f"{local}:/home/builder/.pi/agent/models.json:ro", args)
                        self.assertEqual(json.loads(local.read_text())["providers"]["gateway"]["models"][0]["input"],
                                         ["text", "image"])
                    self.assertEqual(json.loads(catalog.read_text())["providers"]["gateway"]["models"][0],
                                     {"id": "mixed"})

    def test_project_controls_stage_views_and_each_render_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "custom_project"
            (project / "render").mkdir(parents=True)
            (project / "render/render.py").touch()
            install_tasks(project)
            settings = json.loads((project / "tasks.json").read_text())
            settings["from_stage"] = 4
            settings["before_agent"]["render_previous"] = False
            (project / "tasks.json").write_text(json.dumps(settings))
            (project / "render/render.json").write_text('{"views":{"front":{},"roof":{}}}')
            args = ["-v", f"{root}:/workspace:rw", "-v", f"{root}/unit:/data:ro",
                    "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
                    "-v", f"{project}/stage4.txt:/instructions/stage4.txt:ro", "image"]
            self.assertIsNone(prepare_render([a.replace("stage4", "stage3") for a in args], root, "custom_project/c1"))
            job = prepare_render(args.copy(), root, "custom_project/c1")
            self.assertEqual(job.views, ("front", "roof"))
            self.assertIsNone(job.review)
            self.assertTrue(job.render_export)
            settings["after_agent"]["render_export"] = False
            (project / "tasks.json").write_text(json.dumps(settings))
            self.assertIsNone(prepare_render(args.copy(), root, "custom_project/c1"))
            settings["before_agent"]["render_previous"] = True
            (project / "tasks.json").write_text(json.dumps(settings))
            self.assertFalse(prepare_render(args, root, "custom_project/c1").render_export)


def test_first_build_input_and_delivery(tmp_path):
    import pytest
    from app.candidate_render import DeliveryError

    project = tmp_path / "project"
    (project / "render").mkdir(parents=True)
    (project / "render/render.py").touch()
    install_tasks(project)
    tasks = json.loads((project / "tasks.json").read_text())
    tasks["before_agent"]["base_scene"] = "terrain.blend"
    tasks["after_agent"]["require_delivery"] = True
    (project / "tasks.json").write_text(json.dumps(tasks))
    area = tmp_path / "areas/project/plot_09"
    area.mkdir(parents=True)
    args = ["-v", f"{tmp_path}:/workspace:rw", "-v", f"{area}:/data:ro",
            "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
            "-v", f"{project}/stage1.txt:/instructions/stage1.txt:ro", "image"]
    assert prepare_render([v.replace("stage1", "stage0") for v in args], tmp_path, "project/plot_09") is None
    with pytest.raises(ValueError, match="base scene"):
        prepare_render(args.copy(), tmp_path, "project/plot_09")
    base = area.parent / "terrain.blend"
    base.write_bytes(b"BLENDER")
    export = tmp_path / "exports"
    export.mkdir()
    stale = export / "stage01_2026.12.1_old.blend"
    stale.write_bytes(b"BLENDER")
    job = prepare_render(args, tmp_path, "project/plot_09")
    assert f"{base}:/instructions/base.blend:ro" in args
    stale.touch()
    with pytest.raises(DeliveryError, match="Missing delivery"):
        job.check_delivery()
    (export / "stage01_2026.12_3_house.blend").write_bytes(b"BLENDER")
    with pytest.raises(DeliveryError, match="Invalid delivery filename"):
        job.check_delivery()
    stem = "stage01_2026.12.2_house"
    scene = export / (stem + ".blend")
    scene.write_bytes(b"BLENDER")
    script = export / (stem + "_build.py")
    script.symlink_to(base)
    with pytest.raises(DeliveryError, match="_build.py"):
        job.check_delivery()
    script.unlink()
    script.write_text("import bpy")
    report = export / (stem + "_audit.json")
    report.write_text("invalid")
    with pytest.raises(DeliveryError, match="audit"):
        job.check_delivery()
    report.write_text('{"instances": 10}')
    assert job.check_delivery() == scene.name


def test_previous_build_can_use_separate_read_only_base(tmp_path):
    import pytest
    from app.candidate_render import DeliveryError

    project = tmp_path / "project"
    (project / "render").mkdir(parents=True)
    (project / "render/render.py").touch()
    install_tasks(project)
    path = project / "tasks.json"
    tasks = json.loads(path.read_text())
    area = tmp_path / "areas/project/plot_09"
    area.mkdir(parents=True)
    base = area.parent / "terrain.blend"
    run = project / "candidates/plot_09/runs/1"
    files = run / "files/exports"
    files.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({
        "project": "project", "candidate": "plot_09", "finished": "1"}))
    (files / "old.blend").touch()
    (files / "old_audit.json").touch()
    args = ["-v", f"{tmp_path}:/workspace:rw", "-v", f"{area}:/data:ro",
            "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
            "-v", f"{project}/stage1.txt:/instructions/stage1.txt:ro", "image"]

    def prepare():
        path.write_text(json.dumps(tasks))
        mounts = args.copy()
        with tempfile.TemporaryDirectory(dir=tmp_path) as runtime:
            job = prepare_render(mounts, Path(runtime), "project/plot_09")
        return job, mounts

    before = tasks["before_agent"]
    before["load_scene"] = True
    before["base_with_previous"] = True
    with pytest.raises(ValueError, match="requires a base scene"):
        prepare()
    before["base_scene"] = "terrain.blend"
    before["base_with_previous"] = False
    assert not any("/instructions/base.blend" in arg for arg in prepare()[1])
    before["base_with_previous"] = True
    with pytest.raises(ValueError, match="base scene"):
        prepare()
    base.write_bytes(b"BLENDER")
    job, mounts = prepare()
    assert f"{base}:/instructions/base.blend:ro" in mounts
    assert f"{files}/old.blend:/instructions/previous.blend:ro" in mounts
    with patch("app.candidate_render.subprocess.run") as run:
        run.return_value.returncode = 1
        with pytest.raises(DeliveryError) as error:
            job.open_scene("podman", "test")
        assert error.value.phase == "Load scene"
        assert b"/instructions/previous.blend" in run.call_args.kwargs["input"]


    before["prepare_previous"] = True
    (files / "old.blend").write_bytes(b"archived")
    path.write_text(json.dumps(tasks))
    job = prepare_render(args, tmp_path, "project/plot_09")
    assert f"{tmp_path}/previous.blend:/instructions/previous.blend:ro" in args
    assert job.agent_input.read_bytes() == b"archived"
    inode = job.agent_input.stat().st_ino
    with patch("app.candidate_render.subprocess.run") as preview, patch("app.candidate_render.publish_pass"):
        preview.return_value.returncode = 0
        with pytest.raises(DeliveryError, match="Missing prepared scene"):
            job.preview("podman", "test")
        args = preview.call_args.args[0]
        assert args[args.index("--") + 1:] == ["/instructions/previous.blend", "plot_09", "--preview"]
        assert (tmp_path / "preview/prepare-input").is_dir()
        for name in VIEWS:
            (tmp_path / "preview" / (name + ".png")).write_bytes(b"image")
        (tmp_path / "preview/prepare-input/prepared.blend").write_bytes(b"clean")
        assert job.preview("podman", "test") == 0
    assert job.agent_input.stat().st_ino == inode
    assert job.agent_input.read_bytes() == b"clean"
    assert (files / "old.blend").read_bytes() == b"archived"


def test_delivery_stem_reserves_legacy_and_partial_passes():
    from app.candidate_render import next_delivery_stem
    assert next_delivery_stem('stage1.txt', '2026.12', [
        'stage01_2026.12.1_old.blend', 'stage01_2026.12_3_house_build.py',
        'stage02_2026.12.9_other.blend', 'stage01_2026.11.8_other.blend',
    ]) == 'stage01_2026.12.4_build'


def test_progress_only_skips_render_and_cleans_up(tmp_path, monkeypatch):
    from app import candidate_job
    from app.candidate_render import DeliveryError, RenderPass
    from unittest.mock import Mock
    import pytest

    monkeypatch.setenv("RUNTIME_DIRECTORY", str(tmp_path))
    (tmp_path / "container.id").write_text("candidate")
    (tmp_path / "PROGRESS.md").write_text("No geometry")
    render = RenderPass("plot_05", Path("/workspace/exports"), tmp_path, {}, VIEWS, True,
                        "project/plot_05", "stage1.txt", "model", require_delivery=True)
    monkeypatch.setattr(candidate_job, "prepare_render", lambda *args: render)
    monkeypatch.setattr(candidate_job, "ensure_runner", Mock())
    process = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(candidate_job.subprocess, "run", process)
    for agent in ("pi", "vibe"):
        process.reset_mock()
        with pytest.raises(DeliveryError, match="Missing delivery"):
            candidate_job.execute("podman", ["test", "owner", "digest", [], [agent, "prompt"]], False, None)
        assert [call.args[0][1] for call in process.call_args_list] == ["exec", "rm"]


def test_stage_isolation_uses_the_mounted_stage_without_changing_shared_files(tmp_path):
    project = tmp_path / "private"
    (project / "render").mkdir(parents=True)
    (project / "render/render.py").touch()
    install_tasks(project)
    tasks = json.loads((project / "tasks.json").read_text())
    tasks["before_agent"]["isolate_stage"] = True
    (project / "tasks.json").write_text(json.dumps(tasks))
    area = tmp_path / "areas/private/plot_06"
    work = tmp_path / "workspace"
    older = work / "area/plot_06"
    original = '{"next_open_level":0,"levels":[{"level":0,"status":"open"}]}'
    for folder in (area, work, older):
        folder.mkdir(parents=True)
        (folder / "passfile.json").write_text(original)
        (folder / "init.txt").write_text("Old instructions")
    (area / "prompt.txt").write_text("Plan only")
    (area / "INFRAPROMPT.txt").write_text("Old infrastructure")
    (area / "spec.json").write_text("{}")
    views = []
    for level in (0, 1, 4):
        runtime = tmp_path / str(level)
        runtime.mkdir()
        args = ["-v", f"{work}:/workspace:rw", "-v", f"{area}:/data:ro",
                "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
                "-v", f"{project}/stage{level}.txt:/instructions/stage{level}.txt:ro", "image"]
        job = prepare_render(args, runtime, "private/plot_06")
        if level == 0:
            assert job is None and not (runtime / "passfile.json").exists()
            assert not any("passfile.json:" in a for a in args)
            continue
        view = runtime / "passfile.json"
        views.append(view)
        assert args[-1] == "image" and f"BENCHMARK_STAGE={level}" in args
        for dest in ("/data", "/workspace", "/workspace/area/plot_06"):
            assert f"{view}:{dest}/passfile.json:ro" in args
            assert f"/dev/null:{dest}/init.txt:ro" in args
        assert "/dev/null:/data/prompt.txt:ro" in args
        assert "/dev/null:/data/INFRAPROMPT.txt:ro" in args
        assert not any("spec.json:" in a for a in args)
        assert json.loads(view.read_text())["instructions"] == f"/instructions/stage{level}.txt"
    assert [json.loads(v.read_text())["next_open_level"] for v in views] == [1, 4]
    for folder in (area, work, older):
        assert (folder / "passfile.json").read_text() == original

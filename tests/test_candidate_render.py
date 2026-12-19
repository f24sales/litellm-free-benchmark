from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.candidate_render import prepare_render


class CandidateRenderTest(unittest.TestCase):
    def test_only_opted_in_builds_render_a_fresh_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            args = ["-v", f"{root}:/workspace:rw", "-v", f"{root}/plot_09:/data:ro",
                    "-v", f"{project}/infra.txt:/instructions/infra.txt:ro",
                    "-v", f"{project}/stage1.txt:/instructions/stage1.txt:ro", "image"]
            self.assertIsNone(prepare_render(args))
            (project / "render").mkdir()
            (project / "render/render.py").touch()
            (project / "render/render.json").touch()
            (project / "env.json").write_text('{"EXPORT":"/workspace/custom"}')
            self.assertIsNone(prepare_render([a.replace("stage1", "stage0") for a in args]))
            (root / "custom").mkdir()
            (root / "custom/map.blend").touch()
            job = prepare_render(args)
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

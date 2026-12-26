import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import candidate_runner as runner, live_activity


class CandidateSessionTests(unittest.TestCase):
    def test_resume_and_report_only_current_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "work/plot"
            workspace.mkdir(parents=True)
            (workspace / "passfile.json").write_text('{"next_open_level":1}')
            (workspace / "stage1.txt").write_text("current task")
            profile = root / "profile"
            old = profile / "sessions/--workspace--"
            old.mkdir(parents=True)
            old_session = old / "original.jsonl"
            old_session.write_text('{"timestamp":"2026-01-01T00:00:00Z","message":{"role":"user"}}\n')
            models = profile / "models.json"
            models.write_text('{"providers":{"example":{"models":[{"id":"test"}]}}}')
            settings = root / "custom/demo"
            settings.mkdir(parents=True)
            (settings / "podman.json").write_text(json.dumps({"plot": {
                "models": str(models), "workspace": str(workspace), "name": "container",
                "options": ["-v", f"{profile}:/home/builder/.pi/agent:rw"]}}))
            env = root / "pi-env/plot.env"
            env.parent.mkdir()
            env.write_text("PI_PROVIDER_ALIAS=example")
            env.chmod(0o600)
            c = dict(name="plot", plot="plot", model="test", workspace=str(workspace), session_volume="demo_plot")
            project = dict(name="demo", roots={"workspace": str(workspace.parent)},
                           exec_command='pi "%stage_txt%"', image="local")
            area = root / "data/areas/demo/plot"
            area.mkdir(parents=True)
            _, _, _, args, argv, _ = runner.prepare(root, project, c)
            self.assertNotIn("--extension", argv)
            project["image_preprocessing"] = {"min_pixels": 512, "resampling": "nearest"}
            enabled = runner.prepare(root, project, c)
            self.assertIn("BENCHMARK_MIN_IMAGE_PIXELS=512", enabled[3])
            self.assertIn("/usr/local/lib/benchmark-images/images.mjs", enabled[4])
            self.assertIn("/instructions/stage1.txt", argv[-1])
            self.assertNotIn("current task", argv[-1])
            self.assertIn(f"{workspace}/stage1.txt:/instructions/stage1.txt:ro", args)
            scheme_prompt = runner.prepare(root, project, c, scheme=True)[4][-1]
            self.assertEqual(scheme_prompt, argv[-1] + "\n\n" + runner.SCHEME_PROMPT)
            self.assertIn(f"{area}:/data:ro", args)
            self.assertIn(f"{workspace}:/workspace:rw", args)
            self.assertIn("demo_plot:/home/builder/.pi:nocopy", args)
            self.assertIn("--continue", argv)
            self.assertEqual(argv[argv.index("--name")+1], "default")
            guides = root / "data/projects/demo"
            guides.mkdir(parents=True)
            template = "Read $PATH/infra.txt and $PATH/mcprep_skill.txt, then $PATH/$STAGE. Save to $EXPORT."
            (guides / "prompt.txt").write_text(template)
            for filename in ("infra.txt", "mcprep_skill.txt"):
                (guides / filename).write_text("Private guide")
            plan = runner.prepare(root, project, c)
            self.assertIn("/instructions/stage1.txt", plan[4][-1])
            self.assertIn("/workspace/exports", plan[4][-1])
            for filename in ("infra.txt", "mcprep_skill.txt"):
                self.assertIn(f"{guides / filename}:/instructions/{filename}:ro", plan[3])
            variables = dict(runner.project_prompt.DEFAULT_ENV, EXPORT="$WORKSPACE/$OUTPUT", OUTPUT="artifacts")
            env_revision = runner.project_prompt.revision(runner.project_prompt.env_text(runner.project_prompt.DEFAULT_ENV))
            runner.project_prompt.save_env(guides, variables, env_revision)
            self.assertIn("/workspace/artifacts", runner.prepare(root, project, c)[4][-1])
            for bad in ("$MISSING", "$EXPORT"):
                with self.assertRaises(runner.HTTPException):
                    runner.project_prompt.render(template, "stage1.txt", dict(variables, OUTPUT=bad))
            revision = runner.project_prompt.revision(template)
            runner.project_prompt.save(guides, template + " Updated.", revision)
            self.assertTrue(runner.prepare(root, project, c)[4][-1].endswith("Updated."))
            with self.assertRaises(runner.HTTPException) as conflict:
                runner.project_prompt.save(guides, template, revision)
            self.assertEqual(conflict.exception.status_code, 409)
            models.write_text('{"providers":{"example":{"models":[{"id":"test"},{"id":"other"}]}}}')
            c.update(stage_model={"1": "other"}, stage_thinking={"1": "high"}, stage_platform={"1": "pi"})
            _, _, _, args, argv, _ = runner.prepare(root, project, c)
            self.assertIn("PI_MODEL=other", args)
            self.assertEqual(argv[argv.index("--model") + 1], "other")
            self.assertEqual(argv[argv.index("--thinking") + 1], "high")
            directory = root / "data/pi-sessions/demo_plot"
            options = {"type":"none", "o":"bind", "device":str(directory)}
            with patch.object(runner.subprocess, "run"), patch.object(runner.subprocess, "check_output",
                    return_value=json.dumps([{"Options":options}])):
                runner.initialize_session(root, project, c, "podman")
                new = directory / "sessions/original.jsonl"
                self.assertEqual(new.read_bytes(), old_session.read_bytes())
                with new.open("a") as out:
                    out.write('{"timestamp":"2026-02-01T12:00:01Z","message":{"role":"user"}}\n')
                runner.initialize_session(root, project, c, "podman")
                with patch.object(live_activity, "ROOT", root):
                    a = live_activity.Activity()
                    path = live_activity.session_for(dict(project="demo", candidate="plot", stage="stage1.txt"),
                                                     datetime(2026, 2, 1, tzinfo=timezone.utc), a)
                    self.assertEqual(path, new)
                    self.assertEqual(a.offset, new.stat().st_size)

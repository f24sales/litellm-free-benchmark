from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import loops


class LoopTests(unittest.TestCase):
    def exercise(self, exit_code):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            ws.mkdir()
            (ws / "existing").write_text("baseline")
            repo, remote = root / "private", root / "remote.git"
            def git(*args):
                return subprocess.check_output(["git", *map(str, args)], stderr=subprocess.PIPE)
            git("init", "--bare", "-b", "main", remote)
            git("init", "-b", "main", repo)
            git("-C", repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                "commit", "--allow-empty", "-m", "Initial")
            git("-C", repo, "remote", "add", "origin", remote)
            release = threading.Event()
            entered = threading.Event()
            project = {"name":"demo", "roots":{"workspace":str(root)}, "candidates":[
                {"name":"a", "model":"sample", "workspace":str(ws)}]}
            class Process:
                def wait(self):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("Test timed out")
                    (ws/"new.py").write_text("example")
                    (ws/".env").write_text("test-only")
                    return exit_code
            with patch.object(loops, "_state_file", root / "state.json"), \
                 patch.object(loops.runner, "load_project", return_value=project), \
                 patch.object(loops.results, "private_repo", return_value=repo), \
                 patch.object(loops.runner, "start_candidate", return_value=(
                    {"stage":"stage1.txt","started":loops.now(),"log":"demo.log"}, Process())):
                with self.assertRaises(HTTPException): loops.start(1, [])
                initial = loops.start(1, ["demo"])
                self.assertEqual(initial["total"], 1)
                self.assertTrue(entered.wait(5))
                self.assertEqual(loops.status()["phase"], "Running Pi")
                with self.assertRaises(HTTPException): loops.start(1, ["demo"])
                release.set()
                for _ in range(500):
                    if not loops._active: break
                    time.sleep(.01)
                state = loops.status()
                if exit_code:
                    self.assertEqual(state["status"], "failed")
                    self.assertEqual(state["completed"], 0)
                    self.assertIn(str(exit_code), state["detail"])
                else:
                    self.assertEqual(state["status"], "succeeded", state)
                    self.assertEqual(state["completed"], 1)
                    self.assertEqual(state["recent"][0]["files"], 1)
                    files = git("--git-dir", remote, "ls-tree", "-r", "--name-only", "main").decode().splitlines()
                    self.assertEqual(sorted(p.split("/")[-1] for p in files), ["new.py", "run.json"])

    def test_completed_run_publishes_only_output(self):
        self.exercise(0)

    def test_failure_is_visible_without_push(self):
        self.exercise(7)

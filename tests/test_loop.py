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
    def test_selected_plot_is_the_only_candidate_in_each_round(self):
        project = {"candidates": [{"name": "plot_01"}, {"name": "plot_02"}]}
        with patch.object(loops.runner, "load_project", return_value=project), \
             patch.object(loops, "_save"), patch.object(loops, "_active", False), \
             patch.object(loops.threading, "Thread") as thread:
            state = loops.start(3, ["plots"], candidates={"plots": ["plot_02"]})
            self.assertEqual(state["total"], 3)
            queue = thread.call_args.kwargs["args"][1]
            self.assertEqual(queue, [("plots", "plot_02")])

    def test_unassigned_stage_cannot_queue(self):
        candidate = {"name": "plot_07", "stage": 0, "model": ""}
        project = {"candidates": [candidate]}
        with patch.object(loops.runner, "load_project", return_value=project), \
             patch.object(loops, "_save"), patch.object(loops, "_active", False), \
             patch.object(loops.threading, "Thread") as thread:
            with self.assertRaises(HTTPException) as error:
                loops.start(1, ["project"])
            self.assertEqual(error.exception.status_code, 409)
            thread.assert_not_called()
            candidate["stage_model"] = {"0": "solar"}
            self.assertEqual(loops.start(1, ["project"])["total"], 1)
            with self.assertRaises(HTTPException):
                loops.require_model(candidate, 1)

    def test_cancel_candidate(self):
        self.exercise(143, 'candidate')

    def test_cancel_loop(self):
        self.exercise(143, 'loop')

    def exercise(self, exit_code, cancel=None):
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
            git("-C", repo, "push", "origin", "main")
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
                with patch.object(loops.runner, "configure_candidate") as configure:
                    loops.settings("demo", "a", 1)
                    configure.assert_called_once_with("demo", "a", 1, False)
                with self.assertRaises(HTTPException): loops.settings("demo", "a", reset=True)
                self.assertIs(loops.runner.start_candidate.call_args.kwargs["project_snapshot"], project)
                if cancel:
                    with patch.object(loops.runner, 'stop_candidate') as stop:
                        with self.assertRaises(HTTPException):
                            loops.cancel(initial['id'], 'candidate', '/api/logs/stale.log')
                        loops.cancel(initial['id'], cancel, '/api/logs/demo.log')
                        stop.assert_called_once_with('a', 'demo.log')
                if not cancel and not exit_code:
                    other = root / "editor"
                    git("clone", remote, other)
                    (other / "stage.txt").write_text("New stage prompt")
                    git("-C", other, "add", "stage.txt")
                    git("-C", other, "-c", "user.name=Editor", "-c", "user.email=editor@test.invalid",
                        "commit", "-m", "Update the prompt while the agent is running")
                    git("-C", other, "push", "origin", "main")
                    (repo / "local-settings").write_text("operator settings")
                    git("-C", repo, "add", "local-settings")
                release.set()
                for _ in range(500):
                    if not loops._active: break
                    time.sleep(.01)
                state = loops.status()
                if cancel:
                    self.assertEqual(state['status'], 'cancelled' if cancel == 'loop' else 'finished_with_skips')
                    self.assertEqual(state['completed'], 0)
                    self.assertFalse(state['recent'])
                elif exit_code:
                    self.assertEqual(state["status"], "failed")
                    self.assertEqual(state["completed"], 0)
                    self.assertIn(str(exit_code), state["detail"])
                else:
                    self.assertEqual(state["status"], "succeeded", state)
                    self.assertEqual(state["completed"], 1)
                    self.assertEqual(state["recent"][0]["files"], 1)
                    files = git("--git-dir", remote, "ls-tree", "-r", "--name-only", "main").decode().splitlines()
                    self.assertEqual(sorted(p.split("/")[-1] for p in files), ["new.py", "run.json", "stage.txt"])
                    self.assertEqual(git("-C", repo, "diff", "--cached", "--name-only").strip(), b"local-settings")

    def test_completed_run_publishes_only_output(self):
        self.exercise(0)

    def test_failure_is_visible_without_push(self):
        self.exercise(7)

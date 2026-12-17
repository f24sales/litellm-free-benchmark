from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import runner


class RunLogTests(unittest.TestCase):
    def test_log_discovery_and_public_boundary(self):
        with TemporaryDirectory() as tmp, patch.object(runner, "DATA", Path(tmp)), patch.object(
            runner, "list_projects", return_value=[{"candidates": [{"name": "palace"}]}]
        ):
            self.assertEqual(runner.run_log("palace")["lines"], [])
            folder = Path(tmp) / "logs"
            folder.mkdir()
            log = folder / "palace-20261217T075820Z.log"
            log.write_text('private output\n429 "Upstream rejected request"\n')
            log.with_suffix(".event").write_text("started\nfinished\n")
            for key in (None, "palace", log.name, log.with_suffix(".event").name):
                self.assertEqual(runner.run_log(key)["lines"], ["started", "finished"])
            self.assertIn("429", runner.model_error(log))
            with self.assertRaises(HTTPException):
                runner.run_log("../elsewhere.log")

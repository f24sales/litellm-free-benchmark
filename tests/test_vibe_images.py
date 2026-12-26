"""Verify the Vibe adapter boundary without loading a real account or model."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import types
import unittest
from unittest.mock import patch


class VibeImageTests(unittest.TestCase):
    def test_outgoing_content_only(self):
        names = ["mistralai_vibe_local_harness", "vibe", "adapters", "generic"]
        modules = {".".join(names[:i]): types.ModuleType(names[i - 1]) for i in range(1, 5)}
        generic = types.SimpleNamespace(to_data_uri=lambda value: value)
        mistral = types.SimpleNamespace(_content=lambda value: [{"type": "image_url", "image_url": {"url": value}}])
        modules[".".join(names)]._image = generic
        modules[".".join(names[:-1])].mistral = mistral
        script = Path(__file__).parents[1] / "app/image_preprocessing/sitecustomize.py"
        with patch.dict(sys.modules, modules), patch.object(sys, "argv", ["vibe"]), \
                patch.dict(os.environ, BENCHMARK_MIN_IMAGE_PIXELS="512"), \
                patch.object(subprocess, "run", return_value=types.SimpleNamespace(stdout="scaled")) as adapter:
            runpy.run_path(str(script))["install"]()
            uri = "data:image/jpeg;base64,YQ=="
            self.assertEqual(generic.to_data_uri(uri), "data:image/png;base64,scaled")
            self.assertEqual(mistral._content(uri)[0]["image_url"]["url"], "data:image/png;base64,scaled")
            self.assertEqual(generic.to_data_uri("https://example.test/a.png"), "https://example.test/a.png")
            self.assertEqual(adapter.call_count, 2)

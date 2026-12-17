import json
from pathlib import Path
import tempfile
import unittest

from app.live_activity import Activity, command_label


class ActivityTests(unittest.TestCase):
    def test_partial_record_and_private_fields(self):
        stamp = "2026-12-17T09:30:00Z"
        requested = {"timestamp": stamp, "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "private text"},
            {"type": "toolCall", "id": "test", "name": "bash",
             "arguments": {"command": "ls -la /workspace/ | head -50"}}]}}
        done = {"timestamp": stamp, "message": {"role": "toolResult", "toolCallId": "test",
                                              "content": "private result", "isError": True}}
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / "session.jsonl"
            session.write_text(json.dumps(requested) + "\n" + json.dumps(done))
            activity = Activity()
            activity.read_new(session)
            self.assertEqual(len(activity.events), 1)
            with session.open("a") as out:
                out.write("\n")
            activity.read_new(session)
            activity.read_new(session)
            self.assertEqual([e["status"] for e in activity.events], ["requested", "failed"])
            self.assertEqual(activity.events[-1]["action"], "ls -la /workspace/ | head -50")
            self.assertNotIn("private", json.dumps(list(activity.events)))

    def test_shell_literals_are_left_out(self):
        self.assertEqual(command_label("blender --version"), "blender --version")
        self.assertEqual(command_label("cat /workspace/credentials.json"), "cat …")
        self.assertEqual(command_label("curl -H 'Authorization: secret'"), "Shell command")

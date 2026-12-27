import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from app import runner, live_activity as live


class Controls(unittest.TestCase):
    def test_settings_and_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'stages').mkdir()
            for i in (1, 3):
                (root / f'stages/stage{i}.txt').write_text('test')
            project = dict(name='demo', stages_dir='stages', roots=dict(workspace=tmp),
                           candidates=[dict(name='a', stage=1, stage_platform={'3':'pi'}, session_volume='demo_a')])
            (root / 'demo.json').write_text(json.dumps(project))
            with patch.object(runner, 'ROOT', root), patch.object(runner, 'PROJECTS', root):
                with self.assertRaises(HTTPException):
                    runner.configure_candidate('demo', 'a', 2)
                result = runner.configure_candidate('demo', 'a', 3)
                self.assertEqual(result['candidates'][0]['stage'], 3)
                self.assertEqual(result['stages'], [1, 3])
                folder = root / 'data/pi-sessions/demo_a/sessions'
                folder.mkdir(parents=True)
                session = folder / 'default.jsonl'
                started = datetime.now(timezone.utc)
                session.write_text(''.join(json.dumps(dict(timestamp=t, message=dict(role='user'))) + '\n'
                                           for t in ('2020-01-01T00:00:00Z', started.isoformat())))
                activity = live.Activity()
                with patch.object(live, 'ROOT', root):
                    state = dict(project='demo', candidate='a', stage='stage3.txt')
                    self.assertEqual(live.session_for(state, started, activity), session)
                    self.assertEqual(activity.offset, session.stat().st_size)
                runner.configure_candidate('demo', 'a', reset=True)
                self.assertFalse(session.exists())
                self.assertTrue((folder / '.reset').exists())

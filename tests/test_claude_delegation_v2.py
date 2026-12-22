"""Claude plugins: safe, explicit-model, mocked provider contract tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ("claude-headless", "claude-bg")


def plugin(slug):
    return ROOT / "plugins" / f"dlg-{slug}"


def script(slug):
    return plugin(slug) / "skills" / slug / "scripts" / f"dlg_{slug.replace('-', '_')}.py"


def run_python(slug, code):
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=script(slug).parent, text=True, capture_output=True, check=True,
    )


class ClaudeDelegationV2(unittest.TestCase):
    def test_standalone_plugin_identity_and_version(self):
        for slug in SKILLS:
            p = plugin(slug)
            self.assertEqual([d.name for d in (p / "skills").iterdir()], [slug])
            self.assertTrue((p / "skills" / slug / "SKILL.md").is_file())
            for manifest in ("plugin.json", ".codex-plugin/plugin.json", ".muse-plugin/plugin.json"):
                with self.subTest(slug=slug, manifest=manifest):
                    meta = json.loads((p / manifest).read_text(encoding="utf-8"))
                    self.assertEqual(meta["name"], f"dlg-{slug}")
                    self.assertEqual(meta["version"], "2.0.1")

    def test_start_without_model_fails_without_command_or_files(self):
        for slug in SKILLS:
            with self.subTest(slug=slug), tempfile.TemporaryDirectory() as directory:
                env = {**os.environ, "DLG_CLAUDE_BIN": "/never-call-this", "DLG_STATE_HOME": directory}
                env.pop("CLAUDECODE", None)
                result = subprocess.run(
                    [sys.executable, str(script(slug)), "start", "--task", "fixture"], env=env,
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("--model", result.stderr)
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_headless_passes_explicit_model_default_effort_and_resumes(self):
        run_python("claude-headless", """
            import argparse, pathlib, os
            import dlg_claude_headless as d
            a = d.ClaudeHeadlessAdapter()
            p = argparse.ArgumentParser(); a.add_start_args(p)
            o = a.turn_options(p.parse_args(['--model','fixture/account-model']), None)
            assert o['model'] == 'fixture/account-model' and o['effort'] == 'medium', o
            os.environ['DLG_DEFAULT_MODE'] = 'yolo'
            assert d.core.resolve_yolo(argparse.Namespace(yolo=None),None) is False
            c,s = a.command('fake-claude', o, False, 'resume-fixture', pathlib.Path('prompt'), pathlib.Path('result'))
            assert c[c.index('--model')+1] == o['model'] and c[c.index('--effort')+1] == 'medium', c
            assert c[c.index('--resume')+1] == 'resume-fixture'
            assert c[c.index('--permission-mode')+1] == 'acceptEdits'
            assert '--fallback-model' not in c
            q = argparse.ArgumentParser(); a.add_continue_args(q)
            assert a.turn_options(q.parse_args([]), o) == o
            change = a.turn_options(q.parse_args(['--effort','high']),o)
            assert change == {**o,'effort':'high'}
        """)

    def test_bg_adapter_default_and_explicit_effort(self):
        run_python("claude-bg", """
            import argparse,pathlib
            import dlg_claude_bg as d
            a = d.ClaudeBgAdapter(); p = argparse.ArgumentParser(); a.add_start_args(p)
            o = a.turn_options(p.parse_args(['--model','fixture-model']), None)
            assert o['model'] == 'fixture-model' and o['effort'] == 'medium', o
            explicit = a.turn_options(p.parse_args(['--model','fixture-model','--effort','max']),None)
            assert explicit['effort'] == 'max'
            q = argparse.ArgumentParser(); a.add_continue_args(q)
            assert a.turn_options(q.parse_args([]), o) == o
            c,_ = a.command('fake-claude',o,False,'resume-fixture',pathlib.Path('p'),pathlib.Path('r'))
            assert c[c.index('--model')+1] == o['model'] and c[c.index('--effort')+1] == 'medium', c
            assert c[c.index('--resume')+1] == 'resume-fixture'
            assert c[c.index('--permission-mode')+1] == 'acceptEdits'
            assert '--fallback-model' not in c
        """)

    def test_bg_watcher_passes_settings_on_initial_launch_and_resumes(self):
        run_python("claude-bg", """
            from argparse import Namespace
            from unittest.mock import patch
            import claude_bg_watch as w
            a = Namespace(binary='claude',resume=None,name='test',model='fixture-model',
                          effort='medium',permission_mode='acceptEdits')
            with patch.object(w,'launch',return_value=('short',None)) as launch:
                assert w.dispatch(a,'prompt') == 'short'
                argv = launch.call_args[0][0]
                assert argv[argv.index('--model')+1] == 'fixture-model'
                assert argv[argv.index('--effort')+1] == 'medium'
                assert '--fallback-model' not in argv
            a.resume = 'session-fixture'
            with patch.object(w,'launch',return_value=('short',None)) as launch, patch.object(w,'stop_and_settle'):
                assert w.dispatch(a,'followup') == 'short'
                assert launch.call_args[0][0] == ['claude','--resume','session-fixture','--bg','followup']
        """)

    def test_bg_resume_refuses_new_copy_without_a_retry(self):
        run_python("claude-bg", """
            from argparse import Namespace
            from unittest.mock import patch
            import claude_bg_watch as w
            a = Namespace(binary='claude',resume='session-fixture')
            with patch.object(w,'launch',return_value=('short','copy-id')) as launch, patch.object(w,'stop_and_settle'), patch.object(w,'run') as run:
                try:
                    w.dispatch(a,'followup')
                except RuntimeError as exc:
                    assert 'instead of resuming' in str(exc), exc
                else:
                    raise AssertionError('copy must not be accepted')
                assert launch.call_count == 1
                run.assert_called_once_with(['claude','stop','copy-id'])
        """)

    def test_quota_probe_requires_model_and_never_defaults(self):
        run_python("claude-headless", """
            from argparse import Namespace
            from unittest.mock import patch
            import dlg_claude_headless as d
            a = d.ClaudeHeadlessAdapter()
            with patch.object(d.subprocess,'run') as run:
                try:
                    a.read_usage('fake', Namespace(probe=True,model=None))
                except d.core.UsageError as exc:
                    assert 'explicit --model' in str(exc), exc
                else:
                    raise AssertionError('probe must reject missing model')
                run.assert_not_called()
                run.return_value = Namespace(stdout='{"type":"rate_limit_event","rate_limit_info":{"status":"allowed"}}',stderr='',returncode=0)
                a.read_usage('fake',Namespace(probe=True,model='probe-fixture'))
                argv=run.call_args[0][0]
                assert argv[argv.index('--model')+1]=='probe-fixture'
        """)


if __name__ == "__main__":
    unittest.main()

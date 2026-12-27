"""The yolo packages run unrestricted by default; the safe packages keep their defaults."""
from argparse import Namespace
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from build_manifests import PROVIDERS
from install_skill import install

FLAGS = {
    'agy': ['--dangerously-skip-permissions'], 'muse': ['--yolo'], 'ds': ['--auto'],
    'codex': ['--dangerously-bypass-approvals-and-sandbox'],
    'claude-headless': ['bypassPermissions'], 'claude-bg': ['bypassPermissions'],
}


def load(skill, yolo):
    scripts = ROOT / 'plugins' / f"dlg-{skill}{'-yolo' if yolo else ''}" / 'skills' / skill / 'scripts'
    names = ('dlg_core', 'dlg_windows', 'claude_bg_watch')
    saved = {n: sys.modules.pop(n, None) for n in names}
    sys.path.insert(0, str(scripts))
    try:
        spec = importlib.util.spec_from_file_location(f'variant_{skill}_{yolo}'.replace('-', '_'),
                                                      scripts / f"dlg_{skill.replace('-', '_')}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(scripts))
        for n in names:
            sys.modules.pop(n, None)
            if saved[n] is not None:
                sys.modules[n] = saved[n]


def adapter(module):
    return next(v for v in vars(module).values()
                if isinstance(v, type) and issubclass(v, module.core.Adapter) and v is not module.core.Adapter)()


class YoloVariantTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('DLG_DEFAULT_MODE', None)

    def test_package_default_and_explicit_flags(self):
        for skill in PROVIDERS:
            with self.subTest(skill=skill):
                safe, yolo = load(skill, False).core.resolve_yolo, load(skill, True).core.resolve_yolo
                self.assertIs(safe(Namespace(yolo=None), None), False)
                self.assertIs(yolo(Namespace(yolo=None), None), True)
                self.assertIs(yolo(Namespace(yolo=None), True), True)
                self.assertIs(yolo(Namespace(yolo=None), False), False)
                self.assertIs(yolo(Namespace(yolo=False), True), False)
                self.assertIs(yolo(Namespace(yolo=True), False), True)

    def test_default_turn_reaches_provider_with_unrestricted_flags(self):
        options = {'model': 'm', 'provider_model': 'm', 'effort': 'medium', 'sandbox': False}
        for skill in PROVIDERS:
            with self.subTest(skill=skill), tempfile.TemporaryDirectory() as d:
                prompt = Path(d) / 'prompt.md'
                prompt.write_text('test', encoding='utf-8')
                for variant in (False, True):
                    module = load(skill, variant)
                    default = module.core.resolve_yolo(Namespace(yolo=None), None)
                    argv, _ = adapter(module).command(skill, options, default, None, prompt, Path(d) / 'r.md')
                    for flag in FLAGS[skill]:
                        (self.assertIn if variant else self.assertNotIn)(flag, argv)

    def test_agy_sandbox_follows_posture(self):
        for variant, yolo, previous, expected in (
                (False, None, None, True), (True, None, None, False), (True, False, None, True),
                (True, True, {'sandbox': True}, False), (True, None, {'sandbox': True}, True)):
            with self.subTest(variant=variant, yolo=yolo, previous=previous):
                worker = adapter(load('agy', variant))
                args = Namespace(model='m-medium', effort=None, agent=None, sandbox=None, yolo=yolo,
                                 workspace='.', print_timeout=None)
                with patch.object(worker, 'catalog', return_value={'m-medium': 'M'}):
                    self.assertIs(worker.turn_options(args, previous)['sandbox'], expected)

    def test_skill_text_matches_package(self):
        for skill in PROVIDERS:
            with self.subTest(skill=skill):
                text = (ROOT / f'plugins/dlg-{skill}-yolo/skills/{skill}/SKILL.md').read_text(encoding='utf-8')
                self.assertIn('This is the yolo package', text)
                for phrase in ('never request `--yolo`', 'Keep `--safe`', 'Only pass `--yolo`', '"$PWD" --safe'):
                    self.assertNotIn(phrase, text)
                safe = (ROOT / f'plugins/dlg-{skill}/skills/{skill}/SKILL.md').read_text(encoding='utf-8')
                self.assertNotIn('yolo package', safe)

    def test_install_yolo_variant(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn('This is the yolo package', (install('agy', d, yolo=True) / 'SKILL.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()

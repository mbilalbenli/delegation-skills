from argparse import Namespace
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import unittest

BASE = Path(__file__).resolve().parents[1]


def load(provider):
    script = BASE / "plugins" / f"dlg-{provider}" / "skills" / provider / "scripts" / f"dlg_{provider}.py"
    spec = importlib.util.spec_from_file_location(f"dlg_{provider}", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.agy = load("agy")
        self.muse = load("muse")
        self.catalog = {"test-agent-medium": "Agent (Medium)", "test-agent-high": "Agent (High)",
                        "other-low": "Other (Low)", "opaque": "Opaque"}
        self.muse_catalog = [{"modelId": "test-model", "variants": ["low", "medium"]},
                             {"modelId": "other", "variants": ["high"]}]

    def agy_args(self, model=None, effort=None):
        return Namespace(model=model, effort=effort, sandbox=None, agent=None)

    def muse_args(self, model=None, effort=None):
        return Namespace(model=model, effort=effort, max_model_steps=None)

    def test_missing_model_never_launches(self):
        for mod, name in ((self.agy,"agy"), (self.muse,"muse")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                res = subprocess.run([sys.executable, mod.__file__, "--state-dir", root, "start", "--task", "discard"],
                                     text=True, capture_output=True)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("--model", res.stderr)
                self.assertEqual(list(Path(root).iterdir()), [])

    def test_agy_default_and_explicit(self):
        worker = self.agy.AgyAdapter()
        with patch.object(worker, "catalog", return_value=self.catalog):
            self.assertEqual(worker.turn_options(self.agy_args("test-agent"), None)["model"], "test-agent-medium")
            self.assertEqual(worker.turn_options(self.agy_args("test-agent", "high"), None)["model"], "test-agent-high")
            self.assertEqual(worker.turn_options(self.agy_args("test-agent-high"), None)["effective_effort"], "high")
            for model in ["other", "opaque", "unknown"]:
                with self.subTest(model=model), self.assertRaises(SystemExit):
                    worker.turn_options(self.agy_args(model), None)

    def test_agy_continue_inherits_and_can_change(self):
        worker = self.agy.AgyAdapter()
        with patch.object(worker, "catalog", return_value=self.catalog):
            old = worker.turn_options(self.agy_args("test-agent", "high"), None)
            self.assertEqual(worker.turn_options(self.agy_args(), old)["model"], "test-agent-high")
            self.assertEqual(worker.turn_options(self.agy_args(effort="medium"), old)["model"], "test-agent-medium")

    def test_agy_adjustable_and_fixed_budgets(self):
        worker = self.agy.AgyAdapter()
        with patch.object(worker, "catalog", return_value={"adjustable": "Adjustable", "fixed": "Fixed"}):
            with patch.object(worker, "model_efforts", return_value=("low", "medium")):
                chosen = worker.turn_options(self.agy_args("adjustable"), None)
                self.assertEqual((chosen["model"], chosen["effort"]), ("adjustable", "medium"))
            with patch.object(worker, "model_efforts", return_value=()):
                with self.assertRaisesRegex(SystemExit, "provider-default"):
                    worker.turn_options(self.agy_args("fixed"), None)
                chosen = worker.turn_options(self.agy_args("fixed", "provider-default"), None)
                self.assertIsNone(chosen["effort"])

    def test_muse_unknown_efforts_fail_closed(self):
        worker = self.muse.MuseAdapter()
        with patch.object(worker, "catalog", return_value=[{"modelId": "test-model", "variants": "unknown"}]):
            self.assertIsNone(worker.models("muse")[0]["efforts"])
            with self.assertRaisesRegex(SystemExit, "known effort tiers"):
                worker.turn_options(self.muse_args("test-model"), None)

    def test_muse_default_and_explicit(self):
        worker = self.muse.MuseAdapter()
        with patch.object(worker, "catalog", return_value=self.muse_catalog):
            old = worker.turn_options(self.muse_args("test-model", "low"), None)
            self.assertEqual(worker.turn_options(self.muse_args(), old)["effort"], "low")
            self.assertEqual(worker.turn_options(self.muse_args("test-model"), None)["effort"], "medium")
            self.assertEqual(worker.turn_options(self.muse_args("other","high"), old)["model"], "other")
            with self.assertRaises(SystemExit):
                worker.turn_options(self.muse_args("other"), old)
            with self.assertRaises(SystemExit):
                worker.turn_options(self.muse_args("unknown"), None)

    def test_unavailable_catalog_fails_closed(self):
        worker = self.muse.MuseAdapter()
        with patch.object(worker, "catalog", return_value=[]), self.assertRaises(SystemExit):
            worker.turn_options(self.muse_args("test-model"), None)

    def test_safe_argv_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            prompt=Path(d)/"prompt.md"
            prompt.write_text("test")
            agy, _ = self.agy.AgyAdapter().command("agy", {"model":"test-agent-medium","sandbox":True},
                                                     False,"old-session",prompt,Path(d)/"result.md")
            self.assertNotIn("--dangerously-skip-permissions", agy)
            self.assertIn("--sandbox", agy)
            self.assertEqual(agy[-2:], ["--conversation","old-session"])
            muse, _ = self.muse.MuseAdapter().command("muse", {"model":"test-model","effort":"medium"},
                                                        False,"old-session",prompt,Path(d)/"result.md")
            for unsafe in ("--disable-approval", "--trust-workspace", "--yolo", "--disable-sandbox"):
                self.assertNotIn(unsafe, muse)
            self.assertIn("--reasoning-effort",muse)
            self.assertEqual(muse[-3:], ["--session-id","old-session","test"])

    def test_unsafe_posture_never_inherited(self):
        for mod in (self.agy,self.muse):
            self.assertFalse(mod.core.resolve_yolo(Namespace(yolo=None), True))
            self.assertFalse(mod.core.resolve_yolo(Namespace(yolo=False), True))
            self.assertTrue(mod.core.resolve_yolo(Namespace(yolo=True), None))

    def test_independent_manifest_only_lists_own_skill(self):
        for provider in ("agy","muse"):
            p=BASE / "plugins" / f"dlg-{provider}"
            self.assertEqual([x.name for x in (p/"skills").iterdir()], [provider])
            for manifest in ([[p/"plugin.json"]]+[[p/d/"plugin.json"] for d in (".codex-plugin",".claude-plugin",".muse-plugin")]):
                self.assertEqual(json.loads(manifest[0].read_text(encoding="utf-8"))["version"],"2.0.1")


if __name__ == "__main__":
    unittest.main()

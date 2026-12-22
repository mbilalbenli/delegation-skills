"""Run real detached supervisors with a local synthetic provider, without model calls."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "plugins/dlg-ds/skills/ds/scripts/dlg_ds.py"
def load_lifecycle_core():
    spec = importlib.util.spec_from_file_location("dlg_lifecycle_fixture_core", SCRIPT.with_name("dlg_core.py"))
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


lifecycle_core = load_lifecycle_core()

FAKE = r'''
import json, os, pathlib, subprocess, sys, time
a = sys.argv[1:]
if a[0] == 'api':
    if a[2] == '/api/model':
        print(json.dumps({'data': [{'providerID': 'fixture', 'id': 'model', 'enabled': True,
                                   'variants': [{'id': 'medium'}]}]}))
    else:
        print(json.dumps({'id': a[2].split('/')[-1], 'directory': os.getcwd()}))
    raise SystemExit(0)
task = sys.stdin.read()
print(json.dumps({'type':'step_start','sessionID':'fixture-session'}),flush=True)
if 'no result fixture' in task:
    raise SystemExit(0)
if 'hold worker fixture' in task or 'fast orphan fixture' in task:
    child = subprocess.Popen([sys.executable, '-c',
        'import pathlib,time; p=pathlib.Path("descendant.txt"); i=0\nwhile True: p.write_text(str(i)); i+=1; time.sleep(.1)'])
    if "fast orphan fixture" in task:
        raise SystemExit(0)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline: time.sleep(.1)
    child.terminate()
    raise SystemExit(0)
for text in ('İş ', 'tamam'):
    print(json.dumps({'type':'text','sessionID':'fixture-session','part':{'messageID':'m1','id':'p1','text':text}}),flush=True)
# Deliberately no terminal newline.
sys.stdout.write(json.dumps({'type':'step_finish','sessionID':'fixture-session','part':{'reason':'stop'}}))
sys.stdout.flush()
'''


class NativeLifecycleTests(unittest.TestCase):
    def setup_fixture(self):
        temp = tempfile.TemporaryDirectory(prefix="dlg test ç ")
        self.addCleanup(temp.cleanup)
        workspace = Path(temp.name)
        provider = workspace / "fake provider.py"
        provider.write_text(FAKE, encoding="utf-8")
        args = [sys.executable, "-B", str(SCRIPT), "--state-dir", str(workspace / "state")]
        env = dict(os.environ, DLG_DS_BIN=str(provider), DLG_POLL_INTERVAL=".05", DLG_DEFAULT_MODE="safe",
                   PYTHONIOENCODING="cp1252", PYTHONDONTWRITEBYTECODE="1")
        def run(*extra, accepted=0):
            p = subprocess.run([*args, *extra], env=env, encoding="cp1252", capture_output=True, timeout=20)
            self.assertEqual(p.returncode, accepted, p.stdout + p.stderr)
            return p.stdout
        return workspace, args, env, run

    def test_utf8_complete_eof_and_stop_descendant_with_concurrent_resume(self):
        workspace, args, env, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "complete normally"))
        ident = job["job_id"]
        self.assertEqual(json.loads(run("wait", ident))["state"], "completed")
        self.assertEqual(json.loads(run("result", ident, "--json"))["result"].strip(), "İş tamam")

        command = [*args, "continue", ident, "--task", "hold worker fixture"]
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second:
                first.communicate(timeout=15)
                second.communicate(timeout=15)
                self.assertEqual(sorted((first.returncode, second.returncode)), [0, 1])
        marker = workspace / "descendant.txt"
        try:
            deadline = time.monotonic() + 7
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.1)
            self.assertTrue(marker.exists())
            active = json.loads(run("status", ident))
            self.assertEqual(active["state"], "running")
            self.assertEqual(active["turn"], 2)
            self.assertEqual(json.loads(run("wait", ident, "--timeout", "0s", accepted=3))["state"], "running")
        finally:
            self.assertEqual(json.loads(run("stop", ident))["state"], "stopped")
        value = marker.stat().st_mtime_ns
        time.sleep(.4)
        self.assertEqual(marker.stat().st_mtime_ns, value, "descendant survived stop")

    def test_worker_exit_reaps_a_fast_spawned_descendant(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "fast orphan fixture"))
        self.assertEqual(json.loads(run("wait", job["job_id"]))["state"], "unverified")
        marker = workspace / "descendant.txt"
        value = marker.stat().st_mtime_ns if marker.exists() else None
        time.sleep(.4)
        self.assertEqual(marker.stat().st_mtime_ns if marker.exists() else None, value)

    def test_windows_discovery_does_not_pick_a_same_name_executable_from_cwd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace, trusted = root / "checkout", root / "trusted"
            for directory in (workspace, trusted):
                directory.mkdir()
                (directory / "codex.exe").touch()
            with patch.object(lifecycle_core, "IS_WINDOWS", True), patch.object(Path, "cwd", return_value=workspace):
                with patch.dict(os.environ, PATH=os.pathsep.join([str(workspace), ".", str(trusted)])):
                    self.assertEqual(Path(lifecycle_core.native_on_path("codex")), trusted / "codex.exe")

    @unittest.skipIf(os.name == "nt", "Windows CI does not always grant symlink creation")
    def test_windows_discovery_rejects_symlink_alias_to_cwd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace, trusted = root / "checkout", root / "trusted"
            for directory in (workspace, trusted):
                directory.mkdir()
                (directory / "codex.exe").touch()
            alias = root / "alias"
            alias.symlink_to(workspace, target_is_directory=True)
            with patch.object(lifecycle_core, "IS_WINDOWS", True), patch.object(Path, "cwd", return_value=alias):
                with patch.dict(os.environ, PATH=os.pathsep.join([str(workspace), str(trusted)])):
                    self.assertEqual(Path(lifecycle_core.native_on_path("codex")), trusted / "codex.exe")

    def test_windows_state_sharing_violations_retry_but_end_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "job.json"
            read_text, replace = Path.read_text, os.replace
            read = Mock(side_effect=[PermissionError("busy"), '{"ok": true}'])
            write = Mock(side_effect=[PermissionError("busy"), None])
            with patch.object(lifecycle_core, "IS_WINDOWS", True):
                with patch.object(Path, "read_text", read):
                    self.assertEqual(lifecycle_core.read_json(file), {"ok": True})
                with patch.object(os, "replace", write):
                    lifecycle_core.atomic_write_json(file, {"ok": True})
                blocked = Mock(side_effect=PermissionError("busy indefinitely"))
                with patch.object(lifecycle_core.time, "sleep"), self.assertRaises(PermissionError):
                    lifecycle_core.retry_state_access(blocked)
                self.assertEqual(blocked.call_count, 8)
            self.assertEqual((read.call_count, write.call_count), (2, 2))
            self.assertIs(Path.read_text, read_text)
            self.assertIs(os.replace, replace)

    def test_background_stopped_event_wins_even_if_watcher_exit_observed_first(self):
        reconcile = lifecycle_core.reconcile_background_stop
        self.assertEqual(reconcile("claude-bg", "stopped", None, None, True)[0], "stopped")
        self.assertEqual(reconcile("claude-bg", "failed", "stopped", None, True)[0], "unverified")
        self.assertEqual(reconcile("claude-bg", "failed", None, None, True)[0], "unverified")

    def test_zero_exit_without_terminal_is_unverified(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "no result fixture"))
        self.assertEqual(json.loads(run("wait", job["job_id"]))["state"], "unverified")


if __name__ == "__main__":
    unittest.main()

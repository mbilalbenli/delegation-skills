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
import json, os, pathlib, signal, subprocess, sys, time
a = sys.argv[1:]
if a[0] == 'api':
    if a[2] == '/api/model':
        print(json.dumps({'data': [{'providerID': 'fixture', 'id': 'model', 'enabled': True,
                                   'variants': [{'id': 'medium'}]}]}))
    else:
        print(json.dumps({'id': a[2].split('/')[-1], 'directory': os.getcwd()}))
    raise SystemExit(0)
assert '--standalone' in a, a
if os.name != 'nt': signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
task = sys.stdin.read()
print(json.dumps({'type':'step_start','sessionID':'fixture-session'}),flush=True)
if 'emergency cleanup fixture' in task:
    helper = subprocess.Popen([sys.executable, '-c',
        'import pathlib,time; p=pathlib.Path("emergency-helper"); i=0\nwhile True: p.write_text(str(i)); i+=1; time.sleep(.05)'],
        start_new_session=True)
    pathlib.Path('emergency-worker').write_text(str(helper.pid))
    time.sleep(.8)
    print(json.dumps({'type':'text', 'sessionID':'fixture-session','part':{'text':'event triggers broken progress'}}),flush=True)
    time.sleep(8)
    raise SystemExit(0)
if 'real orphan supervisor fixture' in task:
    pathlib.Path('active-provider').write_text(str(os.getpid()))
    time.sleep(6)
    raise SystemExit(0)
if 'malformed output fixture' in task:
    sys.stdout.buffer.write(b'\xff\n'); sys.stdout.buffer.flush()
if 'no result fixture' in task:
    raise SystemExit(0)
if 'hold worker fixture' in task or 'fast orphan fixture' in task or 'escaped helper fixture' in task:
    child = subprocess.Popen([sys.executable, '-c',
        'import pathlib,time; p=pathlib.Path("descendant.txt"); i=0\nwhile True: p.write_text(str(i)); i+=1; time.sleep(.1)'], **({'start_new_session':True} if 'escaped helper fixture' in task else {}))
    if "escaped helper fixture" in task:
        deadline = time.monotonic() + 3
        while not pathlib.Path("descendant.txt").exists() and time.monotonic() < deadline: time.sleep(.02)
        assert pathlib.Path("descendant.txt").exists()
        raise SystemExit(0)
    if "fast orphan fixture" in task:
        raise SystemExit(0)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline: time.sleep(.1)
    child.terminate()
    raise SystemExit(0)
for text in (('İş ', '\ud800') if 'surrogate output fixture' in task else ('İş ', 'tamam')):
    print(json.dumps({'type':'text','sessionID':'fixture-session','part':{'messageID':'m1','id':'p1','text':text}}),flush=True)
# Deliberately no terminal newline.
sys.stdout.write(json.dumps({'type':'step_finish','sessionID':'fixture-session','part':{'reason':'stop'}}))
sys.stdout.flush()
if "false success fixture" in task: raise SystemExit(1)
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
            self.assertEqual(json.loads(run("stop", ident, accepted=1 if os.name == "nt" else 0))["state"], "unverified" if os.name == "nt" else "stopped")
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

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux subreaper fixture")
    def test_detached_session_helper_reaped_and_malformed_bytes(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "escaped helper fixture"))
        self.assertEqual(json.loads(run("wait", job["job_id"]))["state"], "unverified")
        marker = workspace / "descendant.txt"
        self.assertTrue(marker.exists())
        value = marker.stat().st_mtime_ns
        time.sleep(.4)
        self.assertEqual(marker.stat().st_mtime_ns, value)
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "malformed output fixture"))
        self.assertEqual(json.loads(run("wait", job["job_id"]))["state"], "completed")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process name fixture")
    def test_invalid_utf8_proc_comm(self):
        proc = subprocess.Popen([sys.executable, "-c",
            "import ctypes,time; ctypes.CDLL(None).prctl(15,b'bad\\xffname',0,0,0); time.sleep(4)"])
        try:
            time.sleep(.2)
            self.assertIn(proc.pid, lifecycle_core.process_table())
            self.assertIsNotNone(lifecycle_core.process_identity(proc.pid))
        finally:
            proc.terminate(); proc.wait()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux real orphan fixture")
    def test_real_dead_supervisor_does_not_report_stop_or_allow_resume(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "real orphan supervisor fixture"))
        ident = job["job_id"]
        marker = workspace / "active-provider"
        deadline = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < deadline: time.sleep(.02)
        self.assertTrue(marker.exists())
        path = Path(job["job_dir"]) / "job.json"
        record = json.loads(path.read_text())
        turn = record["turns"][-1]
        supervisor = turn["supervisor_pid"]
        self.assertEqual(lifecycle_core.process_identity(supervisor), turn["supervisor_identity"])
        worker_fd = os.pidfd_open(int(marker.read_text()))
        supervisor_fd = os.pidfd_open(supervisor)
        try:
            import signal
            signal.pidfd_send_signal(supervisor_fd, signal.SIGKILL)
            deadline = time.monotonic() + 2
            while lifecycle_core.process_identity(supervisor) is not None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertIsNone(lifecycle_core.process_identity(supervisor))
            # Bypass the startup grace only after proving supervisor exit.
            record = json.loads(path.read_text())
            record["turns"][-1]["started_at"] = "2000-01-01T00:00:00+00:00"
            path.write_text(json.dumps(record))
            self.assertIsNotNone(lifecycle_core.process_identity(int(marker.read_text())))
            self.assertEqual(json.loads(run("stop", ident, accepted=1))["state"], "orphaned")
            run("continue", ident, "--task", "forbidden", accepted=1)
            self.assertEqual(json.loads(run("prune", "--job", ident))["removed"], [])
        finally:
            try: signal.pidfd_send_signal(worker_fd, signal.SIGKILL)
            except ProcessLookupError: pass
            os.close(worker_fd); os.close(supervisor_fd)

    def test_unknown_orphan_cannot_continue_stop_or_prune(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "complete normally"))
        ident = job["job_id"]
        run("wait", ident)
        path = Path(job["job_dir"]) / "job.json"
        record = json.loads(path.read_text())
        record["turns"][-1].update(state="running", supervisor_pid=99999999,
                                   supervisor_identity="not-real", started_at="2000-01-01T00:00:00+00:00")
        path.write_text(json.dumps(record))
        self.assertEqual(json.loads(run("stop", ident, accepted=1))["state"], "orphaned")
        run("continue", ident, "--task", "forbidden", accepted=1)
        self.assertEqual(json.loads(run("prune", "--job", ident))["removed"], [])
        self.assertTrue(path.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux emergency containment fixture")
    def test_post_spawn_progress_exception_still_reaps_detached_helper(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "emergency cleanup fixture"))
        jobdir = Path(job["job_dir"])
        marker = workspace / "emergency-worker"
        helper_marker = workspace / "emergency-helper"
        deadline = time.monotonic() + 3
        while not (marker.exists() and helper_marker.exists()) and time.monotonic() < deadline: time.sleep(.02)
        self.assertTrue(marker.exists())
        self.assertTrue(helper_marker.exists())
        import signal
        fd = os.pidfd_open(int(marker.read_text()))
        progress = jobdir / "progress.jsonl"
        try:
            progress.unlink()
            progress.mkdir()
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                turn = json.loads((jobdir / "job.json").read_text())["turns"][-1]
                if turn["state"] == "unverified": break
                time.sleep(.05)
            self.assertEqual(turn["state"], "unverified")
            self.assertFalse(turn["cleanup_verified"])
            self.assertIn("supervision failed", turn["reason"])
            value = helper_marker.stat().st_mtime_ns
            time.sleep(.25)
            self.assertEqual(helper_marker.stat().st_mtime_ns, value)
            with self.assertRaises(ProcessLookupError):
                signal.pidfd_send_signal(fd, 0)
        finally:
            try: signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError: pass
            os.close(fd)
            progress.rmdir()

    def test_valid_json_surrogates_and_nonzero_after_success(self):
        workspace, _, _, run = self.setup_fixture()
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "surrogate output fixture"))
        ident = job["job_id"]
        self.assertEqual(json.loads(run("wait", ident))["state"], "completed")
        self.assertIn("\ufffd", json.loads(run("result", ident, "--json"))["result"])
        job = json.loads(run("start", "--model", "fixture/model", "--workspace", str(workspace),
                             "--task", "false success fixture"))
        ident = job["job_id"]
        self.assertEqual(json.loads(run("wait", ident))["state"], "unverified")
        self.assertEqual(json.loads(run("status", ident))["cleanup_verified"], False)
        run("continue", ident, "--task", "forbidden", accepted=1)

    def test_each_adapter_core_blocks_unconfirmed_continue(self):
        for path in ROOT.glob("plugins/*/skills/*/scripts/dlg_core.py"):
            with self.subTest(core=path.parent):
                spec = importlib.util.spec_from_file_location("test_core_" + path.parent.parent.name, path)
                module = importlib.util.module_from_spec(spec)
                sys.path.insert(0, str(path.parent))
                try:
                    spec.loader.exec_module(module)
                finally:
                    sys.path.pop(0)
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    jobdir = root / "fixture"
                    jobdir.mkdir()
                    module.save_job(jobdir, {"job_id":"fixture","workspace":temp,"session_id":"x",
                        "turns":[{"turn":1,"state":"unverified","cleanup_verified":False}]})
                    runtime = module.Runtime(module.Adapter(), path)
                    args = module.argparse.Namespace(state_dir=temp, job_id="fixture", session_id=None)
                    with self.assertRaisesRegex(SystemExit, "cleanup is unconfirmed"):
                        runtime.cmd_continue(args)

    def test_headless_direct_nonexecutable_python_and_scrubbed_env(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            provider = workspace / "fake provider.py"
            provider.write_text("""
import json, os, sys
assert 'CLAUDE_CODE_SESSION_ID' not in os.environ
assert 'CLAUDE_CODE_MESSAGING_TOKEN' not in os.environ
assert sys.stdin.read().strip()
print(json.dumps({'type':'system','subtype':'init','session_id':'fixture'}))
print(json.dumps({'type':'result','subtype':'success','result':'fixture complete'}))
""", encoding="utf-8")
            script = ROOT / "plugins/dlg-claude-headless/skills/claude-headless/scripts/dlg_claude_headless.py"
            env = dict(os.environ, DLG_CLAUDE_BIN=str(provider), DLG_POLL_INTERVAL=".05",
                       CLAUDE_CODE_SESSION_ID="must-drop", CLAUDE_CODE_MESSAGING_TOKEN="must-drop")
            env.pop("CLAUDECODE", None)
            args = [sys.executable, str(script), "--state-dir", str(workspace / "state")]
            def run(*extra):
                p = subprocess.run([*args, *extra], env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                return json.loads(p.stdout)
            job = run("start", "--model", "fixture-model", "--workspace", str(workspace), "--task", "local")
            self.assertEqual(run("wait", job["job_id"])["state"], "completed")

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

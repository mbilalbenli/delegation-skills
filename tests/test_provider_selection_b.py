"""No paid requests: mock discovery and check exactly what would launch."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
def adapter(key):
    f = BASE / "plugins" / ("dlg-" + key) / "skills" / key / "scripts" / ("dlg_" + key + ".py")
    saved = sys.modules.pop("dlg_core", None)
    try:
        spec = importlib.util.spec_from_file_location("adapter_" + key, f)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    finally:
        sys.modules.pop("dlg_core", None)
        if saved is not None:
            sys.modules["dlg_core"] = saved
    return m

C, O = adapter("codex"), adapter("ds")
P = Path("prompt.md")
R = Path("result.md")

class TestSelection(unittest.TestCase):
    def setUp(self):
        self.c = C.CodexAdapter()
        self.o = O.OpenCodeAdapter()

    def parse(self, a, mod, command, *args):
        return mod.core.build_parser(a, mod.core.Runtime(a, P)).parse_args([command, *args])

    def test_new_model_required_both(self):
        for a,m in [(self.c,C),(self.o,O)]:
            with self.subTest(a=a.cli), self.assertRaises(SystemExit):
                self.parse(a, m, "start", "--task", "verify")

    def test_codex_dynamic_model_medium_and_overrides(self):
        rows = [{"model":"current-foo","efforts":["medium","max"]},{"model":"fresh-bar","efforts":["medium"]}]
        with patch.object(self.c, "_models", return_value=rows):
            start = self.parse(self.c,C,"start","--model","current-foo","--task","verify")
            opt = self.c.turn_options(start, None)
            self.assertEqual(opt, {"model":"current-foo","effort":"medium"})
            self.assertEqual(self.c.command("codex",opt,False,None,P,R)[0],
                             ["codex","exec","--json","--sandbox","workspace-write","-m","current-foo","-c",'model_reasoning_effort="medium"',"-o","result.md","-"])
            more = self.parse(self.c,C,"continue","job","--effort","max","--task","verify")
            changed = self.c.turn_options(more,opt)
            self.assertEqual(changed["model"],"current-foo")
            self.assertEqual(changed["effort"],"max")
            self.assertEqual(self.c.command("codex",changed,False,"session-id",P,R)[0][-3:],["resume","session-id","-"])
            switch = self.parse(self.c,C,"continue","job","--model","fresh-bar","--task","verify")
            with self.assertRaisesRegex(SystemExit,"does not support effort"):
                self.c.turn_options(switch,changed)

    def test_codex_unavailable_and_catalog_failure(self):
        a = self.parse(self.c,C,"start","--task","verify","--model","disappeared")
        with patch.object(self.c,"_models",return_value=[]), self.assertRaisesRegex(SystemExit,"not available"):
            self.c.turn_options(a,None)
        with patch.object(self.c,"_models",side_effect=C.core.UsageError("unavailable")), self.assertRaisesRegex(SystemExit,"catalog unavailable"):
            self.c.turn_options(a,None)

    def test_opencode_no_silent_effort_substitution(self):
        with patch.object(self.o,"models",return_value=[{"model":"p/model","efforts":["high","max"]}]):
            a=self.parse(self.o,O,"start","--task","verify","--model","p/model")
            with self.assertRaisesRegex(SystemExit,"high, max"):
                self.o.turn_options(a,None)
            a.effort="high"
            opt=self.o.turn_options(a,None)
            self.assertEqual(self.o.command("opencode",opt,False,None,P,R)[0],
                             ["opencode","run","--format","json","--standalone","--archived","--model","p/model#high"])
            b=self.parse(self.o,O,"continue","job","--task","verify")
            self.assertEqual(self.o.turn_options(b,opt),opt)
            a.model="p/model#high"
            with self.assertRaisesRegex(SystemExit,"no #variant"):
                self.o.turn_options(a,None)

    def test_opencode_missing_or_wrong_workspace_never_runs(self):
        options = {"model": "p/model", "effort": "medium"}
        for response in ({"id": "other", "directory": str(Path.cwd())},
                         {"id": "sid", "directory": str(Path.cwd() / "different")}):
            with patch.object(O.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=json.dumps(response)
            )) as command, self.assertRaisesRegex(ValueError, "Cannot verify"):
                self.o.command("opencode", options, False, "sid", P, R)
            self.assertEqual(command.call_args.args[0], ["opencode", "api", "GET", "/api/session/sid"])

    def test_opencode_medium_and_explicit_provider_default(self):
        a=self.parse(self.o,O,"start","--task","verify","--model","p/model")
        with patch.object(self.o,"models",return_value=[{"model":"p/model","efforts":["medium"]}]):
            self.assertEqual(self.o.turn_options(a,None)["effort"],"medium")
        with patch.object(self.o,"models",return_value=[{"model":"p/model","efforts":[]}]):
            with self.assertRaisesRegex(SystemExit,"provider-default"):
                self.o.turn_options(a,None)
            a.effort="provider-default"
            opt=self.o.turn_options(a,None)
            self.assertEqual(self.o.command("opencode",opt,False,None,P,R)[0][-1],"p/model")

    def test_actual_catalog_shape_paths_no_credentials(self):
        payload={"data":[{"providerID":"p","id":"app-id","enabled":True,"variants":[{"id":"medium","settings":{"secret":"do not expose"}}]},
                         {"providerID":"p","id":"disabled","enabled":False,"variants":[]},
                         {"providerID":"p","id":"unverified","enabled":True}]}
        with patch.object(O.subprocess,"run",return_value=subprocess.CompletedProcess([],0,stdout=json.dumps(payload))) as run:
            self.assertEqual(self.o.models("opencode", "/tmp"), [{"model":"p/app-id","efforts":["medium"]}])
            self.assertEqual(run.call_args.args[0],["opencode","api","GET","/api/model"])
            self.assertEqual(run.call_args.kwargs["cwd"],"/tmp")

    def test_safe_default(self):
        with patch.dict(os.environ,{"DLG_DEFAULT_MODE":""}):
            self.assertFalse(C.core.default_yolo())
            self.assertFalse(O.core.default_yolo())
        with patch.dict(os.environ,{"DLG_DEFAULT_MODE":"unknown"}):
            self.assertFalse(C.core.default_yolo())

class TestLifecycle(unittest.TestCase):
    def test_fresh_then_resume_with_fake_clis(self):
        fake = (
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "def out(x): print(json.dumps(x), flush=True)\n"
            "a=sys.argv[1:]\n"
            "if a[0]=='app-server':\n"
            "  for line in sys.stdin:\n"
            "    x=json.loads(line); m=x.get('method'); i=x.get('id')\n"
            "    if i is None: continue\n"
            "    r={'data':[{'model':'catalog-codex','supportedReasoningEfforts':[{'reasoningEffort':'medium'}]}]} if m=='model/list' else {}\n"
            "    out({'jsonrpc':'2.0','id':i,'result':r})\n"
            "elif a[0]=='api':\n"
            "  if a[2]=='/api/session/fake-ds-thread': out({'id':'fake-ds-thread','directory':str(pathlib.Path.cwd())}); sys.exit(0)\n"
            "  assert a[1:]==['GET','/api/model']\n"

            "  out({'data':[{'providerID':'example','id':'ds','enabled':True,'variants':[{'id':'medium'}]}]})\n"
            "elif a[0]=='exec':\n"
            "  assert a[a.index('-m')+1]=='catalog-codex' and a[a.index('--sandbox')+1]=='workspace-write'\n"
            "  assert a[a.index('-c')+1]=='model_reasoning_effort=\"medium\"'\n"
            "  assert '--dangerously-bypass-approvals-and-sandbox' not in a\n"
            "  resumed='resume' in a\n"
            "  if resumed: assert a[a.index('resume')+1]=='fake-codex-thread'\n"
            "  assert ('second prompt' if resumed else 'first prompt') in sys.stdin.read()\n"
            "  pathlib.Path(a[a.index('-o')+1]).write_text('resume ok' if resumed else 'start ok')\n"
            "  out({'type':'thread.started','thread_id':'fake-codex-thread'})\n"
            "  out({'type':'turn.completed','usage':{'output_tokens':2}})\n"
            "elif a[0]=='run':\n"
            "  assert a[a.index('--model')+1]=='example/ds#medium' and '--auto' not in a\n"
            "  resumed='--session' in a\n"
            "  if resumed: assert a[a.index('--session')+1]=='fake-ds-thread'\n"
            "  assert ('second prompt' if resumed else 'first prompt') in sys.stdin.read()\n"
            "  out({'type':'step_start','sessionID':'fake-ds-thread'})\n"
            "  out({'type':'text','part':{'text':'resume ok' if resumed else 'start ok'}})\n"
            "  out({'type':'step_finish','part':{'reason':'stop','tokens':{'output':2}}})\n"
            "else: raise SystemExit('unexpected command')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            binary = tmp / "fake cli ç.py"
            binary.write_text(fake, encoding="utf-8")
            binary.chmod(0o700)
            for key, model in [("codex","catalog-codex"), ("ds","example/ds")]:
                with self.subTest(key=key):
                    main = BASE / "plugins" / ("dlg-" + key) / "skills" / key / "scripts" / ("dlg_" + key + ".py")
                    args = [sys.executable,"-B",str(main),"--state-dir",str(tmp/key)]
                    env = dict(os.environ, DLG_DEFAULT_MODE="safe", DLG_POLL_INTERVAL="0.05", PYTHONDONTWRITEBYTECODE="1")
                    env["DLG_" + key.upper() + "_BIN"] = str(binary)
                    def cli(*tail):
                        p = subprocess.run(args+list(tail),env=env,text=True,capture_output=True,timeout=12)
                        self.assertEqual(p.returncode,0,p.stderr+p.stdout)
                        return p.stdout
                    job=json.loads(cli("start","--model",model,"--workspace",str(tmp),"--task","first prompt"))
                    jid=job["job_id"]
                    status=json.loads(cli("wait",jid,"--timeout","6s"))
                    self.assertEqual(status["state"],"completed")
                    self.assertEqual(status["effort"],"medium")
                    self.assertIn("start ok",cli("result",jid))
                    self.assertEqual(json.loads(cli("continue",jid,"--task","second prompt"))["turn"],2)
                    self.assertEqual(json.loads(cli("wait",jid,"--timeout","6s"))["state"],"completed")
                    self.assertIn("resume ok",cli("result",jid))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Delegate bounded work to Claude Code background sessions (`claude --bg`) the user can attach to.

For third-party lead agents (Codex, Antigravity, Muse). Refuses to run inside a Claude Code session.
Each dlg turn runs claude_bg_watch.py, which dispatches to the session and follows it through
`claude agents --json`. Extra commands: `track JOB` (follow the live session again without sending a
prompt) and `sessions` (Claude Code sessions in a workspace, read-only).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dlg_core as core  # noqa: E402

EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "medium"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def model_id(value: str) -> str:
    """Accept a user-supplied model ID or alias, never select one silently."""
    value = value.strip()
    if not value or value.startswith("-") or any(ch.isspace() for ch in value):
        raise argparse.ArgumentTypeError("provide one exact Claude Code model ID or alias from /model")
    return value


def pick_model_hint() -> dict[str, str]:
    return {
        "method": "Run /model in the authenticated Claude Code terminal and copy an available model ID or alias.",
        "note": "Claude Code has no documented non-interactive account model listing. No model request was sent.",
    }


def refuse_inside_claude() -> None:
    """This skill is for third-party leads; Claude Code delegates with its own subagents and sessions."""
    if os.environ.get("CLAUDECODE") == "1" and os.environ.get("DLG_CLAUDE_ALLOW_NESTED") != "1":
        raise SystemExit("dlg-claude refuses to run inside a Claude Code session (CLAUDECODE=1): it is for "
                         "third-party lead agents. Claude Code should use its own subagents or sessions.")


def trusted(workspace: pathlib.Path) -> bool | None:
    """Whether Claude Code recorded workspace trust for this folder or a parent (None when unknown)."""
    config = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home()) / ".claude.json"
    try:
        projects = json.loads(config.read_text(encoding="utf-8")).get("projects") or {}
    except (OSError, ValueError):
        return None
    for folder in (workspace, *workspace.parents):
        if (projects.get(str(folder)) or {}).get("hasTrustDialogAccepted"):
            return True
    return False


class ClaudeBgAdapter(core.Adapter):
    cli = "claude-bg"
    label = "Claude Code"
    binary = "claude"
    yolo_note = "--permission-mode bypassPermissions"
    safe_note = ("--permission-mode acceptEdits; anything else that needs approval waits in the session "
                 "for the user (the turn returns NEEDS INPUT)")

    @property
    def skill(self) -> str:
        # Used in the worker contract: a Claude worker may have the dlg plugin installed, so forbid the family.
        return "the dlg:* delegation family"

    @property
    def bin_env(self) -> str:
        return "DLG_CLAUDE_BIN"

    def _flags(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--wait-input", action="store_true", default=None,
                            help="keep following while the session waits for the user instead of returning NEEDS INPUT")

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--model", type=model_id, required=True, help="model ID/alias selected by the user in Claude Code /model")
        parser.add_argument("--effort", choices=EFFORTS, default=DEFAULT_EFFORT, help="reasoning effort (default: medium)")
        self._flags(parser)

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        self._flags(parser)

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        options = dict(previous or {})
        for key in ("model", "effort", "name"):
            if getattr(args, key, None):
                options[key] = getattr(args, key)
        if getattr(args, "wait_input", None) is not None:
            options["wait_input"] = bool(args.wait_input)
        options["track"] = bool(getattr(args, "track", False))
        if previous is None and not options.get("model"):
            raise SystemExit("Ask the user which Claude Code /model option to use, then pass --model.")
        if previous is None:
            options.setdefault("effort", DEFAULT_EFFORT)
        return options

    def command(self, binary, options, yolo, session_id, prompt_path, result_path):
        argv = [sys.executable, str(HERE / "claude_bg_watch.py"), "--binary", binary,
                "--prompt-file", str(prompt_path), "--name", f"dlg {options.get('name') or 'worker'}",
                "--permission-mode", "bypassPermissions" if yolo else "acceptEdits"]
        for key in ("model", "effort"):
            if options.get(key):
                argv += [f"--{key}", options[key]]
        if session_id:
            argv += ["--resume", session_id]
        if options.get("wait_input"):
            argv.append("--wait-input")
        if options.get("track"):
            argv.append("--track")
        return argv, None

    def parse(self, event: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        kind = event.get("type")
        if kind == "session":
            state.session_id = event.get("session_id") or state.session_id
            state.last_step = f"attach: {event.get('attach')}"
            return [{"kind": "session", "text": f"background session {event.get('short_id')} "
                                                f"({state.session_id}); {event.get('attach')}"}]
        if kind == "state":
            label = event.get("state") or "?"
            detail = event.get("detail")
            if event.get("waiting_for"):
                label += f" (waiting for {event['waiting_for']})"
            state.last_step = core.clip(f"{label}: {detail}" if detail else label, 160)
            return [{"kind": "state", "text": state.last_step}]
        if kind == "tick":
            return []
        if kind == "stopped":
            state.outcome = "stopped"
            return [{"kind": "state", "text": event.get("text") or "stop confirmed"}]
        if kind == "needs_input":
            state.outcome = "success"
            state.final_text = event.get("text")
            state.last_step = core.clip(f"needs input: {event.get('needs')}", 160)
            return [{"kind": "warning", "text": state.last_step}]
        if kind == "result":
            state.outcome = "success"
            state.final_text = event.get("text")
            state.counters["messages"] += 1
            return [{"kind": "result", "text": "background session done"}]
        if kind == "warning":
            return [{"kind": "warning", "text": core.clip(event.get("text"), 200)}]
        if kind in ("error", "stopped"):
            if kind == "error":
                state.outcome = "failed"
                state.error = core.clip(event.get("text"), 300)
                if re.search(r"hit your [\w ]*limit", str(event.get("text")), re.I):
                    state.quota = {"exhausted": True, "message": state.error}
            return [{"kind": kind, "text": core.clip(event.get("text"), 200)}]
        return []

    def after_turn(self, binary, job_dir, turn, state):
        return {"needs_input": True} if (state.last_step or "").startswith("needs input:") else {}

    def read_usage(self, binary: str, args: argparse.Namespace) -> dict[str, Any]:
        raise core.UsageError("Claude Code has no non-interactive quota read. Run `usage --probe --model <model-id>` in the separately installed "
                              "headless delegation plugin, or `/usage` inside an attached session.")

    def doctor(self, binary: str) -> dict[str, Any]:
        report = super().doctor(binary)
        report["model_discovery"] = pick_model_hint()
        workspace = pathlib.Path.cwd()
        report["workspace"] = str(workspace)
        report["workspace_trusted"] = trusted(workspace)
        try:
            proc = subprocess.run(core.provider_argv([binary, "agents", "--json"]), text=True, encoding="utf-8", capture_output=True, timeout=60)
            report["agents_json"] = proc.returncode == 0
            if proc.returncode != 0:
                report["agents_error"] = (proc.stderr or proc.stdout).strip()[:300]
        except (OSError, subprocess.SubprocessError) as exc:
            report["agents_json"], report["agents_error"] = False, str(exc)
        return report


def cmd_track(runtime: core.Runtime, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="dlg_claude_bg.py track",
                                     description="follow the job's live background session again without sending a prompt")
    parser.add_argument("job_id")
    parser.add_argument("--state-dir")
    parser.add_argument("--wait-input", action="store_true", default=None)
    parser.add_argument("--idle-timeout", type=core.parse_duration, default=None)
    args = parser.parse_args(argv)
    args.max_runtime, args.yolo, args.track = None, None, True
    root = runtime.root(args)
    job_dir = core.job_path(root, args.job_id)
    with core.job_change_lock(job_dir):
        job = core.load_job(job_dir)
        if core.effective_state(job) in core.RUNNING_STATES:
            raise SystemExit(f"job {args.job_id} is already being followed; use wait/follow/status")
        session_id = job.get("session_id") or core.current_turn(job).get("session_id")
        if not session_id:
            raise SystemExit("no session id was captured for this job")
        core.emit(runtime._launch_turn(root, job_dir, job, args, "(track: no prompt sent)\n", "track", session_id))
        return 0


def cmd_sessions(binary: str | None, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="dlg_claude_bg.py sessions",
                                     description="list Claude Code sessions in a workspace (read-only)")
    parser.add_argument("--workspace", help="folder to list (default: cwd)")
    parser.add_argument("--all", action="store_true", help="include finished background sessions")
    parser.add_argument("--logs", metavar="ID", help="print a background session's recent terminal output instead")
    parser.add_argument("--lines", type=int, default=40)
    args = parser.parse_args(argv)
    if not binary:
        raise SystemExit("claude executable not found on PATH (or set DLG_CLAUDE_BIN)")
    if args.logs:
        proc = subprocess.run(core.provider_argv([binary, "logs", args.logs]), text=True, encoding="utf-8", capture_output=True, timeout=60)
        lines = [l.rstrip() for l in ANSI.sub("", proc.stdout or proc.stderr).splitlines() if l.strip()]
        print("\n".join(lines[-args.lines:]))
        return proc.returncode
    workspace = str(pathlib.Path(args.workspace or os.getcwd()).expanduser().resolve())
    argv = [binary, "agents", "--json", "--cwd", workspace] + (["--all"] if args.all else [])
    proc = subprocess.run(core.provider_argv(argv), text=True, encoding="utf-8", capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit((proc.stderr or proc.stdout).strip()[:400])
    rows = json.loads(proc.stdout or "[]")
    for row in rows:
        if row.get("kind") == "background":
            row["attach"] = f"claude attach {row.get('id')}"
    core.emit({"workspace": workspace, "trusted": trusted(pathlib.Path(workspace)), "sessions": rows})
    return 0


def main(argv: list[str] | None = None) -> int:
    refuse_inside_claude()
    argv = list(sys.argv[1:] if argv is None else argv)
    adapter = ClaudeBgAdapter()
    runtime = core.Runtime(adapter, pathlib.Path(__file__).resolve())
    positional = [a for i, a in enumerate(argv)
                  if not a.startswith("-") and (i == 0 or argv[i - 1] != "--state-dir")]
    command = positional[0] if positional else None
    if command == "track":
        argv.remove("track")
        return cmd_track(runtime, argv)
    if command == "sessions":
        argv.remove("sessions")
        return cmd_sessions(adapter.find_binary(), argv)
    return core.main(adapter, __file__, argv)


if __name__ == "__main__":
    raise SystemExit(main())

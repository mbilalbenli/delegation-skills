#!/usr/bin/env python3
"""Delegate bounded work to Claude Code headless (`claude -p`) as monitored background workers.

For third-party lead agents (Codex, Antigravity, Muse). Refuses to run inside a Claude Code session.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dlg_core as core  # noqa: E402

DEFAULT_EFFORT = "medium"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Variables a Claude Code session exports to its children. A worker must not inherit them: it would look
# like a child of that session and could post into its inbox.
SCRUB_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
             "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_ENTRYPOINT",
             "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH")
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
WINDOWS = {"five_hour": "5h", "seven_day": "weekly"}
HIT_LIMIT = re.compile(r"hit your [\w ]*limit", re.I)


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


def scrubbed_argv(argv: list[str]) -> list[str]:
    unset: list[str] = []
    for name in SCRUB_ENV:
        unset += ["-u", name]
    return ["env", *unset, *argv]


def scrubbed_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}


def used_percent(utilization: Any) -> float | None:
    """rate_limit_event utilization is a 0..1 fraction; tolerate a 0..100 percentage."""
    try:
        value = float(utilization)
    except (TypeError, ValueError):
        return None
    return value * 100 if value <= 1 else value


def rate_limits(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a rate_limit_event's `rate_limit_info` into usage_limit entries."""
    windows = info.get("unifiedWindows")
    if not isinstance(windows, dict) or not windows:
        kind = info.get("rateLimitType") or "claude"
        windows = {kind: {"utilization": info.get("utilization"), "resetsAt": info.get("resetsAt"),
                          "status": info.get("status")}}
    limits = []
    for kind, window in windows.items():
        if not isinstance(window, dict):
            continue
        used = used_percent(window.get("utilization"))
        if used is None and window.get("status") not in (None, "allowed", "allowed_warning"):
            used = 100
        limits.append(core.usage_limit("claude", WINDOWS.get(kind, kind), used, core.epoch_iso(window.get("resetsAt")),
                                       status=window.get("status")))
    return limits


def quota_from(info: dict[str, Any]) -> dict[str, Any] | None:
    status = info.get("status")
    if status in (None, "allowed", "allowed_warning"):
        return None
    quota = {"exhausted": True, "message": f"Claude rate limit {status} ({info.get('rateLimitType') or 'unknown window'})"}
    resets = core.epoch_iso(info.get("resetsAt"))
    if resets:
        quota["resets_at"] = resets
    return quota


class ClaudeTurnState(core.TurnState):
    def __init__(self) -> None:
        super().__init__()
        self.rate_info: dict[str, Any] | None = None
        self.cost_usd: float | None = None


class ClaudeHeadlessAdapter(core.Adapter):
    cli = "claude-headless"
    label = "Claude Code"
    binary = "claude"
    yolo_note = "--permission-mode bypassPermissions"
    safe_note = "--permission-mode acceptEdits --permission-prompts none (edits allowed; anything that would prompt is denied)"

    @property
    def skill(self) -> str:
        # Used in the worker contract: a Claude worker may have the dlg plugin installed, so forbid the family.
        return "the dlg:* delegation family"

    @property
    def bin_env(self) -> str:
        return "DLG_CLAUDE_BIN"

    def _flags(self, parser: argparse.ArgumentParser, inherit: bool) -> None:
        suffix = " (default: inherit)" if inherit else ""
        parser.add_argument("--model", type=model_id, required=not inherit,
                            help=f"model ID/alias selected by the user in Claude Code /model{suffix}")
        parser.add_argument("--effort", choices=EFFORTS, default=None if inherit else DEFAULT_EFFORT,
                            help=f"reasoning effort (default {DEFAULT_EFFORT}){suffix}")
        parser.add_argument("--max-budget-usd", type=float, default=None,
                            help="client-side spend cap per turn (claude --max-budget-usd)")

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        self._flags(parser, inherit=False)

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        self._flags(parser, inherit=True)

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        options = dict(previous or {})
        for key in ("model", "effort", "max_budget_usd"):
            if getattr(args, key, None) is not None:
                options[key] = getattr(args, key)
        if getattr(args, "name", None):
            options["name"] = args.name
        if not options.get("model"):
            raise SystemExit("No model recorded. Ask the user which Claude Code /model option to use, then pass --model.")
        options.setdefault("effort", DEFAULT_EFFORT)
        return options

    def command(self, binary, options, yolo, session_id, prompt_path, result_path):
        argv = [binary, "-p", "--output-format", "stream-json", "--verbose"]
        if options.get("model"):
            argv += ["--model", options["model"]]
        if options.get("effort"):
            argv += ["--effort", options["effort"]]
        argv += ["--permission-mode", "bypassPermissions"] if yolo else [
            "--permission-mode", "acceptEdits", "--permission-prompts", "none"]
        if options.get("max_budget_usd"):
            argv += ["--max-budget-usd", str(options["max_budget_usd"])]
        if session_id:
            argv += ["--resume", session_id]
        elif options.get("name"):
            argv += ["--name", f"dlg {options['name']}"]
        return scrubbed_argv(argv), prompt_path  # prompt on stdin avoids argv size limits

    def parse(self, event: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        kind, subtype = event.get("type"), event.get("subtype")
        if kind == "system" and subtype == "init":
            state.session_id = event.get("session_id") or state.session_id
            state.model = event.get("model") or state.model
            return [{"kind": "session", "text": f"session {state.session_id} ({state.model})"}]
        if kind == "system" and subtype == "api_retry":
            return [{"kind": "warning", "text": core.clip(
                f"API retry {event.get('attempt')}: {event.get('error')} {event.get('error_status') or ''}", 200)}]
        if kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            if isinstance(state, ClaudeTurnState):
                state.rate_info = info
            quota = quota_from(info)
            if quota:
                state.quota = quota
                return [{"kind": "warning", "text": quota["message"]}]
            return []
        if kind == "assistant":
            items: list[dict[str, str]] = []
            nested = bool(event.get("parent_tool_use_id"))
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text", "").strip() and not nested:
                    state.counters["messages"] += 1
                    state.final_text = block["text"]
                    state.last_step = "message"
                    items.append({"kind": "message", "text": core.clip(block["text"], 200)})
                elif block.get("type") == "tool_use":
                    items.extend(self._tool(block, state))
            return items
        if kind == "result":
            state.session_id = event.get("session_id") or state.session_id
            if isinstance(state, ClaudeTurnState):
                state.cost_usd = event.get("total_cost_usd")
            text = event.get("result")
            if event.get("is_error") or (subtype and subtype != "success"):
                state.outcome = "failed"
                state.error = core.clip(text or event.get("terminal_reason") or subtype or "error", 300)
                if text and HIT_LIMIT.search(str(text)) and not state.quota:
                    state.quota = {"exhausted": True, "message": core.clip(text, 300)}
                return [{"kind": "error", "text": state.error}]
            state.outcome = "success"
            if isinstance(text, str) and text.strip():
                state.final_text = text
            cost = event.get("total_cost_usd")
            return [{"kind": "result", "text": f"turn completed ({event.get('num_turns', '?')} turns"
                                               + (f", ~${cost:.4f}" if isinstance(cost, (int, float)) else "") + ")"}]
        return []

    def _tool(self, block: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        name = block.get("name") or "tool"
        data = block.get("input") or {}
        state.counters["tools"] += 1
        if name == "Bash":
            command = core.clip(data.get("command", ""), 160)
            state.last_step = f"running: {command}"
            return [{"kind": "command", "text": f"$ {command}"}]
        if name in FILE_TOOLS:
            state.counters["files"] += 1
            path = str(data.get("file_path") or data.get("notebook_path") or "file")
            state.last_step = "file change"
            return [{"kind": "files", "text": path}]
        if name == "TodoWrite":
            todos = data.get("todos") or []
            done = sum(1 for t in todos if isinstance(t, dict) and t.get("status") == "completed")
            current = next((t.get("content") for t in todos if isinstance(t, dict) and t.get("status") == "in_progress"), None)
            state.todo = f"{done}/{len(todos)} done" + (f"; now: {core.clip(current, 80)}" if current else "")
            return [{"kind": "todo", "text": state.todo}]
        state.last_step = name
        detail = data.get("description") or data.get("pattern") or data.get("url") or data.get("file_path") or ""
        return [{"kind": "tool", "text": core.clip(f"{name} {detail}".strip(), 160)}]

    def after_turn(self, binary, job_dir, turn, state):
        """Keep the last quota seen in the stream as the usage read; no separate quota API exists."""
        extra: dict[str, Any] = {}
        if isinstance(state, ClaudeTurnState):
            if state.cost_usd is not None:
                extra["cost_usd"] = state.cost_usd
            if state.rate_info:
                report = core.usage_report("claude", "rate_limit_event in a worker turn", rate_limits(state.rate_info),
                                           observed_at=core.iso(), job_id=job_dir.name)
                try:
                    core.record_usage(job_dir.parent, last_read=report)
                except OSError:
                    pass
        return extra

    def add_usage_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--probe", action="store_true",
                            help="send one billed request with the explicitly selected --model to read live limits")
        parser.add_argument("--model", type=model_id, help="user-selected model for --probe")

    def read_usage(self, binary: str, args: argparse.Namespace) -> dict[str, Any]:
        if not args.probe:
            raise core.UsageError("Claude Code has no non-interactive quota read; showing the limits last seen in a "
                                  "worker turn (last_read). Use --probe --model <model-id> only if the user authorizes a live request.")
        if not args.model:
            raise core.UsageError("--probe needs an explicit --model chosen by the user; no request was sent.")
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(core.provider_argv([binary, "-p", "--output-format", "stream-json", "--verbose", "--model", args.model,
                                   "--no-session-persistence", "--permission-prompts", "none", "--tools", ""]),
                                  input="Reply with exactly: OK", text=True, encoding="utf-8", capture_output=True, timeout=180,
                                  cwd=cwd, env=scrubbed_env())
        info, error = None, None
        for line in proc.stdout.splitlines():
            try:
                event = core.json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "rate_limit_event":
                info = event.get("rate_limit_info") or info
            elif event.get("type") == "result" and event.get("is_error"):
                error = event.get("result")
        if not info:
            raise core.UsageError(core.clip(error or proc.stderr or f"no rate_limit_event (exit {proc.returncode})", 300))
        quota = quota_from(info) or (
            {"exhausted": True, "message": core.clip(error, 300)} if error and HIT_LIMIT.search(error) else None)
        return core.usage_report("claude", "claude -p probe rate_limit_event", rate_limits(info),
                                 overage_status=info.get("overageStatus"), quota_error=quota)

    def doctor(self, binary: str) -> dict[str, Any]:
        report = super().doctor(binary)
        report["model_discovery"] = pick_model_hint()
        try:
            proc = subprocess.run(core.provider_argv([binary, "auth", "status"]), text=True, encoding="utf-8", capture_output=True, timeout=30,
                                  env=scrubbed_env())
            status = core.json.loads(proc.stdout or "{}")
            report["auth"] = {k: status.get(k) for k in ("loggedIn", "authMethod", "subscriptionType", "loginExpiresAt")
                              if k in status}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            report["auth_error"] = str(exc)
        return report


def main() -> int:
    refuse_inside_claude()
    adapter = ClaudeHeadlessAdapter()
    # The supervisor's parse state carries rate-limit info for after_turn.
    core.TurnState = ClaudeTurnState  # type: ignore[misc]
    return core.main(adapter, __file__)


if __name__ == "__main__":
    raise SystemExit(main())

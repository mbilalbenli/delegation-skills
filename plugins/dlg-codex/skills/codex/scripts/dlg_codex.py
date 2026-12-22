#!/usr/bin/env python3
"""Delegate bounded work to Codex CLI as monitored background workers."""
from __future__ import annotations

import argparse
import json
import subprocess
import pathlib
import sys
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dlg_core as core  # noqa: E402

DEFAULT_EFFORT = "medium"


class CodexAdapter(core.Adapter):
    cli = "codex"
    label = "Codex"
    binary = "codex"
    yolo_note = "--dangerously-bypass-approvals-and-sandbox"
    safe_note = "--sandbox workspace-write with Codex's normal approval policy"

    def _flags(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--skip-git-repo-check", action="store_true", default=None)
        parser.add_argument("--ignore-user-config", action="store_true", default=None)
        parser.add_argument("--ignore-rules", action="store_true", default=None)

    def _selection_flags(self, parser: argparse.ArgumentParser, fresh: bool) -> None:
        parser.add_argument("--model", required=fresh, help="exact catalog model ID (run models)")
        parser.add_argument("--effort", help="catalog effort; fresh default medium, continue inherits")
        self._flags(parser)

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        self._selection_flags(parser, True)

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        self._selection_flags(parser, False)

    def models(self, binary: str, cwd: str | None = None) -> list[dict[str, Any]]:
        return self._models(binary, cwd)

    def _models(self, binary: str, cwd: str | None = None, flags: dict | None = None) -> list[dict[str, Any]]:
        argv = [binary, "app-server"]
        # app-server does not accept exec-only ignore flags. Fail closed rather than
        # pretending its normal-config catalog verified a different provider config.
        if (flags or {}).get("ignore_user_config"):
            raise ValueError("--ignore-user-config cannot be catalog-validated; omit it")
        with core.JsonRpcStdio(argv, cwd=cwd) as rpc:
            rpc.request("initialize", {"clientInfo": {"name": "dlg_codex", "version": "2"}}, timeout=30)
            rpc.notify("initialized")
            models: dict[str, dict] = {}
            cursors: set[str] = set()
            cursor = None
            while True:
                params = {"includeHidden": False, "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                result = rpc.request("model/list", params, timeout=30)
                for row in result.get("data", []):
                    model = row.get("model")
                    if isinstance(model, str) and model and not row.get("hidden"):
                        efforts = [x.get("reasoningEffort") for x in row.get("supportedReasoningEfforts", []) or [] if isinstance(x, dict)]
                        models[model] = {"model": model, "efforts": sorted({v for v in efforts if isinstance(v, str) and v})}
                cursor = result.get("nextCursor")
                if not cursor:
                    break
                if cursor in cursors:
                    raise ValueError("model/list repeated a pagination cursor")
                cursors.add(cursor)
            return [models[k] for k in sorted(models)]

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        previous = previous or {}
        options = dict(previous)
        model = args.model if args.model is not None else previous.get("model")
        effort = args.effort if args.effort is not None else previous.get("effort") or DEFAULT_EFFORT
        if not model or not model.strip() or not effort.strip():
            raise SystemExit("choose an explicit --model from models and a non-empty effort")
        for key in ("skip_git_repo_check", "ignore_user_config", "ignore_rules"):
            if getattr(args, key) is not None:
                options[key] = bool(getattr(args, key))
        try:
            rows = self._models(self.find_binary(), getattr(args, "_dlg_workspace", None), options)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"model catalog unavailable: {exc}") from None
        row = next((r for r in rows if r["model"] == model), None)
        if not row:
            raise SystemExit(f"model {model!r} not available in the current catalog; run models and choose again")
        if effort not in row["efforts"]:
            raise SystemExit(f"{model!r} does not support effort {effort!r}; choose --effort from: "
                             + (", ".join(row["efforts"]) or "(no verified efforts)"))
        options.update(model=model, effort=effort)
        options.pop("tier", None)
        return options

    def command(self, binary, options, yolo, session_id, prompt_path, result_path):
        argv = [binary, "exec", "--json"]
        argv += ["--dangerously-bypass-approvals-and-sandbox"] if yolo else ["--sandbox", "workspace-write"]
        argv += ["-m", options["model"], "-c", f'model_reasoning_effort={json.dumps(options["effort"])}', "-o", str(result_path)]
        for key in ("skip_git_repo_check", "ignore_user_config", "ignore_rules"):
            if options.get(key):
                argv.append("--" + key.replace("_", "-"))
        if session_id:
            argv += ["resume", session_id]
        return argv + ["-"], prompt_path  # prompt on stdin avoids argv size limits

    def read_usage(self, binary: str, args: argparse.Namespace) -> dict[str, Any]:
        """`codex app-server` → account/rateLimits/read: live quota without a model request.

        Read-only. Never call account/rateLimitResetCredit/consume (spends a free reset) or
        account/sendAddCreditsNudgeEmail (sends mail) from here."""
        with core.JsonRpcStdio([binary, "app-server"]) as rpc:
            rpc.request("initialize", {"clientInfo": {"name": "dlg_codex", "version": "1"}}, timeout=60)
            rpc.notify("initialized")
            data = rpc.request("account/rateLimits/read")
        buckets = data.get("rateLimitsByLimitId") or {"codex": data.get("rateLimits") or {}}
        limits, credits = [], None
        for limit_id, bucket in buckets.items():
            scope = bucket.get("limitName") or bucket.get("limitId") or limit_id
            for slot in ("primary", "secondary"):
                window = bucket.get(slot)
                if isinstance(window, dict):
                    # resetsAt is Unix seconds; the window kind comes from windowDurationMins, not the slot name.
                    limits.append(core.usage_limit(scope, core.window_label(window.get("windowDurationMins")),
                                                   window.get("usedPercent"), core.epoch_iso(window.get("resetsAt"))))
            credits = credits or bucket.get("credits")
        main = data.get("rateLimits") or {}
        return core.usage_report(
            "codex", "codex app-server account/rateLimits/read", limits,
            plan=main.get("planType"), ordinary_usage_allowed=data.get("ordinaryUsageAllowed"),
            limit_reached=main.get("rateLimitReachedType"), spend_control_reached=main.get("spendControlReached"),
            credits={"has_credits": credits.get("hasCredits"), "balance": credits.get("balance")} if credits else None,
            reset_credits_available=(data.get("rateLimitResetCredits") or {}).get("availableCount"))

    def parse(self, event: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        kind = event.get("type")
        if kind == "thread.started":
            state.session_id = event.get("thread_id") or state.session_id
            return [{"kind": "session", "text": f"thread {state.session_id}"}]
        if kind in {"item.started", "item.completed"}:
            item = event.get("item") or {}
            itype = item.get("type")
            if itype == "command_execution":
                command = core.clip(item.get("command", ""), 160)
                if kind == "item.started":
                    state.last_step = f"running: {command}"
                    return [{"kind": "command", "text": f"$ {command}"}]
                state.counters["tools"] += 1
                code = item.get("exit_code")
                return [{"kind": "command", "text": f"exit {code}: {command}"}] if code not in (0, None) else []
            if kind != "item.completed":
                return []
            if itype in {"file_change", "file_changes"}:
                changes = item.get("changes") or []
                state.counters["files"] += max(1, len(changes))
                paths = ", ".join(str(c.get("path")) for c in changes[:4] if isinstance(c, dict))
                state.last_step = "file change"
                return [{"kind": "files", "text": paths or "files changed"}]
            if itype == "agent_message":
                state.counters["messages"] += 1
                state.final_text = item.get("text") or state.final_text
                state.last_step = "message"
                return [{"kind": "message", "text": core.clip(item.get("text", ""), 200)}]
            if itype == "todo_list":
                items = item.get("items") or []
                done = sum(1 for i in items if i.get("completed"))
                state.todo = f"{done}/{len(items)} done"
                return [{"kind": "todo", "text": state.todo}]
            if itype in {"mcp_tool_call", "web_search"}:
                state.counters["tools"] += 1
                state.last_step = itype
                return [{"kind": "tool", "text": core.clip(item.get("tool") or item.get("query") or itype, 160)}]
            if itype == "error":
                return [{"kind": "warning", "text": core.clip(item.get("message", ""), 200)}]
            return []
        if kind == "turn.completed":
            state.outcome = "success"
            usage = event.get("usage") or {}
            return [{"kind": "result", "text": f"turn completed ({usage.get('output_tokens', '?')} output tokens)"}]
        if kind == "turn.failed":
            state.outcome = "failed"
            error = event.get("error") or {}
            state.error = core.clip(error.get("message") if isinstance(error, dict) else error, 300)
            return [{"kind": "error", "text": state.error}]
        if kind == "error":
            state.error = core.clip(event.get("message") or event, 300)
            return [{"kind": "error", "text": state.error}]
        return []


if __name__ == "__main__":
    raise SystemExit(core.main(CodexAdapter(), __file__))

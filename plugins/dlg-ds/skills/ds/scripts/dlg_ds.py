#!/usr/bin/env python3
"""Delegate bounded work to OpenCode running an explicitly selected model as monitored background workers."""
from __future__ import annotations

import argparse
import json
from urllib.parse import quote
import pathlib
import subprocess
import sys
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dlg_core as core  # noqa: E402

DEFAULT_EFFORT = "medium"
PROVIDER_DEFAULT = "provider-default"

# OpenCode tools that modify files; drives the "files" progress counter.
WRITE_TOOLS = {"write", "edit", "patch", "multi_edit", "notebook_edit"}


class OpenCodeAdapter(core.Adapter):
    cli = "ds"
    label = "OpenCode"
    binary = "opencode"
    yolo_note = "--auto (auto-approve permissions that are not explicitly denied)"
    safe_note = "no --auto: permission prompts; unattended turns may stall until the idle timeout"

    def _common(self, parser: argparse.ArgumentParser, fresh: bool) -> None:
        parser.add_argument("--model", required=fresh, help="exact provider/model ID (run models)")
        parser.add_argument("--effort", help="model variant; fresh default medium, continue inherits")
        parser.add_argument("--agent", help="OpenCode agent name to use")

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        self._common(parser, fresh=True)

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        self._common(parser, fresh=False)

    def models(self, binary: str, cwd: str | None = None) -> list[dict[str, Any]]:
        proc = subprocess.run(core.provider_argv([binary, "api", "GET", "/api/model"]), cwd=cwd,
                              capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
        data = json.loads(proc.stdout).get("data")
        if not isinstance(data, list):
            raise ValueError("OpenCode did not return a model catalog; use a supported OpenCode 2.x")
        models = {}
        for row in data:
            if not isinstance(row, dict) or row.get("enabled") is not True:
                continue
            provider, model = row.get("providerID"), row.get("id") or row.get("modelID")
            if not (isinstance(provider, str) and provider and isinstance(model, str) and model):
                continue
            key = f"{provider}/{model}"
            variants = row.get("variants")
            if not isinstance(variants, list):
                # A missing schema is not evidence that the model lacks variants.
                continue
            ids = {v.get("id") for v in variants if isinstance(v, dict) and isinstance(v.get("id"), str)}
            models[key] = {"model": key, "efforts": sorted(ids)}
        return [models[k] for k in sorted(models)]

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        previous = previous or {}
        model = args.model if args.model is not None else previous.get("model")
        effort = args.effort if args.effort is not None else previous.get("effort") or DEFAULT_EFFORT
        if not model or "/" not in model or "#" in model or not effort.strip():
            raise SystemExit("choose an explicit --model provider/model (no #variant) and a non-empty --effort")
        try:
            rows = self.models(self.find_binary(), getattr(args, "_dlg_workspace", None))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"model catalog unavailable: {exc}") from None
        row = next((r for r in rows if r["model"] == model), None)
        if not row:
            raise SystemExit(f"model {model!r} not enabled in the current catalog; run models and choose again")
        efforts = row["efforts"]
        if effort not in efforts and not (effort == PROVIDER_DEFAULT and not efforts):
            raise SystemExit(f"{model!r} does not support effort {effort!r}; choose --effort from: "
                             + (", ".join(efforts) or "provider-default (explicit, no variants advertised)"))
        return {"model": model, "effort": effort, "agent": args.agent or previous.get("agent")}

    def command(self, binary, options, yolo, session_id, prompt_path, result_path):
        model = options["model"]
        if options["effort"] != PROVIDER_DEFAULT:
            model += "#" + options["effort"]
        argv = [binary, "run", "--format", "json", "--standalone", "--archived", "--model", model]
        if options.get("agent"):
            argv += ["--agent", str(options["agent"])]
        if yolo:
            argv.append("--auto")
        if session_id:
            try:
                proc = subprocess.run(
                    core.provider_argv([binary, "api", "GET", "/api/session/" + quote(session_id, safe="")]),
                    capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
                )
                data = json.loads(proc.stdout)
                row = data.get("data", data)
                if row.get("id") != session_id or not isinstance(row.get("directory"), str) or (
                    pathlib.Path(row["directory"]).resolve() != pathlib.Path.cwd().resolve()
                ):
                    raise ValueError("session identity or workspace does not match")
            except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
                raise ValueError(f"Cannot verify the recorded OpenCode session before resuming: {exc}") from None
            argv += ["--session", session_id]
        return argv, prompt_path

    def parse(self, event: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        kind = event.get("type")
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        session_id = event.get("sessionID")
        if session_id and state.session_id and session_id != state.session_id:
            return []  # subordinate session updates are not this turn's reply
        if kind == "step_start":
            if session_id and not state.session_id:
                state.session_id = session_id
                return [{"kind": "session", "text": f"session {session_id}"}]
            return []
        if kind == "text":
            text = part.get("text")
            if text:
                state.counters["messages"] += 1
                message = part.get("messageID")
                part_id = part.get("id")
                if isinstance(message, str) and isinstance(part_id, str):
                    messages = getattr(state, "opencode_messages", {})
                    parts = messages.setdefault(message, {})
                    parts[part_id] = parts.get(part_id, "") + text
                    state.opencode_messages = messages
                    state.final_text = "".join(next(reversed(messages.values())).values())
                else:
                    state.final_text = text
                state.last_step = "message"
                return [{"kind": "message", "text": core.clip(text, 200)}]
            return []
        if kind == "tool_use":
            tool = part.get("tool") or "tool"
            state.counters["tools"] += 1
            st = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = st.get("input") if isinstance(st.get("input"), dict) else {}
            if tool in WRITE_TOOLS:
                state.counters["files"] += 1
                state.last_step = "file change"
                path = inp.get("file_path") or inp.get("filePath") or inp.get("path") or tool
                return [{"kind": "files", "text": str(path)}]
            if tool in ("shell", "bash"):
                cmd = str(inp.get("command") or "")
                state.last_step = "command"
                return [{"kind": "command", "text": f"$ {core.clip(cmd, 160)}"}]
            state.last_step = f"tool {tool}"
            if st.get("status") == "error":
                err = st.get("error") or st.get("output") or ""
                return [{"kind": "tool", "text": f"{tool} error: {core.clip(str(err), 160)}"}]
            return [{"kind": "tool", "text": tool}]
        if kind == "step_finish":
            reason = part.get("reason")
            if reason == "stop":
                state.outcome = "success"
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                return [{"kind": "result", "text": f"step finished ({tokens.get('output', '?')} output tokens)"}]
            if reason == "tool-calls":
                return []
            state.outcome = "failed"
            state.error = f"opencode step finished with reason {reason!r}"
            return [{"kind": "error", "text": state.error}]
        if kind == "error":
            err = event.get("error") or event.get("message") or ""
            state.outcome = "failed"
            state.error = core.clip(str(err), 300)
            return [{"kind": "error", "text": state.error}]
        return []

if __name__ == "__main__":
    raise SystemExit(core.main(OpenCodeAdapter(), __file__))

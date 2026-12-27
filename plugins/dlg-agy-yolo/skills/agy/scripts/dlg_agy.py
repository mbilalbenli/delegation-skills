#!/usr/bin/env python3
"""Delegate bounded work to Antigravity CLI (agy) as monitored background workers."""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dlg_core as core  # noqa: E402

MAX_PROMPT_BYTES = 120_000  # agy takes the prompt as one argv entry (Linux MAX_ARG_STRLEN is 128 KiB)
# agy <1.2.6 reads `--print-timeout 0` literally (and defaults to 5m); 1.2.6+ treats 0 as unlimited.
# An explicit long deadline means "no agy deadline" on every version; dlg's idle timeout stops the turn.
PRINT_TIMEOUT = "720h"
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
EFFORT_SUFFIX = re.compile(r"-(none|low|medium|high|xhigh|max)$")
DEFAULT_EFFORT = "medium"


class AgyAdapter(core.Adapter):
    cli = "agy"
    label = "Antigravity"
    binary = "agy"
    yolo_note = "--dangerously-skip-permissions (auto-approve every tool call)"
    safe_note = "normal agy permission prompts; unattended turns may stall until the idle timeout"

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        self._options(parser, inherit=False)

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        self._options(parser, inherit=True)

    @staticmethod
    def _options(parser: argparse.ArgumentParser, inherit: bool) -> None:
        parser.add_argument("--model", required=not inherit,
                            help="user-selected model id or family from `agy models`")
        parser.add_argument("--effort", choices=[*EFFORTS, "provider-default"],
                            help="reasoning effort (medium by default; inherited on the same model)")
        parser.add_argument("--agent", help="agy agent name")
        parser.add_argument("--sandbox", action=argparse.BooleanOptionalAction, default=None,
                            help="enable agy terminal sandbox restrictions")

    def catalog(self, binary: str) -> dict[str, str]:
        try:
            proc = subprocess.run(core.provider_argv([binary, "models"]), stdin=subprocess.DEVNULL,
                                  text=True, encoding="utf-8", capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"Cannot read agy model catalog: {exc}") from exc
        if proc.returncode != 0:
            raise SystemExit("Cannot read agy model catalog; run agy models and check provider login.")
        models = {}
        for line in proc.stdout.splitlines():
            slug, sep, label = line.partition("\t")
            if sep and re.fullmatch(r"[a-zA-Z0-9_.:/-]+", slug.strip()) and label.strip():
                models[slug.strip()] = label.strip()
        if not models:
            raise SystemExit("No recognized entries from agy models; no worker was launched.")
        return models

    def models(self, binary: str, cwd: str | None = None) -> list[dict[str, Any]]:
        return [{"model": slug, "label": label, "effort": match[1] if (match := EFFORT_SUFFIX.search(slug)) else None}
                for slug, label in self.catalog(binary).items()]

    def model_efforts(self, binary: str, model: str) -> tuple[str, ...] | None:
        """Read-only provider slash command. None means unknown, () confirmed fixed."""
        try:
            result = subprocess.run(core.provider_argv(
                [binary, "--print", "/effort", "--model", model, "--output-format", "json"]),
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=25)
        except (OSError, subprocess.SubprocessError):
            return None

        def read(value):
            if isinstance(value, dict):
                if value.get("adjustable") is False or value.get("is_adjustable") is False:
                    return ()
                for key in ("available", "levels", "availableLevels", "available_levels", "availableEfforts",
                            "available_efforts", "supported_efforts", "tiers", "available_tiers"):
                    levels = value.get(key)
                    if isinstance(levels, list):
                        recognized = tuple(level for level in levels if isinstance(level, str) and level in EFFORTS)
                        if recognized:
                            return recognized
                for key in ("result", "response", "effort", "data"):
                    found = read(value.get(key))
                    if found is not None:
                        return found
            elif isinstance(value, str):
                if re.search(r"not adjustable|isn.t adjustable|fixed (?:reasoning )?(?:effort|budget)", value, re.I):
                    return ()
                match = re.search(r"available(?: effort)?(?: tiers| levels)?\s*:\s*([^\r\n]+)", value, re.I)
                if match:
                    found = tuple(item for item in re.findall(r"[a-z]+", match[1].lower()) if item in EFFORTS)
                    if found:
                        return found
            return None

        if result.returncode != 0:
            return None
        try:
            parsed = core.json.loads(result.stdout)
        except ValueError:
            parsed = result.stdout
        return read(parsed)

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        previous = previous or {}
        requested = args.model or previous.get("requested_model") or previous.get("model")
        if not requested:
            raise SystemExit("Select a model from `agy models` and pass --model; no implicit model.")
        suffix = EFFORT_SUFFIX.search(requested)
        inherited = previous.get("effort") or previous.get("effective_effort")
        if args.model:
            effort = args.effort or (suffix[1] if suffix else DEFAULT_EFFORT)
        else:
            effort = args.effort or inherited or (suffix[1] if suffix else DEFAULT_EFFORT)
        base = EFFORT_SUFFIX.sub("", requested)
        catalog = self.catalog(self.find_binary() or self.binary)
        if requested not in catalog and not any(EFFORT_SUFFIX.sub("", item) == base for item in catalog):
            raise SystemExit(f"Model {requested!r} is not available; run agy models and choose a listed model.")
        candidate = f"{base}-{effort}"
        available_efforts = [level for level in EFFORTS if f"{base}-{level}" in catalog]
        if candidate in catalog:
            selected, separate_effort = candidate, None
        elif base in catalog:
            tiers = self.model_efforts(self.find_binary() or self.binary, base)
            if tiers is not None and effort in tiers:
                selected, separate_effort = base, effort
            elif tiers == () and effort == "provider-default":
                selected, separate_effort = base, None
            else:
                options = ", ".join(dict.fromkeys([*available_efforts, *(tiers or ())]))
                if tiers == ():
                    options = options or "provider-default (explicit, fixed budget)"
                raise SystemExit(f"Model {base!r} does not advertise effort {effort!r}; "
                                 f"choose from {options or 'the model tier list in agy /effort'}.")
        elif available_efforts:
            raise SystemExit(f"Model {base!r} does not expose the requested effort {effort!r}; "
                             f"choose one of {', '.join(available_efforts)}.")
        else:
            raise SystemExit(f"agy does not advertise supported efforts for {base!r}; "
                             "choose a model with a matching advertised effort.")
        return {"requested_model": requested, "model": selected, "effort": separate_effort,
                "effective_effort": effort, "agent": args.agent or previous.get("agent"),
                "sandbox": args.sandbox if args.sandbox is not None else
                (not args.yolo if getattr(args, "yolo", None) is not None else previous.get("sandbox", False))}

    def command(self, binary, options, yolo, session_id, prompt_path, result_path):
        prompt = prompt_path.read_text(encoding="utf-8")
        if len(prompt.encode()) > MAX_PROMPT_BYTES:
            raise SystemExit(f"prompt exceeds {MAX_PROMPT_BYTES} bytes; point agy at a file in the workspace instead")
        argv = [binary, "--print", prompt, "--output-format", "stream-json", "--print-timeout", PRINT_TIMEOUT]
        if yolo:
            argv.append("--dangerously-skip-permissions")
        if options.get("sandbox"):
            argv.append("--sandbox")
        for key in ("model", "effort", "agent"):
            if options.get(key):
                argv += [f"--{key}", str(options[key])]
        if session_id:
            argv += ["--conversation", session_id]
        return argv, None

    def parse(self, event: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        kind = event.get("event")
        if kind == "init":
            init = event.get("init") or {}
            state.session_id = event.get("conversation_id") or state.session_id
            state.model = init.get("model") or state.model
            return [{"kind": "session", "text": f"conversation {state.session_id} ({init.get('permission_mode')})"}]
        if kind == "step_update":
            step = event.get("step_update") or {}
            state.session_id = step.get("conversation_id") or state.session_id
            if step.get("state") != "DONE":
                return []
            step_type = step.get("step_type") or "step"
            tool = step.get("tool_name")
            if step_type == "user_input":
                return []
            if tool:
                state.counters["tools"] += 1
                if "edit" in tool or "write" in tool or "replace" in tool:
                    state.counters["files"] += 1
                state.last_step = f"tool {tool}"
                error = (step.get("tool_info") or {}).get("error") if isinstance(step.get("tool_info"), dict) else None
                return [{"kind": "tool", "text": f"{tool}" + (f" error: {core.clip(error, 160)}" if error else "")}]
            if step_type == "agent_response":
                state.counters["messages"] += 1
            state.last_step = step_type
            return [{"kind": "step", "text": step_type}]
        if kind == "result":
            result = event.get("result") or {}
            state.session_id = result.get("conversation_id") or state.session_id
            state.final_text = result.get("response") or state.final_text
            status = result.get("status")
            state.outcome = "success" if status == "SUCCESS" else "failed"
            if status != "SUCCESS":
                state.error = f"agy status {status}: {result.get('error') or ''}".strip()
            return [{"kind": "result", "text": f"{status} after {result.get('num_turns')} turns"}]
        return []

    def read_usage(self, binary: str, args: argparse.Namespace) -> dict[str, Any]:
        """`agy --print /usage`: a local slash command, no model request, no conversation."""
        try:
            proc = subprocess.run(core.provider_argv([binary, "--print", "/usage", "--output-format", "stream-json",
                                   "--print-timeout", "120s"]), stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, encoding="utf-8", timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            raise core.UsageError(f"agy /usage failed: {exc}")
        data = None
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            body = event.get("command") or (event.get("result") or {}).get("command") or {}
            if body.get("name") == "usage" and isinstance(body.get("data"), dict):
                data = body["data"]
        if data is None:
            raise core.UsageError(f"agy /usage returned no usage data (exit {proc.returncode}): "
                                  + core.clip(proc.stderr or proc.stdout, 300))
        limits = []
        for group in data.get("groups") or []:
            models = re.sub(r"^Models within this group:\s*", "", group.get("description") or "") or None
            for bucket in group.get("buckets") or []:
                fraction = bucket.get("remaining_fraction")
                used = None if fraction is None else 100 - float(fraction) * 100
                limits.append(core.usage_limit(group.get("name") or "agy", bucket.get("window"), used,
                                               bucket.get("reset_time"), models=models,
                                               detail=bucket.get("description")))
        return core.usage_report("agy", "agy --print /usage", limits)

    def doctor(self, binary: str) -> dict[str, Any]:
        report = super().doctor(binary)
        try:
            models = self.catalog(binary)
            report["models"] = [{"model": slug, "label": label} for slug, label in models.items()]
            report["default_effort"] = DEFAULT_EFFORT
        except SystemExit as exc:
            report["models_error"] = str(exc)
        return report


if __name__ == "__main__":
    raise SystemExit(core.main(AgyAdapter(), __file__))

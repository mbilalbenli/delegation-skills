#!/usr/bin/env python3
"""Delegate bounded work to Muse Code as monitored background workers."""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dlg_core as core  # noqa: E402

DEFAULT_MAX_MODEL_STEPS = 80
UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\b")
EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
DEFAULT_EFFORT = "medium"
EFFORT_FALLBACK_RE = re.compile(r"reasoning effort (\S+) is not available[^\n]*?using (\S+)")
PROBE_PROMPT = "Reply with the single word OK. Do not use tools."


def catalog_row(catalog: list[dict[str, Any]], model: str) -> dict[str, Any] | None:
    return next((row for row in catalog if row.get("modelId") == model), None)


class MuseAdapter(core.Adapter):
    cli = "muse"
    label = "Muse Code"
    binary = "muse"
    yolo_note = "muse --yolo (no approvals, no sandbox, workspace trusted for the run)"
    safe_note = "native Muse approvals and sandbox; no workspace trust override"

    def _common(self, parser: argparse.ArgumentParser, inherit: bool) -> None:
        parser.add_argument("--max-model-steps", type=int, default=None,
                            help=f"Muse model-step budget (default {DEFAULT_MAX_MODEL_STEPS}"
                                 + (", inherited" if inherit else "") + ")")
        parser.add_argument("--model", required=not inherit,
                            help="user-selected Muse model ID from the provider catalog")
        parser.add_argument("--effort", choices=EFFORTS,
                            help="reasoning effort (medium by default; inherited on the same model)")

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        self._common(parser, inherit=False)

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        self._common(parser, inherit=True)
        parser.add_argument("--allow-workspace-switch", action="store_true")

    def catalog(self) -> list[dict[str, Any]]:
        """`muse serve` → model/list (no model request); [] when it cannot be read."""
        binary = self.find_binary()
        if not binary:
            return []
        try:
            with tempfile.TemporaryDirectory(prefix="dlg-muse-models-") as cwd, core.JsonRpcStdio(
                    [binary, "serve", "--no-session-log", "--disable-shell", "--disable-write"], cwd=cwd) as rpc:
                rpc.request("initialize", {"clientInfo": {"name": "dlg_muse", "version": "1"}}, timeout=30)
                rpc.notify("initialized")
                return rpc.request("model/list", timeout=30).get("models") or []
        except (core.UsageError, OSError):
            return []

    def models(self, binary: str, cwd: str | None = None) -> list[dict[str, Any]]:
        catalog = self.catalog()
        if catalog:
            return [{"model": row["modelId"], "efforts": row["variants"] if isinstance(row.get("variants"), list) else None}
                    for row in catalog if isinstance(row, dict) and isinstance(row.get("modelId"), str)]
        proc = subprocess.run(core.provider_argv([binary, "--list-models"]), cwd=cwd, stdin=subprocess.DEVNULL,
                              text=True, encoding="utf-8", capture_output=True, timeout=30, check=True)
        ids = [line.strip() for line in proc.stdout.splitlines() if re.fullmatch(r"[a-zA-Z0-9_.:/-]+", line.strip())]
        if not ids:
            raise ValueError("Muse did not return a readable model list.")
        return [{"model": item, "efforts": None} for item in ids]

    def check_effort(self, model: str, effort: str, catalog: list[dict[str, Any]]) -> None:
        if not catalog:
            raise SystemExit("Cannot read Muse's model/effort catalog; check the CLI and provider login.")
        row = catalog_row(catalog, model)
        if not row:
            raise SystemExit(f"Model {model!r} is not available. Choose a listed entry from `models`.")
        variants = row.get("variants")
        if not isinstance(variants, list) or any(not isinstance(v, str) for v in variants):
            raise SystemExit(f"Muse did not advertise known effort tiers for {model!r}; "
                             "verify in Muse and choose a model with a supported tier.")
        if effort not in variants:
            available = ", ".join(variants) if variants else "no explicit efforts advertised"
            raise SystemExit(f"Effort {effort!r} is unsupported for {model!r}; catalog: {available}.")

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        previous = previous or {}
        model = args.model or previous.get("model")
        if not model:
            raise SystemExit("Select a Muse model from `models` and pass --model; no implicit model.")
        effort = args.effort or (previous.get("effort") if not args.model else None) or DEFAULT_EFFORT
        self.check_effort(model, effort, self.catalog())
        return {"max_model_steps": args.max_model_steps or previous.get("max_model_steps") or DEFAULT_MAX_MODEL_STEPS,
                "model": model, "effort": effort,
                "allow_workspace_switch": bool(getattr(args, "allow_workspace_switch", False))}

    def command(self, binary, options, yolo, session_id, prompt_path, result_path):
        argv = [binary, "exec", "--json"]
        if yolo:
            argv.append("--yolo")
        argv += ["--max-model-steps", str(options.get("max_model_steps") or DEFAULT_MAX_MODEL_STEPS)]
        # muse exec rejects --flag=value; flag and value must be separate argv entries.
        if options.get("model"):
            argv += ["--model", str(options["model"])]
        if options.get("effort"):
            argv += ["--reasoning-effort", str(options["effort"])]
        if session_id:
            argv += ["--session-id", session_id]
            if options.get("allow_workspace_switch"):
                argv.append("--allow-workspace-switch")
            # Resumed turns take the follow-up as a positional prompt, as in the documented headless form.
            return argv + [prompt_path.read_text(encoding="utf-8")], None
        return argv + ["--prompt-file", str(prompt_path)], None

    def parse(self, event: dict[str, Any], state: core.TurnState) -> list[dict[str, str]]:
        stream = event.get("stream")
        if isinstance(stream, dict) and stream.get("kind") == "session" and not state.session_id:
            match = UUID_RE.search(str(stream.get("id", "")))
            if match:
                state.session_id = match.group(0)
        kind = str(event.get("payload_type") or "")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if kind == "run.model.configured":
            state.model = payload.get("model_id") or state.model
            return [{"kind": "session", "text": f"session {state.session_id} model {state.model}"}]
        if kind == "tool.result":
            facts = payload.get("correlation_facts") or {}
            tool = facts.get("tool_name") or "tool"
            state.counters["tools"] += 1
            if any(word in tool for word in ("write", "edit", "patch", "replace")):
                state.counters["files"] += 1
            state.last_step = f"tool {tool}"
            outcome = facts.get("outcome")
            return [{"kind": "tool", "text": tool + (f" ({outcome})" if outcome and outcome != "success" else "")}]
        if kind == "todo.snapshot.updated":
            items = (payload.get("facts") or {}).get("items") or []
            done = sum(1 for i in items if i.get("status") == "completed")
            active = next((i.get("text") for i in items if i.get("status") == "in_progress"), None)
            state.todo = f"{done}/{len(items)} done" + (f"; now: {core.clip(active, 120)}" if active else "")
            return [{"kind": "todo", "text": state.todo}]
        if kind == "task.lifecycle.failed":
            reason = (payload.get("event") or {}).get("reason")
            state.quota = state.quota or core.quota_hint(reason)
            return [{"kind": "warning", "text": f"task failed: {core.clip(reason, 160)}"}] if reason else []
        if kind.startswith("run.terminal."):
            terminal = payload.get("terminal") or kind.rsplit(".", 1)[-1]
            state.final_text = payload.get("text") or state.final_text
            state.outcome = "success" if terminal == "completed" else "failed"
            if state.outcome == "failed":
                state.error = f"muse run {terminal}: {payload.get('reason') or ''}".strip()
            return [{"kind": "result", "text": f"run {terminal}"}]
        return []

    def doctor(self, binary: str) -> dict[str, Any]:
        report = super().doctor(binary)
        catalog = self.catalog()
        report.update(default_effort=DEFAULT_EFFORT,
                      models=[{"model": row.get("modelId"), "efforts": row.get("variants")}
                              for row in catalog])
        if not catalog:
            report["models_error"] = "No model list returned; check Muse CLI and provider login."
        return report

    def add_usage_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--probe", action="store_true",
                            help="if the fresh host has observed nothing, send one tiny model request "
                                 "(costs a little quota) so the provider reports usage")
        parser.add_argument("--model", help="explicit model ID for the optional paid probe")

    def read_usage(self, binary: str, args: argparse.Namespace) -> dict[str, Any]:
        """`muse serve` → usage/read; only filled after this host made a model request (--probe)."""
        if args.probe and not args.model:
            raise core.UsageError("An explicit user-selected --model is required for --probe.")
        if args.probe:
            self.check_effort(args.model, DEFAULT_EFFORT, self.catalog())
        with tempfile.TemporaryDirectory(prefix="dlg-muse-usage-") as cwd, core.JsonRpcStdio(
                [binary, "serve", "--no-session-log", "--disable-shell", "--disable-write"]
                + (["--model", args.model] if args.model else []), cwd=cwd) as rpc:
            rpc.request("initialize", {"clientInfo": {"name": "dlg_muse", "version": "1"}}, timeout=60)
            rpc.notify("initialized")
            usage = rpc.request("usage/read").get("usage")
            quota = None
            if not usage and args.probe:
                session = rpc.request("session/start", {"commandId": core.uuid7(), "workspaceRoot": cwd,
                                                        "approvalMode": "denyUnmatched"}, timeout=60)
                session_id = (session.get("session") or {}).get("sessionId") or (session.get("session") or {}).get("id")
                rpc.request("turn/start", {"commandId": core.uuid7(), "sessionId": session_id,
                                           "input": [{"type": "text", "text": PROBE_PROMPT}],
                                           "reasoningEffort": DEFAULT_EFFORT}, timeout=60)
                done = rpc.wait_for("turn/completed", timeout=180) or {}
                if done.get("terminal") != "completed":
                    error = done.get("error") or {}
                    quota = core.quota_hint(error.get("message") or done.get("reason")) or {
                        "probe_failed": core.clip(error.get("message") or done.get("reason") or done, 300)}
                usage = rpc.request("usage/read").get("usage")
        limits = []
        if usage:
            window, weekly = usage.get("window") or {}, usage.get("weekly") or {}
            limits = [core.usage_limit("subscription", core.window_label(window.get("windowDurationMins")) or "window",
                                       window.get("usedPercent"), core.epoch_iso(window.get("resetsAtMs"), millis=True)),
                      core.usage_limit("subscription", "weekly", weekly.get("usedPercent"),
                                       core.epoch_iso(weekly.get("resetsAtMs"), millis=True))]
        note = None if usage or args.probe else ("muse reports usage only after a model request on the same "
                                                 "host; pass --probe, or rely on quota errors from worker turns")
        return core.usage_report("muse", "muse serve usage/read" + (" after probe" if args.probe else ""), limits,
                                 tier=(usage or {}).get("tier"),
                                 observed_at=core.epoch_iso((usage or {}).get("observedAtMs"), millis=True),
                                 quota_error=quota, note=note)

    def after_turn(self, binary: str, job_dir: pathlib.Path, turn: dict[str, Any], state: core.TurnState) -> dict[str, Any]:
        """Record provider-side effort mismatch as a failed request; then best-effort export."""
        extra: dict[str, Any] = {}
        stderr = job_dir / f"turn-{int(turn['turn']):03d}.stderr.log"
        try:
            fallback = EFFORT_FALLBACK_RE.search(stderr.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            fallback = None
        if fallback:
            requested, used = fallback.groups()
            state.outcome = "failed"
            state.error = f"Provider substituted effort {used.rstrip('.,;')!r} for {requested!r}; result not accepted."
            extra["effort_fallback"] = {"requested": requested, "used": used.rstrip(".,;")}
            core.append_progress(job_dir, int(turn["turn"]), [{"kind": "warning", "text": core.clip(fallback.group(0), 200)}])
        if not state.session_id:
            return extra
        out = job_dir / f"turn-{int(turn['turn']):03d}.export.json"
        try:
            proc = subprocess.run(core.provider_argv([binary, "export", "--session", state.session_id, "--out", str(out)]),
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            return {**extra, "export_error": str(exc)}
        if proc.returncode != 0:
            out.unlink(missing_ok=True)
            return {**extra, "export_error": core.clip(proc.stderr or f"exit {proc.returncode}", 300)}
        return {**extra, "export": str(out)}


if __name__ == "__main__":
    raise SystemExit(core.main(MuseAdapter(), __file__))

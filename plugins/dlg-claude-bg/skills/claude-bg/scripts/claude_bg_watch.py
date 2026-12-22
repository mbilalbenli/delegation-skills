#!/usr/bin/env python3
"""Run one dlg turn against a Claude Code background session and report it as JSON lines on stdout.

dlg's supervisor watches one child process that prints events until it exits. A `claude --bg` session lives
under Claude's own daemon instead, so this watcher is that child: it dispatches the prompt (fresh session, or
stop-then-resume of the job's session), then follows the session through `claude agents --json` (the supported
read-out) until it is done, failed, stopped or waiting for input. Detail lines and the final text come from
Claude's job files when present; they are best effort, as Claude documents those files as unstable.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
from typing import Any

import dlg_core as core

SCRUB_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
             "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_ENTRYPOINT",
             "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH")
BACKGROUNDED = re.compile(r"backgrounded\s*·\s*([0-9a-f]{6,})")
COPY = re.compile(r"started a copy as ([0-9a-f]{6,})")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MAX_PROMPT_BYTES = 120_000  # one argv string; Linux caps a single argument at 128 KiB


def env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}


def out(event: dict[str, Any]) -> None:
    print(json.dumps(event, ensure_ascii=True), flush=True)


def claude_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude")


def run(argv: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(core.provider_argv(argv), text=True, encoding="utf-8", capture_output=True, timeout=timeout, env=env(), stdin=subprocess.DEVNULL)


def agents(binary: str) -> list[dict[str, Any]]:
    proc = run([binary, "agents", "--json", "--all"])
    if proc.returncode != 0:
        raise RuntimeError(f"claude agents --json failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    rows = json.loads(proc.stdout or "[]")
    return rows if isinstance(rows, list) else []


def find(rows: list[dict[str, Any]], short: str | None = None, session: str | None = None) -> dict[str, Any] | None:
    for row in rows:
        if row.get("kind") != "background":
            continue
        if short and row.get("id") == short:
            return row
        if session and row.get("sessionId") == session:
            return row
    return None


def job_state(short: str) -> dict[str, Any]:
    try:
        return json.loads((claude_home() / "jobs" / short / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def transcript_text(session_id: str, cwd: str, hint: str | None) -> str | None:
    """Last top-level assistant text of the session transcript."""
    paths = [pathlib.Path(hint)] if hint else []
    paths.append(claude_home() / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / f"{session_id}.jsonl")
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("type") != "assistant" or entry.get("isSidechain"):
                continue
            content = (entry.get("message") or {}).get("content") or []
            text = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
            if text:
                return text
    return None


def last_timeline(short: str) -> dict[str, Any]:
    """Newest entry of Claude's per-session timeline ({at, state, detail, text}); {} when unreadable."""
    try:
        with open(claude_home() / "jobs" / short / "timeline.jsonl", "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 65536))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            return entry
    return {}


def epoch(value: Any) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def final_text(short: str, session_id: str, cwd: str) -> str | None:
    """The worker's own last reply (transcript), else Claude's summary of the outcome, else the timeline text."""
    state = job_state(short)
    text = transcript_text(session_id, cwd, state.get("linkScanPath"))
    if text:
        return text
    output = state.get("output")
    if isinstance(output, dict) and isinstance(output.get("result"), str) and output["result"].strip():
        return output["result"]
    return last_timeline(short).get("text") or None


def stop_and_settle(binary: str, session_id: str) -> None:
    """Stop the session if it is open and wait until Claude no longer tracks a process for it."""
    row = find(agents(binary), session=session_id)
    if not row:
        raise RuntimeError("recorded Claude background session is not present; no follow-up was launched")
    if row.get("state") != "stopped" or row.get("pid") is not None:
        stopped = run([binary, "stop", row["id"]])
        if stopped.returncode:
            raise RuntimeError("Claude rejected the stop request; no follow-up was launched")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        current = find(agents(binary), session=session_id)
        if not current or (current.get("state") == "stopped" and current.get("pid") is None):
            break
        time.sleep(1)
    else:
        raise RuntimeError("Claude did not confirm session stop; no follow-up was launched")
    time.sleep(float(os.environ.get("DLG_CLAUDE_BG_SETTLE", "2")))  # the daemon releases the session just after


def launch(argv: list[str]) -> tuple[str, str | None]:
    proc = run(argv, timeout=120)
    text = ANSI.sub("", (proc.stdout or "") + (proc.stderr or ""))
    if "not trusted" in text.lower():
        raise RuntimeError("workspace not trusted by Claude Code: open `claude` there once and accept the trust "
                           "prompt, or delegate with claude-headless instead")
    copy = COPY.search(text)
    match = copy or BACKGROUNDED.search(text)
    if proc.returncode != 0 or not match:
        raise RuntimeError(f"claude --bg failed (exit {proc.returncode}): {text.strip()[:400]}")
    return match.group(1), copy.group(1) if copy else None


def dispatch(args: argparse.Namespace, prompt: str) -> str:
    """Start or resume the background session; return its short id."""
    if not args.resume:
        argv = [args.binary, "--bg", "--name", args.name]
        if args.model:
            argv += ["--model", args.model]
        if args.effort:
            argv += ["--effort", args.effort]
        if args.permission_mode:
            argv += ["--permission-mode", args.permission_mode]
        return launch(argv + [prompt])[0]
    # A prompt is not delivered to an open session (working, waiting, or finished but still running); resuming
    # one starts a copy. Stop it first so the follow-up continues the same conversation under the same id.
    # Launch flags are kept by Claude from the first start.
    argv = [args.binary, "--resume", args.resume, "--bg", prompt]
    stop_and_settle(args.binary, args.resume)
    short, copy = launch(argv)
    if not copy:
        return short
    # Stop only the copy we just launched. Do not dispatch a second time or silently change the job's session.
    run([args.binary, "stop", copy])
    raise RuntimeError(
        f"Claude created a copy ({copy}) instead of resuming {args.resume}. "
        "The copy was sent a stop request; inspect its activity and the original session before retrying."
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--name", default="dlg")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--permission-mode")
    parser.add_argument("--resume")
    parser.add_argument("--wait-input", action="store_true")
    parser.add_argument("--track", action="store_true")
    args = parser.parse_args()
    poll = float(os.environ.get("DLG_CLAUDE_BG_POLL", "3"))
    prompt = pathlib.Path(args.prompt_file).read_text(encoding="utf-8")
    if len(prompt.encode()) > MAX_PROMPT_BYTES:
        out({"type": "error", "text": f"prompt is over {MAX_PROMPT_BYTES} bytes; shorten it or use claude-headless"})
        return 2

    short: dict[str, str | None] = {"id": None}

    def on_signal(signum, _frame):
        if short["id"]:
            try:
                result = run([args.binary, "stop", short["id"]], timeout=12)
                if result.returncode == 0:
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        row = find(agents(args.binary), short=short["id"])
                        if not row or (row.get("state") == "stopped" and row.get("pid") is None):
                            out({"type": "stopped", "text": f"stopped background session {short['id']}"})
                            sys.exit(128 + signum)
                        time.sleep(.25)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
        out({"type": "error", "text": "Background session stop could not be confirmed."})
        sys.exit(128 + signum)

    core.register_stop_signals(on_signal)
    stop_path = os.environ.get("DLG_TURN_STOP_FILE")

    try:
        if args.track:
            # Follow the job's live session again (e.g. after the user answered it in `claude attach`), sending nothing.
            current = find(agents(args.binary), session=args.resume) if args.resume else None
            if not current or current.get("state") == "stopped":
                raise RuntimeError("the job's background session is not live; continue the job with a task instead")
            short["id"] = current["id"]
            dispatched_at = 0.0  # anything the session already did counts
        else:
            dispatched_at = time.time() - 1
            short["id"] = dispatch(args, prompt)
        row, first_busy = None, False
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not row:
            row = find(agents(args.binary), short=short["id"])
            first_busy = bool(row and row.get("status") == "busy")
            if not row:
                time.sleep(1)
        if not row:
            raise RuntimeError(f"background session {short['id']} did not appear in `claude agents --json`")
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        out({"type": "error", "text": str(exc)})
        return 1

    sid, cwd = row.get("sessionId"), row.get("cwd") or os.getcwd()
    if args.resume and sid != args.resume:
        if short["id"] and sid:
            run([args.binary, "stop", short["id"]])
        out({"type": "error", "text": "Claude returned a different session identity; follow-up was not accepted."})
        return 1
    out({"type": "session", "session_id": sid, "short_id": short["id"], "name": row.get("name"),
         "attach": f"claude attach {short['id']}"})
    last: tuple[Any, ...] = ()
    misses = 0
    seen_busy = first_busy
    idle_polls = 0
    while True:
        if stop_path and pathlib.Path(stop_path).exists():
            on_signal(signal.SIGTERM, None)
        try:
            row = find(agents(args.binary), short=short["id"])
            misses = 0
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
            misses += 1
            if misses >= 5:
                out({"type": "error", "text": f"lost track of the session: {exc}"})
                return 1
            time.sleep(poll)
            continue
        if not row:
            out({"type": "error", "text": f"background session {short['id']} is no longer listed (removed?)"})
            return 1
        state, status, waiting = row.get("state"), row.get("status"), row.get("waitingFor")
        detail = job_state(short["id"])
        key = (state, status, waiting, detail.get("detail"), detail.get("needs"))
        if key != last:
            last = key
            out({"type": "state", "state": state, "status": status, "waiting_for": waiting,
                 "detail": detail.get("detail"), "needs": detail.get("needs")})
        elif status == "busy":
            out({"type": "tick", "tokens": detail.get("tokens")})
        if state in ("failed", "stopped"):
            out({"type": "error", "text": f"background session {state}: {detail.get('detail') or 'no detail'}"})
            return 1
        seen_busy = seen_busy or status == "busy"
        # Claude's state label lags or sticks at "working" after a turn ends, so the turn is over when the
        # session is idle again after this turn did something (busy seen, or a timeline entry since dispatch).
        noted = epoch(last_timeline(short["id"]).get("at"))
        acted = args.track or seen_busy or (noted is not None and noted >= dispatched_at)
        idle_polls = idle_polls + 1 if status == "idle" and acted else 0
        if (state == "blocked" or waiting) and (status != "busy") and acted:
            if args.wait_input:
                time.sleep(poll)
                continue
            needs = detail.get("needs") or waiting or "input"
            who = ("Only the user can approve it" if waiting and waiting != "input needed"
                   else "The user can answer it, or you can answer with `continue --task <answer>`")
            out({"type": "needs_input", "needs": needs, "waiting_for": waiting,
                 "text": f"NEEDS INPUT: {needs}\n{who}. The user opens the session with: claude attach {short['id']} "
                         f"(or `claude agents`). After they answer there, run `track` on this job to follow it again."})
            return 0
        if state == "done" or idle_polls >= 2:
            text = final_text(short["id"], sid, cwd)
            out({"type": "result", "text": text or "(the session finished without a readable final message; "
                                                   f"see `claude logs {short['id']}`)"})
            return 0
        time.sleep(poll)

if __name__ == "__main__":
    raise SystemExit(main())

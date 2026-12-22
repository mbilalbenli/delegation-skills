#!/usr/bin/env python3
"""Shared background-worker runtime for the dlg plugin delegation skills.

Every dlg skill ships an identical copy of this file next to its CLI adapter so
each skill stays independently installable. Edit all copies together; the
catalog tests reject drift.

Model: one job = one delegated conversation. Each turn runs one headless CLI
process under a detached supervisor. The supervisor records raw events,
normalized progress lines, a heartbeat and an activity clock. A turn is stopped
only when it shows no activity (no new output and no CPU use in its process
tree) for the idle timeout, or when an explicit opt-in max runtime is reached.
`usage` reads the delegate's subscription quota; quota failures seen in worker
turns are recorded on the turn and in the shared usage cache.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable

SCHEMA_VERSION = 1
DEFAULT_IDLE_TIMEOUT = "30m"
DEFAULT_WAIT = "9m"
DEFAULT_PRUNE_AGE = "14d"
CPU_ACTIVITY_SHARE = 0.05  # >=5% of one core during a poll interval counts as work
RUNNING_STATES = {"starting", "running"}
TERMINAL_STATES = {"completed", "failed", "timed_out", "stopped", "orphaned"}

WORKER_CONTRACT = """You are an external {label} worker delegated one bounded task by a lead agent.
Carry the task through to its stated done condition instead of only describing what could be done. Infer routine details from the repository and its instructions (AGENTS.md, CLAUDE.md, project rules); explicit task instructions take precedence. Make the authorized changes and run checks proportionate to them.
Do not invoke the {skill} skill or start another {skill} worker; your own native tools and built-in subagents are fine.
Respect the read-only or write boundary and any limits stated in the task. Do not perform destructive or irreversible external actions unless the task explicitly authorizes them.
If a decision would materially change the outcome, report the blocker precisely; otherwise decide locally and continue.
Final response: outcome, files changed or findings, checks actually run with results, and remaining blockers. Keep it concise and factual.

DELEGATED TASK
"""

FOLLOWUP_CONTRACT = """Continue the same delegated task as the external {label} worker. Inspect the current workspace state, apply this lead-agent follow-up, and keep working until it is satisfied or a concrete blocker prevents it. Do not invoke {skill} recursively. End with the same concise outcome / changes / checks / blockers report.

LEAD-AGENT FOLLOW-UP
"""


# ---------------------------------------------------------------- utilities

def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(value: dt.datetime | None = None) -> str:
    return (value or now()).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_duration(value: str | int | float) -> float:
    """Parse 90s / 30m / 6h / 14d (bare numbers are seconds). 0 disables a limit."""
    text = str(value).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    try:
        seconds = float(text[:-1]) * units[text[-1]] if text and text[-1] in units else float(text)
    except (ValueError, KeyError):
        raise argparse.ArgumentTypeError(f"invalid duration: {value}")
    if seconds < 0:
        raise argparse.ArgumentTypeError(f"duration must not be negative: {value}")
    return seconds


def human(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    seconds = int(max(0, seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def clip(text: Any, limit: int = 240) -> str:
    value = " ".join(str(text).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def emit(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_tail(path: pathlib.Path, lines: int, max_bytes: int = 262_144) -> list[str]:
    if lines <= 0 or not path.exists():
        return []
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes))
        text = fh.read().decode("utf-8", errors="replace")
    return text.splitlines()[-lines:]


def slug(value: str, limit: int = 32) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return text[:limit].strip("-") or "task"


def dir_size(path: pathlib.Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                total += item.stat().st_size
        except OSError:
            pass
    return total


# ------------------------------------------------------ process accounting

def _clock_ticks() -> float:
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (ValueError, OSError, AttributeError):
        return 100.0


def _parse_ps_time(value: str) -> float:
    days = 0
    if "-" in value:
        day, value = value.split("-", 1)
        days = int(day)
    parts = [float(p) for p in value.split(":")]
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return days * 86400 + seconds


def process_table() -> dict[int, tuple[int, int, float]]:
    """pid -> (ppid, pgid, cpu seconds incl. reaped children)."""
    table: dict[int, tuple[int, int, float]] = {}
    proc = pathlib.Path("/proc")
    if (proc / "self" / "stat").exists():
        ticks = _clock_ticks()
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "stat").read_text()
            except OSError:
                continue
            fields = raw[raw.rfind(")") + 2:].split()
            try:
                cpu = sum(int(fields[i]) for i in (11, 12, 13, 14)) / ticks
                table[int(entry.name)] = (int(fields[1]), int(fields[2]), cpu)
            except (IndexError, ValueError):
                continue
        return table
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,time="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return table
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), _parse_ps_time(parts[3]))
        except ValueError:
            continue
    return table


def process_tree(root_pid: int, table: dict[int, tuple[int, int, float]] | None = None) -> set[int]:
    """Processes in root_pid's group plus all descendants (also ones that left the group)."""
    table = table if table is not None else process_table()
    members = {pid for pid, (_, pgid, _) in table.items() if pgid == root_pid}
    if root_pid in table:
        members.add(root_pid)
    children: dict[int, list[int]] = {}
    for pid, (ppid, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    stack = list(members)
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in members:
                members.add(child)
                stack.append(child)
    return members


def tree_cpu(root_pid: int) -> tuple[float, int]:
    table = process_table()
    members = process_tree(root_pid, table)
    return sum(table[p][2] for p in members if p in table), len(members)


def kill_tree(root_pid: int, grace: float = 5.0) -> None:
    """SIGTERM then SIGKILL the process group and stray descendants of root_pid."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        targets = process_tree(root_pid)
        try:
            os.killpg(root_pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        for pid in targets:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == signal.SIGKILL:
            return
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and any(pid_alive(p) for p in process_tree(root_pid)):
            time.sleep(0.1)
        if not any(pid_alive(p) for p in process_tree(root_pid)):
            return


# -------------------------------------------------------------- adapter API

class TurnState:
    """Mutable parse state an adapter updates while reading a turn's events."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.final_text: str | None = None
        self.outcome: str | None = None  # "success" | "failed"
        self.error: str | None = None
        self.model: str | None = None
        self.counters: dict[str, int] = {"events": 0, "tools": 0, "files": 0, "messages": 0}
        self.last_step: str | None = None
        self.todo: str | None = None
        self.quota: dict[str, Any] | None = None  # set when the CLI reports an exhausted quota


class Adapter:
    """Base class; each dlg skill script subclasses it for one CLI."""

    cli = "cli"
    label = "CLI"
    binary = "cli"
    yolo_note = ""
    safe_note = ""

    @property
    def skill(self) -> str:
        return f"dlg:{self.cli}"

    @property
    def bin_env(self) -> str:
        return f"DLG_{self.cli.upper()}_BIN"

    def find_binary(self) -> str | None:
        return os.environ.get(self.bin_env) or shutil.which(self.binary)

    def add_start_args(self, parser: argparse.ArgumentParser) -> None:
        pass

    def add_continue_args(self, parser: argparse.ArgumentParser) -> None:
        pass

    def turn_options(self, args: argparse.Namespace, previous: dict[str, Any] | None) -> dict[str, Any]:
        return dict(previous or {})

    def command(self, binary: str, options: dict[str, Any], yolo: bool, session_id: str | None,
                prompt_path: pathlib.Path, result_path: pathlib.Path) -> tuple[list[str], pathlib.Path | None]:
        """Return argv and an optional file to feed on stdin."""
        raise NotImplementedError

    def parse(self, event: dict[str, Any], state: TurnState) -> list[dict[str, str]]:
        """Update state from one JSON event; return progress items {kind, text}."""
        return []

    def after_turn(self, binary: str, job_dir: pathlib.Path, turn: dict[str, Any], state: TurnState) -> dict[str, Any]:
        return {}

    def models(self, binary: str, cwd: str | None = None) -> list[dict[str, Any]]:
        raise ValueError("This adapter has no model discovery")

    def add_usage_args(self, parser: argparse.ArgumentParser) -> None:
        pass

    def read_usage(self, binary: str, args: argparse.Namespace) -> dict[str, Any]:
        """Return a usage_report(...) for the account the CLI is signed in to."""
        raise UsageError(f"{self.skill} cannot read subscription usage")

    def doctor(self, binary: str) -> dict[str, Any]:
        try:
            proc = subprocess.run([binary, "--version"], text=True, capture_output=True, timeout=20)
            return {"version": (proc.stdout or proc.stderr).strip()[:400], "version_exit_code": proc.returncode}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"version_error": str(exc)}


# ------------------------------------------------------------ usage / quota

QUOTA_WORDS = re.compile(r"quota|rate.?limit|usage limit|\b429\b", re.I)
RESET_AT = re.compile(r"resets? at (\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?)", re.I)


class UsageError(RuntimeError):
    pass


def epoch_iso(value: float | int | None, millis: bool = False) -> str | None:
    if value in (None, 0):
        return None
    return iso(dt.datetime.fromtimestamp(float(value) / (1000 if millis else 1), dt.timezone.utc))


def window_label(minutes: Any) -> str | None:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return None
    return {300: "5h", 10080: "weekly"}.get(minutes) or (f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m")


def usage_limit(scope: str, window: str | None, used_percent: float | None, resets_at: str | None,
                **extra: Any) -> dict[str, Any]:
    used = None if used_percent is None else round(float(used_percent))
    entry = {"scope": scope, "window": window, "used_percent": used,
             "remaining_percent": None if used is None else max(0, 100 - used), "resets_at": resets_at, **extra}
    return {k: v for k, v in entry.items() if v is not None}


def usage_report(cli: str, source: str, limits: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    """Normalized usage: every limit carries used/remaining percent and an ISO reset time."""
    known = [l for l in limits if "remaining_percent" in l]
    report: dict[str, Any] = {"cli": cli, "source": source, "read_at": iso(), "limits": limits}
    if known:
        tight = min(known, key=lambda l: l["remaining_percent"])
        report["lowest_remaining_percent"] = tight["remaining_percent"]
        report["exhausted"] = [f"{l['scope']} {l.get('window')}".strip() for l in known if l["remaining_percent"] <= 0]
    report.update({k: v for k, v in extra.items() if v is not None})
    return report


def quota_hint(text: Any) -> dict[str, Any] | None:
    """Recognize an exhausted-quota error ("... quota exhausted ... resets at <ISO>")."""
    text = str(text or "")
    if not QUOTA_WORDS.search(text):
        return None
    reset = RESET_AT.search(text)
    if not reset and not re.search(r"exhaust|exceed|reached|hit your", text, re.I):
        return None
    hint = {"exhausted": True, "message": clip(text, 300)}
    if reset:
        hint["resets_at"] = reset.group(1)
    return hint


def usage_cache(root: pathlib.Path) -> pathlib.Path:
    return root / "usage.json"


def record_usage(root: pathlib.Path, **fields: Any) -> dict[str, Any]:
    """Merge fields (`last_read` and/or `last_quota_error`) into the per-CLI usage cache."""
    path = usage_cache(root)
    try:
        cache = read_json(path)
    except (OSError, json.JSONDecodeError):
        cache = {}
    cache.update(fields)
    atomic_write_json(path, cache)
    return cache


def uuid7() -> str:
    value = (int(time.time() * 1000) << 80) | (0x7 << 76) | (random.getrandbits(12) << 64) \
        | (0b10 << 62) | random.getrandbits(62)
    text = f"{value:032x}"
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:]}"


class JsonRpcStdio:
    """Minimal newline-delimited JSON-RPC client for `codex app-server` / `muse serve`."""

    def __init__(self, argv: list[str], cwd: str | None = None):
        self.proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        self.inbox: queue.Queue = queue.Queue()
        self.notifications: list[dict[str, Any]] = []
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                self.inbox.put(msg)
        self.inbox.put(None)

    def send(self, message: dict[str, Any]) -> None:
        try:
            self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise UsageError(f"server closed its input: {exc}")

    def _next(self, deadline: float) -> dict[str, Any]:
        try:
            msg = self.inbox.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise UsageError("timed out waiting for the server")
        if msg is None:
            raise UsageError(f"server exited (code {self.proc.poll()})")
        if "method" in msg and "id" not in msg:
            self.notifications.append(msg)
        return msg

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30) -> dict[str, Any]:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params if params is not None else {}})
        deadline = time.monotonic() + timeout
        while True:
            msg = self._next(deadline)
            if msg.get("id") == self.next_id and "method" not in msg:
                if msg.get("error"):
                    raise UsageError(f"{method}: {clip(json.dumps(msg['error']), 300)}")
                return msg.get("result") or {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.send({"method": method, "params": params if params is not None else {}})

    def wait_for(self, method: str, timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        seen = len(self.notifications)
        while True:
            for msg in self.notifications[seen:]:
                if msg.get("method") == method:
                    return msg.get("params") or {}
            seen = len(self.notifications)
            self._next(deadline)

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            kill_tree(self.proc.pid, grace=2.0)
            self.proc.wait()

    def __enter__(self) -> "JsonRpcStdio":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


# ------------------------------------------------------------ state layout

def state_home() -> pathlib.Path:
    explicit = os.environ.get("DLG_STATE_HOME")
    if explicit:
        return pathlib.Path(explicit).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    return pathlib.Path(xdg).expanduser() / "dlg-v2" if xdg else pathlib.Path.home() / ".local" / "state" / "dlg-v2"


def resolve_root(adapter: Adapter, explicit: str | None) -> pathlib.Path:
    """Job root for one CLI: <state-home>/<cli>; falls back to $TMPDIR when unwritable."""
    if explicit:
        root = pathlib.Path(explicit).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root
    root = state_home() / adapter.cli
    try:
        root.mkdir(parents=True, exist_ok=True)
        if os.access(root, os.W_OK | os.X_OK):
            return root.resolve()
    except OSError:
        pass
    fallback = pathlib.Path(os.environ.get("TMPDIR") or "/tmp") / f"dlg-state-{os.getuid()}" / adapter.cli
    print(f"{adapter.skill}: warning: {root} is not writable; using {fallback}", file=sys.stderr)
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback.resolve()


def turn_files(job_dir: pathlib.Path, turn: int) -> dict[str, pathlib.Path]:
    prefix = job_dir / f"turn-{turn:03d}"
    return {
        "prompt": prefix.with_suffix(".prompt.md"),
        "events": prefix.with_suffix(".events.jsonl"),
        "stderr": prefix.with_suffix(".stderr.log"),
        "result": prefix.with_suffix(".result.md"),
    }


def job_path(root: pathlib.Path, job_id: str) -> pathlib.Path:
    path = root / job_id
    if not re.fullmatch(r"[A-Za-z0-9._-]+", job_id) or not (path / "job.json").exists():
        raise SystemExit(f"unknown job: {job_id} (state: {root})")
    return path


def load_job(job_dir: pathlib.Path) -> dict[str, Any]:
    return read_json(job_dir / "job.json")


def save_job(job_dir: pathlib.Path, job: dict[str, Any]) -> None:
    job["updated_at"] = iso()
    atomic_write_json(job_dir / "job.json", job)


def append_progress(job_dir: pathlib.Path, turn: int, items: Iterable[dict[str, str]]) -> None:
    lines = [json.dumps({"ts": iso(), "turn": turn, **item}, ensure_ascii=False) for item in items]
    if lines:
        with (job_dir / "progress.jsonl").open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def current_turn(job: dict[str, Any]) -> dict[str, Any]:
    return job["turns"][-1]


def effective_state(job: dict[str, Any]) -> str:
    """Turn state with orphan detection for a dead supervisor."""
    turn = current_turn(job)
    state = turn.get("state", "starting")
    if state in RUNNING_STATES and not pid_alive(turn.get("supervisor_pid")):
        started = parse_iso(turn.get("started_at"))
        if not started or (now() - started).total_seconds() > 10:
            return "orphaned"
    return state


def default_yolo() -> bool:
    raw = os.environ.get("DLG_DEFAULT_MODE", "safe").strip().lower()
    if raw not in {"", "yolo", "safe"}:
        print(f"dlg: warning: ignoring DLG_DEFAULT_MODE={raw!r}; using safe", file=sys.stderr)
    return raw == "yolo"


def resolve_yolo(args: argparse.Namespace, previous: bool | None) -> bool:
    if getattr(args, "yolo", None) is not None:
        return bool(args.yolo)
    return default_yolo() if previous is None else previous


def task_text(args: argparse.Namespace) -> str:
    if getattr(args, "task_file", None):
        text = pathlib.Path(args.task_file).expanduser().read_text(encoding="utf-8")
    else:
        text = getattr(args, "task", None) or ""
    if not text.strip():
        raise SystemExit("provide a non-empty --task or --task-file")
    return text.strip() + "\n"


# --------------------------------------------------------------- supervisor

def spawn_supervisor(adapter_script: pathlib.Path, root: pathlib.Path, job_id: str, workspace: str) -> int:
    log = open(root / job_id / "supervisor.log", "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(adapter_script), "--state-dir", str(root), "_supervise", job_id],
            cwd=workspace, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
    finally:
        log.close()
    return proc.pid


def supervise(adapter: Adapter, root: pathlib.Path, job_id: str) -> int:
    job_dir = job_path(root, job_id)
    job = load_job(job_dir)
    turn = current_turn(job)
    number = int(turn["turn"])
    files = turn_files(job_dir, number)
    poll = float(os.environ.get("DLG_POLL_INTERVAL", "2"))
    idle_limit = float(turn.get("idle_timeout_seconds") or 0)
    max_runtime = float(turn.get("max_runtime_seconds") or 0)
    binary = adapter.find_binary()
    stop_requested = {"signal": None}

    def on_signal(signum, _frame):
        stop_requested["signal"] = signum

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, on_signal)

    def update(**fields: Any) -> None:
        nonlocal job
        job = load_job(job_dir)
        current_turn(job).update(fields)
        save_job(job_dir, job)

    update(supervisor_pid=os.getpid())
    if not binary:
        update(state="failed", reason=f"{adapter.binary} executable not found (set {adapter.bin_env})",
               finished_at=iso())
        return 127

    argv, stdin_path = adapter.command(binary, turn.get("options", {}), bool(turn.get("yolo")),
                                       turn.get("resume_session_id"), files["prompt"], files["result"])
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    events_fh = open(files["events"], "ab")
    stderr_fh = open(files["stderr"], "ab")
    try:
        child = subprocess.Popen(argv, cwd=job["workspace"], stdin=stdin, stdout=events_fh, stderr=stderr_fh,
                                 start_new_session=True, close_fds=True)
    except OSError as exc:
        update(state="failed", reason=f"launch failed: {exc}", finished_at=iso())
        return 127
    finally:
        events_fh.close()
        stderr_fh.close()
        if stdin_path:
            stdin.close()

    update(state="running", child_pid=child.pid, command=[*argv[:1], *[a if len(a) < 200 else "<prompt>" for a in argv[1:]]])
    append_progress(job_dir, number, [{"kind": "state", "text": f"{adapter.label} turn {number} started (pid {child.pid})"}])

    parse = TurnState()
    offset = 0
    pending = b""
    stderr_size = 0
    last_cpu, procs = tree_cpu(child.pid)
    started = time.monotonic()
    last_activity = started
    last_activity_kind = "start"
    reason: str | None = None
    final_state: str | None = None

    def read_new_events() -> bool:
        nonlocal offset, pending
        try:
            with open(files["events"], "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            return False
        if not chunk:
            return False
        offset += len(chunk)
        data = pending + chunk
        lines = data.split(b"\n")
        pending = lines.pop()
        items: list[dict[str, str]] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            parse.counters["events"] += 1
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                items.append({"kind": "output", "text": clip(raw.decode("utf-8", "replace"))})
                continue
            if isinstance(event, dict):
                try:
                    items.extend(adapter.parse(event, parse))
                except Exception as exc:  # a parser bug must not kill supervision
                    items.append({"kind": "warning", "text": f"event parse error: {exc}"})
        append_progress(job_dir, number, items)
        return True

    while True:
        exited = child.poll() is not None
        got_events = read_new_events()
        try:
            size = files["stderr"].stat().st_size
        except OSError:
            size = stderr_size
        got_stderr = size != stderr_size
        stderr_size = size
        cpu, count = tree_cpu(child.pid) if not exited else (last_cpu, 0)
        busy = cpu - last_cpu >= max(0.01, CPU_ACTIVITY_SHARE * poll) or count != procs
        last_cpu, procs = max(cpu, last_cpu), count
        tick = time.monotonic()
        if got_events or got_stderr or busy:
            last_activity = tick
            last_activity_kind = "events" if got_events else ("stderr" if got_stderr else "cpu")
        idle_for = tick - last_activity
        update(heartbeat_at=iso(), last_activity_at=iso(now() - dt.timedelta(seconds=idle_for)),
               last_activity_kind=last_activity_kind, cpu_seconds=round(last_cpu, 1), processes=count,
               session_id=parse.session_id or current_turn(job).get("session_id"),
               counters=dict(parse.counters), last_step=parse.last_step, todo=parse.todo, model=parse.model)
        if exited:
            break
        if stop_requested["signal"] is not None:
            final_state, reason = "stopped", "stopped by lead agent"
        elif idle_limit and idle_for >= idle_limit:
            final_state, reason = "timed_out", f"no output or CPU activity for {human(idle_for)} (idle timeout {human(idle_limit)})"
        elif max_runtime and tick - started >= max_runtime:
            final_state, reason = "timed_out", f"max runtime {human(max_runtime)} reached"
        if final_state:
            append_progress(job_dir, number, [{"kind": "state", "text": reason}])
            kill_tree(child.pid)
            child.wait()
            break
        time.sleep(poll)

    exit_code = child.returncode
    kill_tree(child.pid, grace=2.0)  # reap helpers (MCP servers etc.) left behind by the CLI
    read_new_events()
    if pending.strip():
        pending += b"\n"
        read_new_events()
    if not final_state:
        if parse.outcome == "failed" or (exit_code != 0 and parse.outcome != "success"):
            final_state = "failed"
            reason = parse.error or f"{adapter.binary} exited with code {exit_code}"
        else:
            final_state = "completed"
            reason = None
    if parse.final_text and not (files["result"].exists() and files["result"].stat().st_size):
        files["result"].write_text(parse.final_text.rstrip() + "\n", encoding="utf-8")
    extra: dict[str, Any] = {}
    try:
        extra = adapter.after_turn(binary, job_dir, current_turn(load_job(job_dir)), parse) or {}
    except Exception as exc:
        extra = {"after_turn_error": str(exc)}
    quota = parse.quota
    if not quota and final_state == "failed":
        quota = quota_hint(reason) or quota_hint("\n".join(read_tail(files["stderr"], 20)))
    if quota:
        extra["quota"] = quota
        append_progress(job_dir, number, [{"kind": "warning", "text": "quota exhausted"
                                           + (f"; resets at {quota['resets_at']}" if quota.get("resets_at") else "")}])
        try:
            record_usage(root, last_quota_error={**quota, "at": iso(), "job_id": job_id, "turn": number})
        except OSError:
            pass
    session_id = parse.session_id or current_turn(load_job(job_dir)).get("session_id")
    update(state=final_state, reason=reason, exit_code=exit_code, finished_at=iso(), session_id=session_id,
           counters=dict(parse.counters), last_step=parse.last_step, todo=parse.todo, **extra)
    job = load_job(job_dir)
    if session_id:
        job["session_id"] = session_id
        save_job(job_dir, job)
    summary = f"turn {number} {final_state}" + (f": {reason}" if reason else "")
    append_progress(job_dir, number, [{"kind": "state", "text": summary}])
    return 0


# ------------------------------------------------------------------ views

def status_view(job_dir: pathlib.Path, job: dict[str, Any], tail: int) -> dict[str, Any]:
    turn = current_turn(job)
    state = effective_state(job)
    files = turn_files(job_dir, int(turn["turn"]))
    started = parse_iso(turn.get("started_at"))
    finished = parse_iso(turn.get("finished_at"))
    activity = parse_iso(turn.get("last_activity_at"))
    heartbeat = parse_iso(turn.get("heartbeat_at"))
    reference = finished or now()
    idle_for = (reference - activity).total_seconds() if activity else None
    idle_limit = turn.get("idle_timeout_seconds") or 0
    view: dict[str, Any] = {
        "job_id": job["job_id"],
        "cli": job["cli"],
        "name": job.get("name"),
        "state": state,
        "turn": turn["turn"],
        "workspace": job["workspace"],
        "session_id": job.get("session_id") or turn.get("session_id"),
        "mode": "yolo" if turn.get("yolo") else "safe",
        "model": turn.get("model") or (turn.get("options") or {}).get("model"),
        "effort": (turn.get("options") or {}).get("effort"),
        "effort_fallback": turn.get("effort_fallback"),
        "elapsed": human((reference - started).total_seconds()) if started else None,
        "last_activity": f"{human(idle_for)} ago ({turn.get('last_activity_kind')})" if idle_for is not None else None,
        "heartbeat_age": human((now() - heartbeat).total_seconds()) if heartbeat and state in RUNNING_STATES else None,
        "idle_timeout": human(idle_limit) if idle_limit else "off",
        "cpu_seconds": turn.get("cpu_seconds"),
        "counters": turn.get("counters"),
        "last_step": turn.get("last_step"),
        "todo": turn.get("todo"),
        "reason": turn.get("reason"),
        "exit_code": turn.get("exit_code"),
        "quota": turn.get("quota"),
    }
    if state in RUNNING_STATES and idle_limit and idle_for is not None:
        view["idle_timeout_in"] = human(idle_limit - idle_for)
    if state == "orphaned":
        view["reason"] = "supervisor died without recording an outcome; inspect supervisor.log and the stderr file"
    view["recent"] = [_progress_line(l) for l in read_tail(job_dir / "progress.jsonl", tail)]
    view["files"] = {k: str(v) for k, v in files.items() if v.exists()}
    view["next"] = next_hint(job, state)
    return {k: v for k, v in view.items() if v not in (None, [], {})}


def _progress_line(raw: str) -> str:
    try:
        item = json.loads(raw)
        stamp = parse_iso(item.get("ts"))
        clock = stamp.astimezone().strftime("%H:%M:%S") if stamp else "--:--:--"
        return f"{clock} t{item.get('turn')} {item.get('kind')}: {item.get('text')}"
    except (json.JSONDecodeError, AttributeError):
        return raw


def next_hint(job: dict[str, Any], state: str) -> str:
    jid = job["job_id"]
    if state in RUNNING_STATES:
        return f"wait {jid} (or follow {jid}); do independent work meanwhile"
    if state == "completed":
        return f"result {jid}; verify the outcome, then continue {jid} --task ... if more work is needed"
    quota = current_turn(job).get("quota")
    if quota:
        when = f" until {quota['resets_at']}" if quota.get("resets_at") else ""
        return (f"quota exhausted{when}: run usage, then continue {jid} after the reset, "
                "switch model/worker, or tell the user")
    return f"inspect result/tail {jid}; continue {jid} --task ... to retry in the same session, or start fresh"


# --------------------------------------------------------------- commands

class Runtime:
    def __init__(self, adapter: Adapter, script: pathlib.Path):
        self.adapter = adapter
        self.script = script

    def root(self, args: argparse.Namespace) -> pathlib.Path:
        return resolve_root(self.adapter, args.state_dir)

    def _launch_turn(self, root: pathlib.Path, job_dir: pathlib.Path, job: dict[str, Any], args: argparse.Namespace,
                     prompt: str, mode: str, session_id: str | None,
                     options: dict[str, Any] | None = None) -> dict[str, Any]:
        previous = job["turns"][-1] if job["turns"] else None
        number = len(job["turns"]) + 1
        args._dlg_workspace = job["workspace"]
        if options is None:
            options = self.adapter.turn_options(args, previous.get("options") if previous else None)
        files = turn_files(job_dir, number)
        files["prompt"].write_text(prompt, encoding="utf-8")
        idle = args.idle_timeout if args.idle_timeout is not None else (
            previous.get("idle_timeout_seconds") if previous else parse_duration(DEFAULT_IDLE_TIMEOUT))
        max_runtime = args.max_runtime if args.max_runtime is not None else (
            previous.get("max_runtime_seconds") if previous else 0)
        turn = {
            "turn": number,
            "mode": mode,
            "state": "starting",
            "started_at": iso(),
            "yolo": resolve_yolo(args, previous.get("yolo") if previous else None),
            "options": options,
            "idle_timeout_seconds": idle,
            "max_runtime_seconds": max_runtime,
            "resume_session_id": session_id,
        }
        job["turns"].append(turn)
        save_job(job_dir, job)
        spawn_supervisor(self.script, root, job["job_id"], job["workspace"])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and current_turn(load_job(job_dir)).get("state") == "starting":
            time.sleep(0.1)
        job = load_job(job_dir)
        return {
            "job_id": job["job_id"],
            "state": effective_state(job),
            "turn": number,
            "mode": "yolo" if turn["yolo"] else "safe",
            "idle_timeout": human(idle) if idle else "off",
            "job_dir": str(job_dir),
            "next": f"wait {job['job_id']}  |  follow {job['job_id']}  |  status {job['job_id']}",
        }

    def cmd_doctor(self, args: argparse.Namespace) -> int:
        binary = self.adapter.find_binary()
        report: dict[str, Any] = {"cli": self.adapter.cli, "binary": binary, "available": bool(binary),
                                  "state_root": str(self.root(args)), "python": sys.version.split()[0]}
        if binary:
            report.update(self.adapter.doctor(binary))
        emit(report)
        return 0 if binary else 1

    def cmd_models(self, args: argparse.Namespace) -> int:
        binary = self.adapter.find_binary()
        if not binary:
            raise SystemExit(f"{self.adapter.binary} executable not found on PATH")
        try:
            rows = self.adapter.models(binary, cwd=args.workspace)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"model catalog unavailable: {exc}") from None
        emit({"cli": self.adapter.cli, "models": rows})
        return 0

    def cmd_start(self, args: argparse.Namespace) -> int:
        workspace = pathlib.Path(args.workspace or os.getcwd()).expanduser().resolve()
        if not workspace.is_dir():
            raise SystemExit(f"workspace is not a directory: {workspace}")
        if not self.adapter.find_binary():
            raise SystemExit(f"{self.adapter.binary} executable not found on PATH (or set {self.adapter.bin_env})")
        args._dlg_workspace = str(workspace)
        options = self.adapter.turn_options(args, None)
        prompt = WORKER_CONTRACT.format(label=self.adapter.label, skill=self.adapter.skill) + task_text(args)
        root = self.root(args)
        name = args.name or self.adapter.cli
        job_id = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{slug(name)}-{random.randrange(0x10000):04x}"
        job_dir = root / job_id
        job_dir.mkdir(parents=True, mode=0o700)
        job = {"schema_version": SCHEMA_VERSION, "job_id": job_id, "cli": self.adapter.cli, "name": name,
               "workspace": str(workspace), "created_at": iso(), "session_id": None, "turns": [],
               "launched_from": str(pathlib.Path(args.project or os.getcwd()).expanduser().resolve())}
        emit(self._launch_turn(root, job_dir, job, args, prompt, "fresh", None, options))
        return 0

    def cmd_continue(self, args: argparse.Namespace) -> int:
        root = self.root(args)
        job_dir = job_path(root, args.job_id)
        job = load_job(job_dir)
        state = effective_state(job)
        if state in RUNNING_STATES:
            raise SystemExit(f"job {args.job_id} is still running; wait for it or stop it first")
        session_id = args.session_id or job.get("session_id") or current_turn(job).get("session_id")
        if not session_id:
            raise SystemExit("no session id was captured for this job; pass --session-id or start a fresh job")
        if not pathlib.Path(job["workspace"]).is_dir():
            raise SystemExit(f"recorded workspace no longer exists: {job['workspace']}")
        prompt = FOLLOWUP_CONTRACT.format(label=self.adapter.label, skill=self.adapter.skill) + task_text(args)
        emit(self._launch_turn(root, job_dir, job, args, prompt, "resume", session_id))
        return 0

    def cmd_status(self, args: argparse.Namespace) -> int:
        job_dir = job_path(self.root(args), args.job_id)
        emit(status_view(job_dir, load_job(job_dir), args.tail))
        return 0

    def cmd_wait(self, args: argparse.Namespace) -> int:
        """Block until the turn leaves the running state or the wait budget ends (exit 3)."""
        job_dir = job_path(self.root(args), args.job_id)
        deadline = time.monotonic() + args.timeout
        poll = float(os.environ.get("DLG_POLL_INTERVAL", "2"))
        while True:
            job = load_job(job_dir)
            state = effective_state(job)
            if state not in RUNNING_STATES:
                emit(status_view(job_dir, job, args.tail))
                return 0
            if time.monotonic() >= deadline:
                view = status_view(job_dir, job, args.tail)
                view["wait"] = "budget elapsed; worker is still active, call wait again"
                emit(view)
                return 3
            time.sleep(min(poll, max(0.05, deadline - time.monotonic())))

    def cmd_follow(self, args: argparse.Namespace) -> int:
        """Stream progress lines until the current turn ends (suited to background monitors)."""
        job_dir = job_path(self.root(args), args.job_id)
        path = job_dir / "progress.jsonl"
        poll = float(os.environ.get("DLG_POLL_INTERVAL", "2"))
        deadline = time.monotonic() + args.timeout if args.timeout else None
        offset = 0
        if not args.from_start and path.exists():
            lines = read_tail(path, args.tail)
            for line in lines:
                print(_progress_line(line), flush=True)
            offset = path.stat().st_size
        last_beat = time.monotonic()
        while True:
            if path.exists():
                with path.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                complete = chunk[: chunk.rfind(b"\n") + 1] if b"\n" in chunk else b""
                offset += len(complete)
                for raw in complete.decode("utf-8", "replace").splitlines():
                    print(_progress_line(raw), flush=True)
                    last_beat = time.monotonic()
            job = load_job(job_dir)
            state = effective_state(job)
            if state not in RUNNING_STATES:
                print(f"== {job['job_id']} {state}; next: {next_hint(job, state)}", flush=True)
                return 0
            if args.heartbeat and time.monotonic() - last_beat >= args.heartbeat:
                view = status_view(job_dir, job, 0)
                print(f"   … {state}, elapsed {view.get('elapsed')}, last activity {view.get('last_activity')}", flush=True)
                last_beat = time.monotonic()
            if deadline and time.monotonic() >= deadline:
                return 3
            time.sleep(poll)

    def cmd_tail(self, args: argparse.Namespace) -> int:
        job_dir = job_path(self.root(args), args.job_id)
        job = load_job(job_dir)
        files = turn_files(job_dir, int(args.turn or current_turn(job)["turn"]))
        emit({"events": read_tail(files["events"], args.lines), "stderr": read_tail(files["stderr"], args.lines),
              "supervisor": read_tail(job_dir / "supervisor.log", min(args.lines, 20))})
        return 0

    def cmd_result(self, args: argparse.Namespace) -> int:
        job_dir = job_path(self.root(args), args.job_id)
        job = load_job(job_dir)
        state = effective_state(job)
        files = turn_files(job_dir, int(current_turn(job)["turn"]))
        text = files["result"].read_text(encoding="utf-8") if files["result"].exists() else ""
        if args.json:
            view = status_view(job_dir, job, 0)
            view["result"] = text
            view["turns"] = [{k: t.get(k) for k in ("turn", "mode", "state", "reason", "started_at", "finished_at", "exit_code")}
                             for t in job["turns"]]
            emit(view)
        else:
            header = f"[{job['job_id']} turn {current_turn(job)['turn']}: {state}]"
            reason = current_turn(job).get("reason")
            print(header + (f" {reason}" if reason else ""))
            print(text.rstrip() if text else "(no final response recorded; use tail to inspect raw output)")
        if state in RUNNING_STATES:
            return 3
        return 0 if state == "completed" else 1

    def cmd_stop(self, args: argparse.Namespace) -> int:
        job_dir = job_path(self.root(args), args.job_id)
        job = load_job(job_dir)
        turn = current_turn(job)
        if effective_state(job) not in RUNNING_STATES:
            emit({"job_id": args.job_id, "state": effective_state(job), "note": "not running"})
            return 0
        supervisor = turn.get("supervisor_pid")
        if pid_alive(supervisor):
            os.kill(supervisor, signal.SIGTERM)
        deadline = time.monotonic() + args.grace + 5
        while time.monotonic() < deadline and pid_alive(supervisor):
            time.sleep(0.1)
        if turn.get("child_pid"):
            kill_tree(int(turn["child_pid"]), grace=1.0)
        job = load_job(job_dir)
        turn = current_turn(job)
        if turn.get("state") in RUNNING_STATES:
            turn.update(state="stopped", reason="stopped by lead agent", finished_at=iso())
            save_job(job_dir, job)
        emit({"job_id": args.job_id, "state": current_turn(load_job(job_dir))["state"]})
        return 0

    def cmd_list(self, args: argparse.Namespace) -> int:
        root = self.root(args)
        rows = []
        for job_dir in sorted((p for p in root.iterdir() if (p / "job.json").exists()), reverse=True):
            try:
                job = load_job(job_dir)
            except (OSError, json.JSONDecodeError):
                rows.append({"job_id": job_dir.name, "state": "unreadable"})
                continue
            if args.workspace and job.get("workspace") != str(pathlib.Path(args.workspace).resolve()):
                continue
            state = effective_state(job)
            if args.running and state not in RUNNING_STATES:
                continue
            rows.append({"job_id": job["job_id"], "name": job.get("name"), "state": state,
                         "turn": current_turn(job)["turn"], "workspace": job.get("workspace"),
                         "updated_at": job.get("updated_at")})
            if len(rows) >= args.limit:
                break
        emit(rows)
        return 0

    def cmd_usage(self, args: argparse.Namespace) -> int:
        root = self.root(args)
        try:
            cache = read_json(usage_cache(root))
        except (OSError, json.JSONDecodeError):
            cache = {}
        if args.cached:
            emit(cache or {"cli": self.adapter.cli, "note": "no usage recorded yet; run usage without --cached"})
            return 0
        binary = self.adapter.find_binary()
        if not binary:
            raise SystemExit(f"{self.adapter.binary} executable not found on PATH (or set {self.adapter.bin_env})")
        try:
            report = self.adapter.read_usage(binary, args)
        except UsageError as exc:
            emit({"cli": self.adapter.cli, "error": str(exc), "last_read": cache.get("last_read"),
                  "last_quota_error": cache.get("last_quota_error")})
            return 1
        if (report.get("quota_error") or {}).get("exhausted"):
            cache = record_usage(root, last_quota_error={**report["quota_error"], "at": iso(), "source": "usage"})
        if report.get("limits"):
            cache = record_usage(root, last_read=report)
        elif cache.get("last_read"):
            report["last_known"] = cache["last_read"]
        if cache.get("last_quota_error"):
            report["last_quota_error"] = cache["last_quota_error"]
        emit(report)
        return 0

    def cmd_prune(self, args: argparse.Namespace) -> int:
        """Delete finished jobs older than --older-than; running jobs are never touched."""
        root = self.root(args)
        cutoff = now() - dt.timedelta(seconds=args.older_than)
        removed, kept_running, freed = [], 0, 0
        for job_dir in root.iterdir():
            if not (job_dir / "job.json").exists():
                continue
            if args.job and job_dir.name not in args.job:
                continue
            try:
                job = load_job(job_dir)
            except (OSError, json.JSONDecodeError):
                continue
            if effective_state(job) in RUNNING_STATES:
                kept_running += 1
                continue
            stamp = parse_iso(current_turn(job).get("finished_at")) or parse_iso(job.get("updated_at"))
            if not args.job and stamp and stamp > cutoff:
                continue
            size = dir_size(job_dir)
            if not args.dry_run:
                shutil.rmtree(job_dir)
            removed.append(job_dir.name)
            freed += size
        emit({"dry_run": args.dry_run, "removed": removed, "freed_bytes": freed,
              "running_skipped": kept_running, "state_root": str(root)})
        return 0


def build_parser(adapter: Adapter, runtime: Runtime) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"dlg_{adapter.cli}.py",
                                     description=f"Run {adapter.label} as monitored background workers.")
    parser.add_argument("--state-dir", help="job root (default: $DLG_STATE_HOME or ~/.local/state/dlg-v2, then /<cli>)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func: Callable[[argparse.Namespace], int], help_text: str | None, job: bool = True):
        p = sub.add_parser(name, help=help_text) if help_text else sub.add_parser(name)
        if job:
            p.add_argument("job_id")
        p.set_defaults(func=func)
        return p

    def runtime_flags(p: argparse.ArgumentParser, inherit: bool) -> None:
        suffix = " (default: inherit previous turn)" if inherit else ""
        p.add_argument("--idle-timeout", type=parse_duration, default=None,
                       help=f"stop only after this long with no output and no CPU activity; 0 disables "
                            f"(default {DEFAULT_IDLE_TIMEOUT}){suffix}")
        p.add_argument("--max-runtime", type=parse_duration, default=None,
                       help=f"optional hard wall-clock cap per turn; default off{suffix}")
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--safe", dest="yolo", action="store_false",
                          help=f"safe posture (default): {adapter.safe_note}")
        mode.add_argument("--yolo", dest="yolo", action="store_true",
                          help=f"explicit unattended approval override: {adapter.yolo_note}")
        p.set_defaults(yolo=None)
        task = p.add_mutually_exclusive_group(required=True)
        task.add_argument("--task")
        task.add_argument("--task-file")

    p = add("doctor", runtime.cmd_doctor, "check the CLI and state directory", job=False)
    p = add("models", runtime.cmd_models, "read the available model and effort catalog without running a model", job=False)
    p.add_argument("--workspace", help="directory whose provider configuration the catalog uses")
    p = add("start", runtime.cmd_start, "launch a fresh background worker", job=False)
    p.add_argument("--workspace", help="directory the worker runs in (default: cwd)")
    p.add_argument("--project", help="project folder this job belongs to (default: the directory start was run from)")
    p.add_argument("--name", help="short label used in the job id")
    runtime_flags(p, inherit=False)
    adapter.add_start_args(p)

    p = add("continue", runtime.cmd_continue, "resume the same session with a follow-up")
    p.add_argument("--session-id", help="override the captured session id")
    runtime_flags(p, inherit=True)
    adapter.add_continue_args(p)

    p = add("status", runtime.cmd_status, "snapshot: state, activity, counters, recent progress")
    p.add_argument("--tail", type=int, default=10)
    p = add("wait", runtime.cmd_wait, "block until the turn ends or the wait budget elapses (exit 3)")
    p.add_argument("--timeout", type=parse_duration, default=parse_duration(DEFAULT_WAIT))
    p.add_argument("--tail", type=int, default=10)
    p = add("follow", runtime.cmd_follow, "stream progress lines until the turn ends")
    p.add_argument("--tail", type=int, default=10, help="earlier lines to print first")
    p.add_argument("--from-start", action="store_true")
    p.add_argument("--heartbeat", type=parse_duration, default=parse_duration("60s"),
                   help="print a liveness line after this much silence; 0 disables")
    p.add_argument("--timeout", type=parse_duration, default=0, help="stop following after this long (exit 3)")
    p = add("tail", runtime.cmd_tail, "raw event/stderr lines for debugging")
    p.add_argument("--lines", type=int, default=20)
    p.add_argument("--turn", type=int)
    p = add("result", runtime.cmd_result, "final response of the latest turn")
    p.add_argument("--json", action="store_true", help="include status and turn history")
    p = add("stop", runtime.cmd_stop, "stop the running turn and its process tree")
    p.add_argument("--grace", type=float, default=5.0)
    p = add("list", runtime.cmd_list, "list jobs", job=False)
    p.add_argument("--workspace")
    p.add_argument("--running", action="store_true")
    p.add_argument("--limit", type=int, default=20)
    p = add("usage", runtime.cmd_usage, "subscription quota: used/remaining percent and reset times", job=False)
    p.add_argument("--cached", action="store_true",
                   help="print the last recorded read and quota error without contacting the CLI")
    adapter.add_usage_args(p)
    p = add("prune", runtime.cmd_prune, "delete finished jobs (never running ones)", job=False)
    p.add_argument("--older-than", type=parse_duration, default=parse_duration(DEFAULT_PRUNE_AGE))
    p.add_argument("--job", action="append", help="prune only these finished job ids (ignores age)")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("_supervise")
    p.add_argument("job_id")
    p.set_defaults(func=lambda a: supervise(adapter, runtime.root(a), a.job_id))
    return parser


def main(adapter: Adapter, script: str, argv: list[str] | None = None) -> int:
    runtime = Runtime(adapter, pathlib.Path(script).resolve())
    args = build_parser(adapter, runtime).parse_args(argv)
    return int(args.func(args) or 0)

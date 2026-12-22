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
from contextlib import contextmanager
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
import stat
import tempfile
import threading
import time
from typing import Any, Callable, Iterable

IS_WINDOWS = os.name == "nt"
if IS_WINDOWS:
    import dlg_windows

DETACH_OPTIONS = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                  if IS_WINDOWS else {"start_new_session": True})


PINNED_PROVIDER: tuple[str, list[str]] | None = None


def native_on_path(command: str) -> str | None:
    if not IS_WINDOWS:
        paths = [entry for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
                 if os.path.isabs(entry)]
        return shutil.which(command, path=os.pathsep.join(paths)) if paths else None
    # Python <3.12 may prepend cwd in shutil.which on Windows; never search it.
    suffixes = ("",) if pathlib.Path(command).suffix else (".exe", ".com", ".cmd", ".bat")
    cwd = pathlib.Path.cwd().resolve()
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        directory = pathlib.Path(raw.strip('"'))
        if not directory.is_absolute() or directory.resolve() == cwd:
            continue
        for suffix in suffixes:
            candidate = directory / (command + suffix)
            if candidate.is_file():
                return str(candidate)
    return None


def native_codex_command(shim: pathlib.Path) -> list[str] | None:
    """Resolve the official npm Codex entrypoint without executing its batch shim."""
    if shim.name.lower() != "codex.cmd":
        return None
    package = shim.parent / "node_modules" / "@openai" / "codex"
    try:
        meta = json.loads((package / "package.json").read_text(encoding="utf-8"))
        if meta.get("name") != "@openai/codex" or (meta.get("bin") or {}).get("codex") not in {
            "bin/codex.js", "./bin/codex.js",
        }:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    entry = package / "bin" / "codex.js"
    node_value = str(shim.parent / "node.exe") if (shim.parent / "node.exe").is_file() else native_on_path("node.exe")
    if not node_value or not entry.is_file():
        return None
    return [str(pathlib.Path(node_value).resolve()), str(entry.resolve())]


def provider_argv(argv: list[str]) -> list[str]:
    """Use direct argv, never a shell that could interpret a task or model as code."""
    path = pathlib.Path(argv[0])
    suffix = path.suffix.lower()
    if PINNED_PROVIDER and argv[0] == PINNED_PROVIDER[0]:
        argv = [*PINNED_PROVIDER[1], *argv[1:]]
    elif IS_WINDOWS and suffix in {".cmd", ".bat", ".ps1"}:
        command = native_codex_command(path)
        if not command:
            raise OSError("Use the provider's native .exe via its DLG_*_BIN setting, not a shell shim.")
        argv = [*command, *argv[1:]]
    elif suffix == ".py":
        argv = [sys.executable, *argv]
    if IS_WINDOWS and len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767:
        raise OSError("Provider command exceeds the Windows argv limit; shorten the task and move context into a workspace file.")
    return argv


def register_stop_signals(handler):
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        value = getattr(signal, name, None)
        if value is not None:
            signal.signal(value, handler)


SCHEMA_VERSION = 1
DEFAULT_IDLE_TIMEOUT = "30m"
DEFAULT_WAIT = "9m"
DEFAULT_PRUNE_AGE = "14d"
CPU_ACTIVITY_SHARE = 0.05  # >=5% of one core during a poll interval counts as work
RUNNING_STATES = {"starting", "running"}
TERMINAL_STATES = {"completed", "failed", "timed_out", "stopped", "orphaned", "unverified"}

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


def retry_state_access(operation):
    """Windows readers/replace can briefly contend on the same job file."""
    for attempt in range(8):
        try:
            return operation()
        except PermissionError as exc:
            if (not IS_WINDOWS or attempt == 7 or
                getattr(exc, "winerror", None) not in {None, 5, 32, 33}):
                raise
            time.sleep(.01 * (attempt + 1))


def normalize_unicode(value: Any) -> Any:
    """Provider JSON can legally contain escaped isolated surrogate code points."""
    if isinstance(value, str):
        return re.sub(r"[\ud800-\udfff]", "\ufffd", value)
    if isinstance(value, dict):
        return {normalize_unicode(k): normalize_unicode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize_unicode(v) for v in value]
    return value


def atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(normalize_unicode(data), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    retry_state_access(lambda: os.replace(tmp, path))


def read_json(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(retry_state_access(lambda: path.read_text(encoding="utf-8")))


def configure_console() -> None:
    # Keep a Windows redirected pipe parseable with non-ASCII task and paths.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


def emit(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=True, default=str))


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if IS_WINDOWS:
        return dlg_windows.pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_identity(pid: int | None) -> str | None:
    if not pid or not pid_alive(pid):
        return None
    if IS_WINDOWS:
        return dlg_windows.identity(pid)
    try:
        raw = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = raw[raw.rfind(")") + 2:].split()
        return None if fields[0] == "Z" else fields[19]  # Linux process start ticks
    except (OSError, IndexError):
        if sys.platform.startswith("linux"):
            return None
        try:
            proc = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                                  text=True, timeout=2, check=False, env={**os.environ, "LC_ALL": "C"})
            return proc.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None


@contextmanager
def job_change_lock(job_dir: pathlib.Path):
    """Kernel-owned locks release automatically on crashes; never delete the lock file."""
    lock_dir = job_dir.parent / ".locks"
    lock_dir.mkdir(exist_ok=True, mode=0o700)
    with (lock_dir / (job_dir.name + ".lock")).open("a+b") as lock:
        lock.seek(0)
        try:
            if IS_WINDOWS:
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("another stop or continue operation owns this job; check status and retry") from None
        try:
            yield
        finally:
            lock.seek(0)
            if IS_WINDOWS:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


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
    if IS_WINDOWS:
        return dlg_windows.process_table()
    table: dict[int, tuple[int, int, float]] = {}
    proc = pathlib.Path("/proc")
    if (proc / "self" / "stat").exists():
        ticks = _clock_ticks()
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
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


def enable_linux_subreaper() -> None:
    """Only called by the dedicated supervisor, before any provider starts."""
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot establish Linux child containment")
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise OSError("Linux pidfd support is required for safe provider cleanup")
    fd = os.pidfd_open(os.getpid())
    os.close(fd)


def descendants(root_pid: int, table: dict[int, tuple[int, int, float]]) -> set[int]:
    members = {root_pid}
    while True:
        added = {p for p, (parent, _, _) in table.items() if parent in members} - members
        if not added:
            return members - {root_pid}
        members.update(added)


def cleanup_linux(child: subprocess.Popen, grace: float = 2.0) -> bool:
    """A subreaper owns adopted detached helpers until they are gone.
    Signal only stable pidfds of descendants, never a reused PID or process group.
    waitpid(ECHILD) proves no children remain, including adopted descendants.
    """
    root = os.getpid()
    for sig, budget in ((signal.SIGTERM, grace), (signal.SIGKILL, 3.0)):
        deadline = time.monotonic() + budget
        while True:
            if child.poll() is not None:
                try:
                    while os.waitpid(-1, os.WNOHANG)[0]:
                        pass
                except ChildProcessError:
                    return True
            for pid in descendants(root, process_table()):
                identity = process_identity(pid)
                if identity is None:
                    continue
                try:
                    fd = os.pidfd_open(pid)
                    try:
                        if process_identity(pid) == identity and pid in descendants(root, process_table()):
                            signal.pidfd_send_signal(fd, sig)
                    finally:
                        os.close(fd)
                except (ProcessLookupError, PermissionError):
                    pass
                except OSError:
                    return False
            if time.monotonic() >= deadline:
                break
            time.sleep(.05)
    return False


def kill_tree(root_pid: int, grace: float = 5.0) -> None:
    """SIGTERM then SIGKILL the process group and stray descendants of root_pid."""
    if IS_WINDOWS:
        if not pid_alive(root_pid):
            return
        tool = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        subprocess.run([str(tool), "/PID", str(root_pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=max(5, grace),
                       **DETACH_OPTIONS)
        return
    if sys.platform.startswith("linux"):
        # This helper is for a still-owned direct child (e.g. JSON-RPC timeout).
        # The supervisor uses cleanup_linux instead, including adopted orphans.
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            return
        owned = {}
        try:
            for sig, budget in ((signal.SIGTERM, grace), (signal.SIGKILL, 0)):
                deadline = time.monotonic() + budget
                while True:
                    table = process_table()
                    if table.get(root_pid, (None,))[0] == os.getpid():
                        for pid in descendants(root_pid, table) | {root_pid}:
                            if pid in owned:
                                continue
                            identity = process_identity(pid)
                            if identity is None:
                                continue
                            try:
                                fd = os.pidfd_open(pid)
                                check = process_table()
                                if (process_identity(pid) == identity
                                    and check.get(root_pid, (None,))[0] == os.getpid()
                                    and (pid == root_pid or pid in descendants(root_pid, check))):
                                    owned[pid] = fd
                                else:
                                    os.close(fd)
                            except OSError:
                                continue
                    for fd in owned.values():
                        try:
                            signal.pidfd_send_signal(fd, sig)
                        except OSError:
                            pass
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(.05)
        finally:
            for fd in owned.values():
                os.close(fd)
        return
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
        override = os.environ.get(self.bin_env)
        value = override or native_on_path(self.binary)
        if not value:
            return None
        candidate = pathlib.Path(value).expanduser()
        if override and not candidate.is_absolute():
            # The supervisor and lead may have different current directories.
            return None
        candidate = candidate.resolve()
        if not candidate.is_file() or candidate.suffix.lower() != ".py" and not os.access(candidate, os.X_OK):
            return None
        if IS_WINDOWS and candidate.suffix.lower() not in {".exe", ".com", ".py"} and not (
            self.binary == "codex" and native_codex_command(candidate)
        ):
            return None
        return str(candidate)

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

    def child_env(self) -> dict[str, str]:
        return dict(os.environ)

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
            proc = subprocess.run(provider_argv([binary, "--version"]), text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20)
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
        options = dict(cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       text=True, encoding="utf-8", errors="replace", **DETACH_OPTIONS)
        argv = provider_argv(argv)
        self.containment = None
        if IS_WINDOWS:
            self.proc, self.containment = dlg_windows.gated_popen(argv, **options)
        else:
            self.proc = subprocess.Popen(argv, **options)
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
            if self.containment:
                self.containment.close()
            else:
                kill_tree(self.proc.pid, grace=2.0)
            self.proc.wait()
        finally:
            if self.containment:
                self.containment.close()

    def __enter__(self) -> "JsonRpcStdio":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


# ------------------------------------------------------------ state layout

def state_home() -> pathlib.Path:
    explicit = os.environ.get("DLG_STATE_HOME")
    if explicit:
        return pathlib.Path(explicit).expanduser()
    if IS_WINDOWS:
        return pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home()) / "dlg-v2"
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
    if IS_WINDOWS:
        raise OSError(f"Cannot write {root}; set a private DLG_STATE_HOME or --state-dir.")
    fallback = pathlib.Path(tempfile.gettempdir()) / f"dlg-state-{os.getuid()}" / adapter.cli
    print(f"{adapter.skill}: warning: {root} is not writable; using {fallback}", file=sys.stderr)
    for directory in (fallback.parent, fallback):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError(f"Unsafe fallback state directory: {directory}; set a private DLG_STATE_HOME.")
    return fallback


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
    if (job_id in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", job_id)
            or path.is_symlink() or not path.is_dir() or (path / "job.json").is_symlink()
            or not (path / "job.json").is_file()):
        raise SystemExit(f"unknown job: {job_id} (state: {root})")
    return path


def load_job(job_dir: pathlib.Path) -> dict[str, Any]:
    return read_json(job_dir / "job.json")


def save_job(job_dir: pathlib.Path, job: dict[str, Any]) -> None:
    job["updated_at"] = iso()
    atomic_write_json(job_dir / "job.json", job)


def append_progress(job_dir: pathlib.Path, turn: int, items: Iterable[dict[str, str]]) -> None:
    lines = [json.dumps(normalize_unicode({"ts": iso(), "turn": turn, **item}), ensure_ascii=False) for item in items]
    if lines:
        with (job_dir / "progress.jsonl").open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def current_turn(job: dict[str, Any]) -> dict[str, Any]:
    return job["turns"][-1]


def supervisor_matches(turn: dict[str, Any], *, legacy: bool = False) -> bool:
    pid = turn.get("supervisor_pid")
    identity = turn.get("supervisor_identity")
    return bool(pid and (process_identity(pid) == identity if identity else legacy and pid_alive(pid)))


def effective_state(job: dict[str, Any]) -> str:
    """Turn state with orphan detection for a dead supervisor."""
    turn = current_turn(job)
    state = turn.get("state", "starting")
    if state in RUNNING_STATES and not supervisor_matches(turn, legacy=True):
        started = parse_iso(turn.get("started_at"))
        if not started or (now() - started).total_seconds() > 10:
            return "orphaned"
    return state


def cleanup_unconfirmed(job: dict[str, Any]) -> bool:
    return effective_state(job) == "orphaned" or current_turn(job).get("cleanup_verified") is False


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

def spawn_supervisor(adapter_script: pathlib.Path, root: pathlib.Path, job_id: str, workspace: str, generation: int) -> int:
    log = open(root / job_id / "supervisor.log", "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(adapter_script), "--state-dir", str(root), "_supervise", job_id, str(generation)],
            cwd=workspace, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            close_fds=True, **DETACH_OPTIONS,
        )
    finally:
        log.close()
    return proc.pid


def reconcile_background_stop(cli, outcome, state, reason, marker):
    """Resolve daemon stop independently of the watcher exit vs. marker poll ordering."""
    if cli != "claude-bg":
        return state, reason
    if outcome == "stopped" and state != "timed_out":
        return "stopped", "Claude daemon confirmed the stop"
    if outcome != "stopped" and (state in {"timed_out", "stopped"} or marker):
        return "unverified", "Claude daemon stop was not confirmed; inspect the existing session before retrying"
    return state, reason


def supervise(adapter: Adapter, root: pathlib.Path, job_id: str, generation: int) -> int:
    job_dir = job_path(root, job_id)
    job = load_job(job_dir)
    turn = current_turn(job)
    number = int(turn["turn"])
    if generation != number or turn.get("state") not in RUNNING_STATES:
        return 0
    files = turn_files(job_dir, number)
    stop_path = files["prompt"].with_suffix(".stop")
    poll = float(os.environ.get("DLG_POLL_INTERVAL", "2"))
    idle_limit = float(turn.get("idle_timeout_seconds") or 0)
    max_runtime = float(turn.get("max_runtime_seconds") or 0)
    global PINNED_PROVIDER
    binary = turn.get("provider_binary")
    launcher = turn.get("provider_launcher")
    if (not isinstance(binary, str) or not pathlib.Path(binary).is_absolute() or
        not isinstance(launcher, list) or not launcher or
        any(not isinstance(item, str) or not pathlib.Path(item).is_absolute() for item in launcher)):
        binary = None
    else:
        PINNED_PROVIDER = (binary, launcher)
    stop_requested = {"signal": None}

    def on_signal(signum, _frame):
        stop_requested["signal"] = signum

    register_stop_signals(on_signal)

    def update(**fields: Any) -> None:
        nonlocal job
        job = load_job(job_dir)
        if int(current_turn(job)["turn"]) != generation:
            raise RuntimeError("superseded worker turn; refusing to update a different generation")
        current_turn(job).update(fields)
        save_job(job_dir, job)

    update(supervisor_pid=os.getpid(), supervisor_identity=process_identity(os.getpid()))
    if stop_path.exists():
        update(state="stopped", reason="stopped before provider launch", finished_at=iso())
        return 0
    if not binary:
        update(state="failed", reason=f"{adapter.binary} executable not found (set {adapter.bin_env})",
               finished_at=iso())
        return 127

    try:
        argv, stdin_path = adapter.command(binary, turn.get("options", {}), bool(turn.get("yolo")),
                                           turn.get("resume_session_id"), files["prompt"], files["result"])
    except (OSError, SystemExit, ValueError) as exc:
        update(state="failed", reason=f"launch rejected: {exc}", finished_at=iso())
        return 127
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    events_fh = open(files["events"], "ab")
    stderr_fh = open(files["stderr"], "ab")
    try:
        child_env = {**adapter.child_env(), "DLG_TURN_STOP_FILE": str(stop_path), "PYTHONIOENCODING": "utf-8"}
        if stop_path.exists():
            update(state="stopped", reason="stopped before provider launch", finished_at=iso())
            return 0
        launch_options = dict(cwd=job["workspace"], stdin=stdin, stdout=events_fh, stderr=stderr_fh,
                              close_fds=True, env=child_env, **DETACH_OPTIONS)
        worker_argv = provider_argv(argv)
        containment = None
        if sys.platform.startswith("linux"):
            enable_linux_subreaper()
        if IS_WINDOWS:
            child, containment = dlg_windows.gated_popen(worker_argv, **launch_options)
        else:
            child = subprocess.Popen(worker_argv, **launch_options)
    except OSError as exc:
        update(state="failed", reason=f"launch failed: {exc}", finished_at=iso())
        return 127
    finally:
        events_fh.close()
        stderr_fh.close()
        if stdin_path:
            stdin.close()

    def emergency_cleanup() -> None:
        if containment:
            containment.close()
        elif sys.platform.startswith("linux"):
            cleanup_linux(child)
        elif child.poll() is None:
            kill_tree(child.pid)

    finalized = False
    try:
        update(state="running", child_pid=child.pid, command=[argv[0], "<arguments redacted>"])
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
        cleanup_verified = True
        provider_stop_confirmed = True

        def read_new_events(*, eof: bool = False) -> bool:
            nonlocal offset, pending
            try:
                with open(files["events"], "rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
            except OSError:
                return False
            if not chunk and not (eof and pending):
                return False
            offset += len(chunk)
            data = pending + chunk
            lines = data.split(b"\n")
            pending = b"" if eof else lines.pop()
            items: list[dict[str, str]] = []
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                parse.counters["events"] += 1
                try:
                    event = normalize_unicode(json.loads(raw))
                except (json.JSONDecodeError, UnicodeDecodeError):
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
            if stop_requested["signal"] is not None or stop_path.exists():
                final_state, reason = "stopped", "stopped by lead agent"
            elif idle_limit and idle_for >= idle_limit:
                final_state, reason = "timed_out", f"no output or CPU activity for {human(idle_for)} (idle timeout {human(idle_limit)})"
            elif max_runtime and tick - started >= max_runtime:
                final_state, reason = "timed_out", f"max runtime {human(max_runtime)} reached"
            if final_state:
                append_progress(job_dir, number, [{"kind": "state", "text": reason}])
                if adapter.cli == "claude-bg":
                    # Its daemon may outlive the local watcher process tree.
                    stop_path.touch(exist_ok=True)
                    try:
                        child.wait(timeout=25)
                    except subprocess.TimeoutExpired:
                        pass
                if adapter.cli == "ds":
                    # OpenCode CLI >=2.2.6 interrupts its session on graceful
                    # SIGTERM and exits 143. Hard kill is not a session receipt.
                    provider_stop_confirmed = False
                    if not IS_WINDOWS and child.poll() is None:
                        child.terminate()
                        try:
                            provider_stop_confirmed = child.wait(timeout=3) == 143
                        except subprocess.TimeoutExpired:
                            pass
                if containment:
                    containment.close()
                elif sys.platform.startswith("linux"):
                    cleanup_verified = cleanup_linux(child)
                elif child.poll() is None:
                    kill_tree(child.pid)
                if cleanup_verified:
                    child.wait()
                break
            time.sleep(poll)

        exit_code = child.returncode
        if containment:
            containment.close()
        elif sys.platform.startswith("linux") and cleanup_verified:
            cleanup_verified = cleanup_linux(child)
        elif not IS_WINDOWS:
            kill_tree(child.pid, grace=2.0)
        read_new_events(eof=True)
        final_state, reason = reconcile_background_stop(adapter.cli, parse.outcome, final_state, reason, stop_path.exists())
        if not final_state:
            if parse.outcome == "failed" or exit_code != 0:
                final_state = "failed"
                reason = parse.error or f"{adapter.binary} exited with code {exit_code}"
            elif parse.outcome == "success":
                final_state = "completed"
                reason = None
            else:
                final_state = "unverified"
                reason = "provider exited without a recognized terminal result; inspect the captured session/log before retrying"
        if adapter.cli == "ds" and (not provider_stop_confirmed or
                                    (exit_code != 0 and not (exit_code == 143 and final_state in {"stopped", "timed_out"}))):
            cleanup_verified = False
        if not cleanup_verified:
            final_state = "unverified"
            reason = "provider cleanup could not be verified; manual inspection required"
        if adapter.cli == "claude-bg" and stop_path.exists() and parse.outcome != "stopped":
            cleanup_verified = False
        if parse.final_text and not (files["result"].exists() and files["result"].stat().st_size):
            files["result"].write_text(normalize_unicode(parse.final_text.rstrip()) + "\n", encoding="utf-8")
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
        # Terminal publication is the last write. Mutators cannot proceed before it,
        # and stop can hold the change lock while waiting without deadlocking us.
        job = load_job(job_dir)
        if int(current_turn(job)["turn"]) != generation:
            raise RuntimeError("superseded worker turn; refusing to finalize")
        if session_id:
            job["session_id"] = session_id
        current_turn(job).update(state=final_state, reason=reason, exit_code=exit_code,
                                 finished_at=iso(), session_id=session_id,
                                 counters=dict(parse.counters), last_step=parse.last_step,
                                 todo=parse.todo, cleanup_verified=cleanup_verified, **extra)
        summary = f"turn {number} {final_state}" + (f": {reason}" if reason else "")
        append_progress(job_dir, number, [{"kind": "state", "text": summary}])
        save_job(job_dir, job)
        finalized = True
        return 0
    except BaseException as exc:
        # Even malformed output, logging failures, or an unexpected exception
        # must not abandon a locally owned process tree. External cancellation
        # is not established by emergency cleanup.
        try:
            emergency_cleanup()
        finally:
            try:
                update(state="unverified", cleanup_verified=False,
                       reason=normalize_unicode(f"supervision failed: {exc}; inspect the existing session"),
                       finished_at=iso())
                finalized = True
            except BaseException:
                pass  # No terminal publication: readers will detect orphaning.
        return 1
    finally:
        if not finalized:
            emergency_cleanup()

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
    if cleanup_unconfirmed(job):
        view["cleanup_verified"] = False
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
    if cleanup_unconfirmed(job):
        return "provider cleanup unconfirmed; inspect the existing session manually"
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
        binary = self.adapter.find_binary()
        if not binary:
            raise SystemExit(f"{self.adapter.binary} executable not found; set absolute {self.adapter.bin_env}")
        launcher = provider_argv([binary])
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
            "provider_binary": binary,
            "provider_launcher": launcher,
        }
        job["turns"].append(turn)
        save_job(job_dir, job)
        try:
            spawn_supervisor(self.script, root, job["job_id"], job["workspace"], number)
        except OSError as exc:
            turn.update(state="failed", reason=f"cannot start supervisor: {exc}", finished_at=iso())
            save_job(job_dir, job)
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
        report: dict[str, Any] = {"cli": self.adapter.cli, "binary": binary, "available": False,
                                  "located": bool(binary), "state_root": str(self.root(args)),
                                  "python": sys.version.split()[0]}
        if binary:
            report.update(self.adapter.doctor(binary))
            report["available"] = report.get("version_exit_code") == 0 and bool(report.get("version"))
        else:
            candidate = os.environ.get(self.adapter.bin_env) or native_on_path(self.adapter.binary)
            if candidate:
                report["binary_error"] = f"Cannot safely launch {candidate}; use an absolute path to the native executable via {self.adapter.bin_env}."
        emit(report)
        return 0 if report["available"] else 1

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
        with job_change_lock(job_dir):
            job = load_job(job_dir)
            state = effective_state(job)
            if state in RUNNING_STATES:
                raise SystemExit(f"job {args.job_id} is still running; wait for it or stop it first")
            if cleanup_unconfirmed(job):
                raise SystemExit("previous provider cleanup is unconfirmed; inspect the existing worker manually before continuing")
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
        with job_change_lock(job_dir):
            job = load_job(job_dir)
            turn = current_turn(job)
            if cleanup_unconfirmed(job):
                emit({"job_id": args.job_id, "state": effective_state(job), "note": "provider cleanup unconfirmed; manual inspection required"})
                return 1
            if effective_state(job) not in RUNNING_STATES:
                emit({"job_id": args.job_id, "state": effective_state(job), "note": "not running"})
                return 0
            generation = int(turn["turn"])
            marker = turn_files(job_dir, generation)["prompt"].with_suffix(".stop")
            marker.touch(exist_ok=True)
            deadline = time.monotonic() + args.grace + (26 if self.adapter.cli == "claude-bg" else 5)
            while time.monotonic() < deadline:
                current = current_turn(load_job(job_dir))
                if int(current["turn"]) != generation:
                    raise SystemExit("turn changed; no other turn was stopped")
                if current.get("state") not in RUNNING_STATES:
                    emit({"job_id": args.job_id, "state": current["state"]})
                    return 0 if current["state"] == "stopped" else 1
                time.sleep(.05)
            emit({"job_id": args.job_id, "state": current["state"],
                  "note": "stop requested; supervisor has not confirmed exit"})
            return 1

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
            if job_dir.is_symlink() or (job_dir / "job.json").is_symlink() or not (job_dir / "job.json").is_file():
                continue
            if args.job and job_dir.name not in args.job:
                continue
            try:
                with job_change_lock(job_dir):
                    job = load_job(job_dir)
                    if effective_state(job) in RUNNING_STATES or cleanup_unconfirmed(job):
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
            except (OSError, json.JSONDecodeError, SystemExit):
                # A concurrent mutator or another prune owns this job.
                continue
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
    p.add_argument("generation", type=int)
    p.set_defaults(func=lambda a: supervise(adapter, runtime.root(a), a.job_id, a.generation))
    return parser


def main(adapter: Adapter, script: str, argv: list[str] | None = None) -> int:
    configure_console()
    runtime = Runtime(adapter, pathlib.Path(script).resolve())
    args = build_parser(adapter, runtime).parse_args(argv)
    return int(args.func(args) or 0)

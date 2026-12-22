"""Native Windows process operations; loaded only on Windows."""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import subprocess
import sys
import tempfile
import time

kernel = c.WinDLL("kernel32", use_last_error=True)
handle = w.HANDLE
size_t = c.c_size_t
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 258
INVALID_HANDLE = c.c_void_p(-1).value


def api(name, result, *args):
    func = getattr(kernel, name)
    func.restype, func.argtypes = result, args
    return func


class ProcessEntry(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
        ("heap", size_t), ("module", w.DWORD), ("threads", w.DWORD),
        ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
        ("exe", w.WCHAR * 260),
    ]


class BasicJobLimits(c.Structure):
    _fields_ = [
        ("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
        ("min_working_set", size_t), ("max_working_set", size_t),
        ("active_process_limit", w.DWORD), ("affinity", size_t),
        ("priority_class", w.DWORD), ("scheduling_class", w.DWORD),
    ]


class ExtendedJobLimits(c.Structure):
    _fields_ = [
        ("basic", BasicJobLimits), ("io", c.c_ulonglong * 6),
        ("process_memory", size_t), ("job_memory", size_t),
        ("peak_process_memory", size_t), ("peak_job_memory", size_t),
    ]


open_process = api("OpenProcess", handle, w.DWORD, w.BOOL, w.DWORD)
close_handle = api("CloseHandle", w.BOOL, handle)
wait = api("WaitForSingleObject", w.DWORD, handle, w.DWORD)
snapshot = api("CreateToolhelp32Snapshot", handle, w.DWORD, w.DWORD)
first = api("Process32FirstW", w.BOOL, handle, c.POINTER(ProcessEntry))
next_process = api("Process32NextW", w.BOOL, handle, c.POINTER(ProcessEntry))
filetime = c.POINTER(w.FILETIME)
times = api("GetProcessTimes", w.BOOL, handle, filetime, filetime, filetime, filetime)
create_job = api("CreateJobObjectW", handle, c.c_void_p, w.LPCWSTR)
set_job = api("SetInformationJobObject", w.BOOL, handle, c.c_int, c.c_void_p, w.DWORD)
assign_job = api("AssignProcessToJobObject", w.BOOL, handle, handle)


def pid_alive(pid: int) -> bool:
    proc = open_process(SYNCHRONIZE, False, pid)
    if not proc:
        return c.get_last_error() == 5  # access denied is not evidence of exit
    try:
        return wait(proc, 0) == WAIT_TIMEOUT
    finally:
        close_handle(proc)


def identity(pid: int) -> str | None:
    proc = open_process(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
    if not proc:
        return None
    try:
        created, exited, kt, ut = (w.FILETIME() for _ in range(4))
        if wait(proc, 0) == WAIT_TIMEOUT and times(proc, *(c.byref(v) for v in (created, exited, kt, ut))):
            return str((created.dwHighDateTime << 32) + created.dwLowDateTime)
        return None
    finally:
        close_handle(proc)


def process_table() -> dict[int, tuple[int, int, float]]:
    snap = snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snap == INVALID_HANDLE:
        return {}
    result = {}
    try:
        entry = ProcessEntry()
        entry.size = c.sizeof(entry)
        ok = first(snap, c.byref(entry))
        while ok:
            cpu = 0.0
            proc = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, entry.pid)
            if proc:
                try:
                    created, exited, kernel_time, user_time = (w.FILETIME() for _ in range(4))
                    if times(proc, *(c.byref(item) for item in (created, exited, kernel_time, user_time))):
                        cpu = sum((item.dwHighDateTime << 32) + item.dwLowDateTime
                                  for item in (kernel_time, user_time)) / 10_000_000
                finally:
                    close_handle(proc)
            result[int(entry.pid)] = (int(entry.parent), 0, cpu)
            ok = next_process(snap, c.byref(entry))
        return result
    finally:
        close_handle(snap)


class ChildJob:
    """Own a worker and its descendants, including those surviving its exit."""

    def __init__(self, child):
        self.handle = create_job(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedJobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        # Popen owns this real process handle for its lifetime, avoiding PID reuse.
        if not set_job(self.handle, 9, c.byref(limits), c.sizeof(limits)) or not assign_job(
            self.handle, int(child._handle)
        ):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def close(self):
        if self.handle:
            close_handle(self.handle)
            self.handle = None


def gated_popen(argv: list[str], **kwargs):
    """Admit a trusted waiting bootstrap before it may spawn any provider code."""
    with tempfile.TemporaryDirectory(prefix="dlg-win-gate-") as directory:
        gate = Path(directory) / "go"
        ready = Path(directory) / "ready"
        boot = [sys.executable, "-B", str(Path(__file__).resolve()), str(gate), str(ready), *argv]
        proc = subprocess.Popen(boot, **kwargs)
        job = None
        try:
            job = ChildJob(proc)
            gate.touch()
            deadline = time.monotonic() + 10
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(.01)
            if not ready.exists():
                raise OSError("Windows worker did not acknowledge Job Object admission")
            return proc, job
        except BaseException:
            if job:
                job.close()
            elif proc.poll() is None:
                proc.kill()  # Only the waiting bootstrap; no provider has been started.
            proc.wait(timeout=10)
            raise


if __name__ == "__main__":
    gate, ready = (Path(value) for value in sys.argv[1:3])
    deadline = time.monotonic() + 12
    while not gate.exists() and time.monotonic() < deadline:
        time.sleep(.01)
    if not gate.exists():
        raise SystemExit(125)
    ready.touch()
    # All descendants inherit the already-assigned Job Object.
    raise SystemExit(subprocess.call(sys.argv[3:]))

"""Run risky work (parsing uploaded files) in a separate, short-lived process.

PDF and image parsers are large C and Python libraries handed bytes chosen by whoever sent
the file. A malformed or hostile file can make them spin for minutes or eat memory. Doing
the parsing in a child process means:

- a time limit really works: a stuck child is killed, the web server isn't;
- a memory limit (Linux and Windows) stops one file from starving the server;
- a crash in a C library takes down only the child.

The child is started fresh ("spawn"), so it shares nothing with the server but the
arguments it is given, and it returns only plain data.

The answer comes back as a pickle, read with an allow-list: only the few result types below
can be rebuilt. If a hostile file ever took over the child, an ordinary pickle would let it
run code in the server when the answer is read; with the allow-list it can only send data.

At most ISOLATION_MAX_PROCESSES children run at once in one server process (default: the
number of CPUs). A request that can't get a slot waits, but only within its own deadline:
the time limit counts from when the request arrived, not from when its child started, so a
queue of uploads can't hold a request open for many times the limit.

One company can't take every slot: `CompanyGate` lets each one use all slots but one, and
refuses at once when it already has several files in progress, so waiting uploads can't use
up the web server's request threads either.

This is damage limitation, not a sandbox. The child drops the server's settings from its
environment before it touches a file, but it runs as the same user, so code running inside
it could still read what that user can read. Containers and a separate user are the wall.
"""
from __future__ import annotations

import importlib
import io
import multiprocessing as mp
import os
import pickle
import threading
import time
from contextlib import contextmanager

from .importer import FileProblem

ALLOWED_RESULT_TYPES = {
    ("builtins", "set"), ("builtins", "frozenset"),
    ("datetime", "date"), ("datetime", "datetime"), ("datetime", "time"), ("datetime", "timedelta"),
    ("datetime", "timezone"), ("decimal", "Decimal"),
    ("invoice_detector.documents", "Extraction"), ("invoice_detector.importer", "Table"),
}


DEFAULT_TIMEOUT = 45   # seconds a request may spend reading one upload, waiting included


def _max_processes() -> int:
    value = os.environ.get("ISOLATION_MAX_PROCESSES", "").strip()
    # At least two by default, so one company's slow file never blocks everybody else's.
    return int(value) if value.isdigit() and int(value) > 0 else max(2, os.cpu_count() or 2)


MAX_PROCESSES = _max_processes()
_slots = threading.BoundedSemaphore(MAX_PROCESSES)


class TooManyFiles(Exception):
    """This company (or the server) already has as many files in progress as it may have."""


class CompanyGate:
    """Shares the readers between companies. Each may run at most all-but-one of them, and
    may have at most `per_company` requests running or waiting; the whole server at most
    `total`, which must stay well below the web server's 40 request threads."""

    def __init__(self, slots: int | None = None, per_company: int = 6, total: int = 24):
        self.running = max(1, (slots or MAX_PROCESSES) - 1)
        self.per_company, self.total = per_company, total
        self._lock = threading.Lock()
        self._companies: dict[str, list] = {}   # org -> [requests in progress, semaphore]
        self._in_progress = 0

    @contextmanager
    def enter(self, org: str, deadline: float):
        with self._lock:
            entry = self._companies.setdefault(org, [0, threading.BoundedSemaphore(self.running)])
            if entry[0] >= self.per_company or self._in_progress >= self.total:
                if not entry[0]:
                    del self._companies[org]
                raise TooManyFiles
            entry[0] += 1
            self._in_progress += 1
        try:
            if not entry[1].acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise TooManyFiles
            try:
                yield
            finally:
                entry[1].release()
        finally:
            with self._lock:
                self._in_progress -= 1
                entry[0] -= 1
                if not entry[0]:
                    del self._companies[org]


def deadline_after(seconds: float = DEFAULT_TIMEOUT, start: float | None = None) -> float:
    """A time.monotonic() deadline, `seconds` after `start` (default: now)."""
    return (time.monotonic() if start is None else start) + seconds


class _ResultUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str):
        if (module, name) not in ALLOWED_RESULT_TYPES:
            raise pickle.UnpicklingError(f"refused type {module}.{name}")
        return super().find_class(module, name)


def read_result(data: bytes):
    """Rebuild the child's answer, allowing only plain data and the known result types."""
    return _ResultUnpickler(io.BytesIO(data)).load()


def _send(conn, message) -> None:
    conn.send_bytes(pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL))


# What a reader needs from the environment. Everything else (keys, database addresses, API
# keys) is dropped before a file is opened.
_CHILD_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME",
              "USERPROFILE", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TESSDATA_PREFIX", "OMP_THREAD_LIMIT"}


def _drop_secrets() -> None:
    for name in list(os.environ):
        if name.upper() not in _CHILD_ENV and not name.upper().startswith("PYTHON"):
            del os.environ[name]


def _limit_memory(limit: int) -> bool:
    """Cap this process's memory. True if the platform let us."""
    if os.name == "nt":
        return _limit_memory_windows(limit)
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        return True
    except (ImportError, ValueError, OSError):
        return False   # macOS: the time limit still applies


def _limit_memory_windows(limit: int) -> bool:
    """Put this process in a job object with a per-process memory limit."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    info = Extended()
    info.Basic.LimitFlags = 0x100   # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    info.ProcessMemoryLimit = limit
    job = kernel.CreateJobObjectW(None, None)   # the handle stays open for the life of the process
    return bool(job and kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
                and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()))


def _child(conn, target: str, args: tuple, memory_mb: int) -> None:
    try:
        _drop_secrets()
        if memory_mb:
            _limit_memory(memory_mb * 1024 * 1024)
        module, name = target.split(":")
        result = getattr(importlib.import_module(module), name)(*args)
        _send(conn, ("ok", result))
    except FileProblem as exc:
        _send(conn, ("problem", str(exc)))
    except MemoryError:
        _send(conn, ("problem", "This file needs too much memory to read. Try a smaller or simpler file."))
    except BaseException as exc:  # never let the details of a parser crash reach the user
        _send(conn, ("error", type(exc).__name__))
    finally:
        conn.close()


def run_isolated(target: str, *args, timeout: float = DEFAULT_TIMEOUT, memory_mb: int = 2048,
                 deadline: float | None = None):
    """Call "package.module:function"(*args) in a child process and return its result.
    Raises FileProblem with a readable message if the file can't be read in time.

    deadline (time.monotonic()) is when the caller's time is up, waiting for a free slot
    included; without one, it is `timeout` seconds from now."""
    if deadline is None:
        deadline = deadline_after(timeout)
    allowed = max(1, round(deadline - time.monotonic()))
    if not _slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise FileProblem("The server is busy reading other files. Try again in a minute.")
    try:
        ctx = mp.get_context("spawn")
        receive, send = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_child, args=(send, target, args, memory_mb), daemon=True)
        proc.start()
        send.close()
        try:
            if not receive.poll(max(0.0, deadline - time.monotonic())):
                raise FileProblem(f"Reading this file took longer than {allowed} seconds, so it was stopped. "
                                  "It may be damaged, or far larger than an invoice.")
            try:
                kind, value = read_result(receive.recv_bytes(256 * 1024 * 1024))
            except (EOFError, OSError, pickle.UnpicklingError, ValueError, TypeError):
                raise FileProblem("This file could not be read (the reader stopped unexpectedly).") from None
        finally:
            if proc.is_alive():
                proc.kill()
            proc.join(5)
            receive.close()
    finally:
        _slots.release()
    if kind == "ok":
        return value
    if kind == "problem":
        raise FileProblem(value)
    raise FileProblem("This file could not be read. It may be damaged.")

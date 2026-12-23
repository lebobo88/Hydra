"""Terminate a vendor CLI started anywhere under the pytest process (Hydra#246).

Windows only, and only for the suite. The pytest process joins a job object, so
every descendant is in it however it was launched. The kernel reports each new
process to an I/O completion port, and a daemon thread terminates one whose
image is ``claude``, ``codex`` or ``agy`` (``.exe``/``.com``) and is not a
stand-in.

This is a backstop. It acts just after a process is created, so a real CLI may
run briefly first. It can also act before the caller's ``CreateProcess`` has
returned, and that call then raises ``OSError`` instead of returning a process.

A process is only touched through a handle opened first, on which both its image
and its membership of this job were checked. Nothing is looked up by name, and
the job has no limit that changes how a process lives or dies.
"""
from __future__ import annotations

import ctypes
import os
import threading
from collections import deque
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from hydra_core import vendor_guard

KILL_EXIT_CODE = 98  # the stand-ins use 97

_TERMINATE, _QUERY = 0x0001, 0x1000  # process access rights
_BREAKAWAY_OK, _SILENT_BREAKAWAY_OK = 0x800, 0x1000
_PID_LIST, _PORT, _EXTENDED_LIMITS = 3, 7, 9  # job information classes
_NEW_PROCESS = 6
_SYNC_KEY = 1  # completion key of our own messages
_JOB_QUERY = 0x0004


class _Port(ctypes.Structure):
    _fields_ = [("key", ctypes.c_void_p), ("port", wintypes.HANDLE)]


class _Limits(ctypes.Structure):
    """``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``; only the flags are used."""

    _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", wintypes.DWORD),
                ("rest", ctypes.c_byte * (124 if ctypes.sizeof(ctypes.c_void_p) == 8 else 92))]


class _PidList(ctypes.Structure):
    _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                ("pids", ctypes.c_size_t * 8192)]


def limit_flags(in_job: bool, current: int) -> int:
    """Allow breakaway from our job exactly when it was allowed without it.

    ``CREATE_BREAKAWAY_FROM_JOB`` then succeeds or fails as it did before.
    """
    allowed = not in_job or current & (_BREAKAWAY_OK | _SILENT_BREAKAWAY_OK)
    return _BREAKAWAY_OK if allowed else 0


def _kernel32() -> ctypes.WinDLL:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    h, d, b, v = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.c_void_p
    for name, restype, argtypes in (
        ("GetCurrentProcess", h, ()),
        ("CreateJobObjectW", h, (v, wintypes.LPCWSTR)),
        ("OpenJobObjectW", h, (d, b, wintypes.LPCWSTR)),
        ("AssignProcessToJobObject", b, (h, h)),
        ("IsProcessInJob", b, (h, h, v)),
        ("SetInformationJobObject", b, (h, ctypes.c_int, v, d)),
        ("QueryInformationJobObject", b, (h, ctypes.c_int, v, d, v)),
        ("CreateIoCompletionPort", h, (h, h, ctypes.c_size_t, d)),
        ("GetQueuedCompletionStatus", b, (h, v, v, v, d)),
        ("PostQueuedCompletionStatus", b, (h, d, ctypes.c_size_t, v)),
        ("OpenProcess", h, (d, b, d)),
        ("TerminateProcess", b, (h, wintypes.UINT)),
        ("GetProcessTimes", b, (h, v, v, v, v)),
        ("GetSystemTimeAsFileTime", None, (v,)),
        ("K32GetProcessImageFileNameW", d, (h, wintypes.LPWSTR, d)),
        ("QueryFullProcessImageNameW", b, (h, d, wintypes.LPWSTR, v)),
        ("CloseHandle", b, (h,)),
    ):
        function = getattr(k, name)
        function.restype, function.argtypes = restype, argtypes
    return k


class Watcher:
    """One session's job object, completion port and thread.

    ``registry`` lists what is not this watcher's to terminate: ``dir`` lines
    name stand-in directories, ``job`` lines the jobs of nested pytest sessions,
    which watch their own processes while they run.
    """

    def __init__(self, report: Callable[[str], None], registry: Path, name: str) -> None:
        self._report = report
        self._registry = registry
        self._k = k = _kernel32()
        self._ntdll = ctypes.WinDLL("ntdll")
        self._ntdll.NtQueryInformationProcess.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p)
        self._handled: set[tuple[int, int]] = set()  # (pid, creation time)
        self._windows: list[list[int | None]] = []  # live_daemon tests: [start, end]
        self._exempt: dict[int, int] = {}  # pid -> creation time
        self._waiting: deque[threading.Event] = deque()

        this = k.GetCurrentProcess()
        in_job, current = wintypes.BOOL(), _Limits()
        self._check(k.IsProcessInJob(this, None, ctypes.byref(in_job)))
        if in_job:
            self._check(k.QueryInformationJobObject(
                None, _EXTENDED_LIMITS, ctypes.byref(current), ctypes.sizeof(current), None))
        self.flags = limit_flags(bool(in_job), current.flags)

        self._job = self._check(k.CreateJobObjectW(None, name))
        limits = _Limits(flags=self.flags)
        self._check(k.SetInformationJobObject(
            self._job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)))
        self._port = self._check(k.CreateIoCompletionPort(wintypes.HANDLE(-1), None, 0, 1))
        port = _Port(None, self._port)
        self._check(k.SetInformationJobObject(
            self._job, _PORT, ctypes.byref(port), ctypes.sizeof(port)))
        self._check(k.AssignProcessToJobObject(self._job, this))
        threading.Thread(target=self._run, name="vendor-guard-watcher", daemon=True).start()

    def _check(self, result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    # -- the thread --------------------------------------------------------

    def _run(self) -> None:
        message, key, value = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
        while True:
            if not self._k.GetQueuedCompletionStatus(
                    self._port, ctypes.byref(message), ctypes.byref(key),
                    ctypes.byref(value), 0xFFFFFFFF):
                self._report("process watcher stopped: could not read its completion port")
                return
            if key.value == _SYNC_KEY:
                done = self._waiting.popleft()
                self._guarded(self._reconcile)
                done.set()
            else:
                self._on_message(message.value, value.value)

    def _on_message(self, message: int, pid: int | None) -> None:
        if message == _NEW_PROCESS and pid:
            self._guarded(self._inspect, pid)

    def _guarded(self, function, *args) -> None:
        try:
            function(*args)
        except Exception as exc:  # an unwatched run must not pass
            self._report(f"process watcher failed: {exc!r}")

    def _reconcile(self) -> None:
        """Inspect every process in the job; notifications can be lost."""
        listed = _PidList()
        self._k.QueryInformationJobObject(
            self._job, _PID_LIST, ctypes.byref(listed), ctypes.sizeof(listed), None)
        for pid in listed.pids[:listed.count]:
            self._inspect(pid)

    def sync(self, timeout: float = 30.0) -> None:
        """Return once everything reported so far has been dealt with."""
        done = threading.Event()
        self._waiting.append(done)
        self._k.PostQueuedCompletionStatus(self._port, 0, _SYNC_KEY, None)
        if not done.wait(timeout):
            self._report(f"process watcher did not answer within {timeout:.0f}s")

    # -- one process -------------------------------------------------------

    def contains(self, handle: int, job: int | None = None) -> bool:
        result = wintypes.BOOL()
        ok = self._k.IsProcessInJob(handle, job or self._job, ctypes.byref(result))
        return bool(ok and result.value)

    def _image(self, handle: int) -> str:
        """The image path, also for an exited process somebody still holds."""
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if self._k.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return buffer.value
        if self._k.K32GetProcessImageFileNameW(handle, buffer, len(buffer)):
            return "\\\\?\\GLOBALROOT" + buffer.value
        return ""

    def _created(self, handle: int) -> int:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self._k.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return 0
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime

    def _inspect(self, pid: int) -> None:
        handle = self._k.OpenProcess(_QUERY | _TERMINATE, False, pid)
        if not handle:  # may not be terminated; still try to see what it is
            handle = self._k.OpenProcess(_QUERY, False, pid)
        if not handle:
            return  # gone, with no handle left anywhere: nothing can be learnt
        try:
            created = self._created(handle)
            exempt = bool(self._windows) and self._is_exempt(handle, pid, created)
            image = self._image(handle)
            stem, suffix = os.path.splitext(os.path.basename(image).lower())
            if stem not in vendor_guard.VENDOR_CLIS or suffix not in (".exe", ".com"):
                return
            # The pid may have been reused by a process that is not ours.
            if not self.contains(handle) or (pid, created) in self._handled:
                return
            if exempt or self._not_ours(handle, os.path.dirname(image)):
                return
            self._handled.add((pid, created))
            done = self._k.TerminateProcess(handle, KILL_EXIT_CODE)
            self._report(
                f"vendor CLI process {image!r} (pid {pid}) found by the process watcher; "
                + ("terminated" if done else "it had exited or could not be terminated"))
        finally:
            self._k.CloseHandle(handle)

    def _not_ours(self, handle: int, folder: str) -> bool:
        """A stand-in, or a process a nested session is watching."""
        try:
            lines = self._registry.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return False
        for line in lines:
            kind, _, value = line.partition("\t")
            if kind == "dir":
                try:
                    if os.path.samefile(folder, value):
                        return True
                except OSError:
                    pass
            elif kind == "job":
                job = self._k.OpenJobObjectW(_JOB_QUERY, False, value)
                if job:  # the name goes away with its session
                    try:
                        if self.contains(handle, job):
                            return True
                    finally:
                        self._k.CloseHandle(job)
        return False

    # -- live_daemon -------------------------------------------------------

    def _now(self) -> int:
        now = wintypes.FILETIME()
        self._k.GetSystemTimeAsFileTime(ctypes.byref(now))
        return now.dwHighDateTime << 32 | now.dwLowDateTime

    def open_window(self) -> None:
        self._windows.append([self._now(), None])

    def close_window(self) -> None:
        self._windows[-1][1] = self._now()

    def _is_exempt(self, handle: int, pid: int, created: int) -> bool:
        """Started by a live_daemon test: a child of pytest created while one
        ran, or a child of such a process, at any later time."""
        info = (ctypes.c_size_t * 6)()  # PROCESS_BASIC_INFORMATION
        if self._ntdll.NtQueryInformationProcess(
                handle, 0, info, ctypes.sizeof(info), None):
            return False
        parent = info[5]
        born = self._exempt.get(parent)
        if (born is not None and born <= created) or (
                parent == os.getpid()
                and any(start <= created and (end is None or created <= end)
                        for start, end in self._windows)):
            self._exempt[pid] = created
            return True
        if self._exempt.get(pid) != created:
            self._exempt.pop(pid, None)  # a reused pid
            return False
        return True

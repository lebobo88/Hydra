"""Terminate a vendor CLI started anywhere under the pytest process (Hydra#246).

Windows only, and only for the suite. The pytest process joins a job object, so
every descendant is in it however it was launched. The kernel reports each new
process to an I/O completion port, and a daemon thread terminates one that is
not a stand-in and whose image is ``claude``, ``codex`` or ``agy``
(``.exe``/``.com``), or is a script host (node, bun, deno, python) running a
vendor CLI's script (:func:`hydra_core.vendor_guard.vendor_script`). A host
whose command line cannot be read while it is alive is not terminated; the
teardown listing fails the run for it.

This is a backstop. It acts just after a process is created, so a real CLI may
run briefly first. It can also act before the caller's ``CreateProcess`` has
returned, and that call then raises ``OSError`` instead of returning a process.

A process is only touched through a handle opened first, on which both its image
and its membership of this job were checked. Nothing is looked up by name.

The job has no limits at all, so it kills nothing when pytest exits. Being in it
does change two things for the processes under pytest. None can leave it:
``CreateProcess`` with ``CREATE_BREAKAWAY_FROM_JOB`` fails with access denied
(``proc.popen_detached`` then retries without the flag). And a surrounding job
that children could leave, by asking or silently, now keeps them too, so they
die with it if it is torn down.

A process a service starts for the caller (WMI, the task scheduler, COM,
elevation) is not a descendant and is not in the job.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from hydra_core import vendor_guard

KILL_EXIT_CODE = 98  # the stand-ins use 97

_TERMINATE, _QUERY = 0x0001, 0x1000  # process access rights
_PID_LIST, _PORT = 3, 7  # job information classes
_NEW_PROCESS = 6
_SYNC_KEY = 1  # completion key of our own messages
_JOB_QUERY = 0x0004
_ACCESS_DENIED = 5  # OpenProcess on a live process; a gone one gives 87
_STILL_ACTIVE = 259
_COMMAND_LINE = 60  # ProcessCommandLineInformation
_READS = 25  # tries, 2 ms apart, at a command line that is not there yet
_LISTINGS = 10  # tries, 5 ms apart, at a job listing without exiting processes


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("maximum", ctypes.c_ushort),
                ("buffer", ctypes.c_void_p)]


class _Port(ctypes.Structure):
    _fields_ = [("key", ctypes.c_void_p), ("port", wintypes.HANDLE)]


class _PidList(ctypes.Structure):
    _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                ("pids", ctypes.c_size_t * 8192)]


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
        ("GetExitCodeProcess", b, (h, v)),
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
        self._denied: set[int] = set()  # pids reported as unopenable
        self._windows: list[list[int | None]] = []  # live_daemon tests: [start, end]
        self._exempt: dict[int, int] = {}  # pid -> creation time
        self._waiting: deque[threading.Event] = deque()

        # No limits are set, so nothing can break away from this job.
        self._job = self._check(k.CreateJobObjectW(None, name))
        self._port = self._check(k.CreateIoCompletionPort(wintypes.HANDLE(-1), None, 0, 1))
        port = _Port(None, self._port)
        self._check(k.SetInformationJobObject(
            self._job, _PORT, ctypes.byref(port), ctypes.sizeof(port)))
        self._check(k.AssignProcessToJobObject(self._job, k.GetCurrentProcess()))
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
        for pid in self._listed():
            self._inspect(pid, final=True)

    def _listed(self) -> list[int]:
        """The pids in the job."""
        listed = _PidList()
        for _ in range(_LISTINGS):
            ok = self._k.QueryInformationJobObject(
                self._job, _PID_LIST, ctypes.byref(listed), ctypes.sizeof(listed), None)
            error = ctypes.get_last_error()
            # A successful call was not cut short by the buffer: a process still
            # exiting counts as assigned but is left out of the list.
            if not ok or listed.count >= listed.assigned:
                break
            time.sleep(0.005)
        if not ok:  # part of the run is unwatched
            self._report(
                f"process watcher failed: could not list the job (error {error}, "
                f"{listed.count} of {listed.assigned} processes)")
        return listed.pids[:listed.count]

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

    def _alive(self, handle: int) -> bool:
        code = wintypes.DWORD()
        ok = self._k.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == _STILL_ACTIVE

    def _command_line(self, handle: int) -> str | None:
        """The process's command line; ``None`` if it cannot be read.

        It can be missing for a moment while a process is being created.
        """
        size = wintypes.ULONG()
        query = self._ntdll.NtQueryInformationProcess
        for _ in range(_READS):
            query(handle, _COMMAND_LINE, None, 0, ctypes.byref(size))
            if size.value:
                data = ctypes.create_string_buffer(size.value)
                if not query(handle, _COMMAND_LINE, data, size, None):
                    text = _UnicodeString.from_buffer(data)
                    if text.length:
                        return ctypes.wstring_at(text.buffer, text.length // 2)
            if not self._alive(handle):
                return None
            time.sleep(0.002)
        return None

    def _cannot_open(self, pid: int) -> None:
        """A process in the job that is alive and may not even be queried."""
        if pid not in self._denied and pid in self._listed():
            self._denied.add(pid)
            self._report(f"process watcher failed: pid {pid} is in the job but could not be "
                         "opened (access denied), so it was not checked")

    def _inspect(self, pid: int, final: bool = False) -> None:
        """Deal with one process. ``final`` is the teardown listing."""
        handle = self._k.OpenProcess(_QUERY | _TERMINATE, False, pid)
        if not handle:  # may not be terminated; still try to see what it is
            handle = self._k.OpenProcess(_QUERY, False, pid)
        if not handle:
            # Otherwise gone, with no handle left anywhere: nothing can be learnt.
            if ctypes.get_last_error() == _ACCESS_DENIED:
                self._cannot_open(pid)
            return
        try:
            created = self._created(handle)
            exempt = bool(self._windows) and self._is_exempt(handle, pid, created)
            image = self._image(handle)
            stem, suffix = os.path.splitext(os.path.basename(image).lower())
            native = stem in vendor_guard.VENDOR_CLIS
            if suffix not in (".exe", ".com") or not (native or vendor_guard.script_host(stem)):
                return
            # The pid may have been reused by a process that is not ours.
            if not self.contains(handle) or (pid, created) in self._handled or exempt:
                return
            target, found = image, f"vendor CLI process {image!r}"
            if not native:
                line = self._command_line(handle)
                if line is None:
                    # Left running: it may be anything. The run fails instead.
                    if final and self._alive(handle) and not self._not_ours(handle, ""):
                        self._handled.add((pid, created))
                        self._report(f"process watcher failed: could not read the command line "
                                     f"of script host {image!r} (pid {pid}), so it was not checked")
                    return
                target = vendor_guard.vendor_script(stem, vendor_guard.split_command_line(line))
                if not target:
                    return
                found = f"vendor CLI script {target!r} run by {image!r}"
            if self._not_ours(handle, os.path.dirname(target)):
                return
            self._handled.add((pid, created))
            done = self._k.TerminateProcess(handle, KILL_EXIT_CODE)
            self._report(
                f"{found} (pid {pid}) found by the process watcher; "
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

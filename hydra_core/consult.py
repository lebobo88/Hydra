"""Consult-tier state store with a kernel-held lock (W4.1 s1).

All consult state lives in ``<project_root>/.hydra/consults/state.json``::

    {version: 1, entries: {consult_id: entry}, spent_usd: float,
     charged_keys: [str], close_results: {consult_id: result}}

Every read-modify-write goes through :func:`_transact`, which holds an OS
byte-range lock (``msvcrt.locking`` / ``fcntl.flock``) on ``state.lock``. The
kernel releases that lock when the holder dies, so there is no owner-pid
bookkeeping and no stale-lock cleanup: the lock file is created once and never
deleted or renamed. Stdlib and ``hydra_core`` only.
"""
from __future__ import annotations

import errno
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .strict_json import dumps_strict

STATE_VERSION = 1
_STATE_FILE = "state.json"
_LOCK_FILE = "state.lock"
_POLL_S = 0.05


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "entries": {},
        "spent_usd": 0.0,
        "charged_keys": [],
        "close_results": {},
    }


def consults_dir(project_root: Path) -> Path:
    """Return (creating it) ``<project_root>/.hydra/consults``."""
    d = Path(project_root) / ".hydra" / "consults"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------- kernel lock ----------

if os.name == "nt":
    # msvcrt.locking reports a held lock as EACCES (or EDEADLK after its retries).
    _CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK})
else:
    # fcntl.flock(LOCK_NB) reports a held lock as EACCES or EAGAIN/EWOULDBLOCK.
    _CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK})


def _is_contention(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in _CONTENTION_ERRNOS


def _os_lock(fd: int) -> None:
    """Try-acquire the lock on ``fd`` without blocking; raise OSError if busy."""
    if os.name == "nt":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == "nt":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _state_lock(consults_dir: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold the consult kernel lock; raise TimeoutError if still busy at deadline."""
    lock_path = os.path.join(os.fspath(consults_dir), _LOCK_FILE)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                _os_lock(fd)
                break
            except OSError as exc:
                if not _is_contention(exc):
                    raise  # permanent failure: bad fd/path/permissions
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"consult state lock busy after {timeout_s}s: {lock_path}"
                    ) from None
                time.sleep(_POLL_S)
        try:
            yield
        finally:
            _os_unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def _with_lock(consults_dir: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold the SAME kernel lock as :func:`_transact` without reading/committing state.

    For short side-effect critical sections (e.g. trace appends). NOT re-entrant:
    it must never be nested inside :func:`_transact` or inside itself -- the
    inner acquire opens a fresh fd, finds the lock busy, and times out.
    """
    with _state_lock(consults_dir, timeout_s):
        yield


# ---------- state read / commit ----------

def _read_state(consults_dir: Path) -> dict[str, Any]:
    path = Path(consults_dir) / _STATE_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _default_state()
    state = json.loads(raw)
    base = _default_state()
    base.update(state)
    return base


def _commit_state(consults_dir: Path, new_state: dict[str, Any]) -> None:
    """Atomically replace state.json. Call only while the lock is held."""
    d = Path(consults_dir)
    tmp = d / f".state-{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(dumps_strict(new_state, label="consult_state", sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, d / _STATE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _transact(
    consults_dir: Path,
    mutate: Callable[[dict[str, Any]], tuple[Optional[dict[str, Any]], Any]],
    *,
    timeout_s: float = 10.0,
) -> Any:
    """Lock, read state, run ``mutate(state) -> (new_state | None, result)``, commit.

    ``mutate`` must be pure (no I/O). A ``None`` new_state commits nothing. An
    exception from ``mutate`` or the commit propagates with nothing committed.
    """
    with _state_lock(consults_dir, timeout_s):
        state = _read_state(consults_dir)
        new_state, result = mutate(state)
        if new_state is not None:
            _commit_state(consults_dir, new_state)
        return result

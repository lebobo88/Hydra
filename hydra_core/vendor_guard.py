"""Refuse to start a real vendor CLI from the test suite (Hydra#246).

Under ``HYDRA_TEST_NO_DAEMONS=1`` -- the switch that already stops the
dispatcher forking stdio daemons (E2-26) -- starting ``claude``, ``codex`` or
``agy`` raises :class:`VendorCLIBlocked` and records the attempt. The record is
what fails the test: callers such as ``squad_node._run_claude_cli`` swallow
every exception.

The check is a ``sys.addaudithook`` hook on ``subprocess.Popen``. Every
subprocess start in CPython raises that event (``subprocess.run``,
``proc.run_text``, ``popen_detached``, asyncio and anyio process creation), and
a test that replaces the subprocess function with a fake never raises it.
``hydra_core/__init__`` installs the hook, so a Python child process that
imports ``hydra_core`` and inherits the variable is covered too.

Once installed the hook stays armed for the life of the process, so a test that
deletes the variable to exercise a gateway path keeps the protection. Only
:func:`suspended` (the ``live_daemon`` marker) lifts it. With the variable unset
at import nothing is installed.

A program named by an explicit path under a temporary directory is a test's
own fake and is allowed. A bare name resolved through ``PATH`` never is.
"""
from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

__all__ = ["VendorCLIBlocked", "install", "suspended", "drain"]

ENABLE_ENV = "HYDRA_TEST_NO_DAEMONS"
VENDOR_CLIS = frozenset({"claude", "codex", "agy"})
LOG_NAME = "vendor-cli-blocked.log"

_SHELLS = frozenset({"cmd", "sh", "bash", "powershell", "pwsh"})
_SHELL_COMMAND_FLAGS = frozenset({"/c", "-c", "-command"})
_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1", ".com")

_installed = False
_suspended = False
_attempts: list[str] = []
# Log file -> characters already reported. Holds every HYDRA_HOME this process
# or a child it started may write to.
_logs: dict[Path, int] = {}


class VendorCLIBlocked(RuntimeError):
    """A test tried to start a real vendor CLI."""


def _tokens(command: str) -> list[str]:
    return [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command)]


def _stem(token: str) -> str:
    name = re.split(r"[\\/]", token.strip("\"'"))[-1].lower()
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _is_temp_fake(program: str) -> bool:
    if not re.search(r"[\\/]", program):
        return False
    path = Path(program.strip("\"'")).resolve()
    roots = (
        Path(tempfile.gettempdir()),
        Path(__file__).resolve().parents[1] / ".tmp-pytest",
    )
    return any(path.is_relative_to(root.resolve()) for root in roots)


def _shell_programs(command: str) -> list[str]:
    """First word of each command in a shell command line."""
    command = command.strip()
    if len(command) > 1 and command[0] == command[-1] == '"':
        command = command[1:-1]
    found = []
    for segment in re.split(r"[;&|\n]+", command):
        words = _tokens(segment)
        if words:
            found.append(words[0])
    return found


def _programs(executable: Any, args: Any) -> list[str]:
    """Every program a ``subprocess.Popen`` audit event would start."""
    # Windows reports the joined command line, POSIX the argument list.
    if isinstance(args, (str, bytes)):
        argv = _tokens(os.fsdecode(args))
    else:
        argv = [os.fsdecode(a) for a in args]
    found = [os.fsdecode(executable)] if executable else []
    if not argv:
        return found
    found.append(argv[0])
    if _stem(argv[0]) in _SHELLS:
        for index, word in enumerate(argv[1:], start=1):
            if word.lower() in _SHELL_COMMAND_FLAGS:
                found += _shell_programs(" ".join(argv[index + 1:]))
                break
    return found


def _watch(home: str | None) -> None:
    if not home:
        return
    path = Path(home) / LOG_NAME
    if path not in _logs:
        _logs[path] = len(_read(path))


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _block(program: str, cwd: Any) -> None:
    message = (
        f"refused to start vendor CLI {program!r} (cwd={cwd!r}) under "
        f"{ENABLE_ENV}=1; give the test a fake, or mark it live_daemon"
    )
    _attempts.append(message)
    home = os.environ.get("HYDRA_HOME")
    if home:
        try:
            with open(Path(home) / LOG_NAME, "a", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()}\t{message}\n")
        except OSError:
            pass
    raise VendorCLIBlocked(message)


def _hook(event: str, event_args: tuple) -> None:
    if _suspended or event not in ("subprocess.Popen", "os.system"):
        return
    cwd = None
    if event == "os.system":
        programs = _shell_programs(os.fsdecode(event_args[0]))
    else:
        executable, args, cwd, env = event_args
        _watch(os.environ.get("HYDRA_HOME"))
        if env is not None:
            _watch(env.get("HYDRA_HOME"))
        programs = _programs(executable, args)
    for program in programs:
        if _stem(program) in VENDOR_CLIS and not _is_temp_fake(program):
            _block(program, cwd)


def install() -> None:
    """Arm the guard if the test variable is set. Idempotent."""
    global _installed
    if _installed or os.environ.get(ENABLE_ENV) != "1":
        return
    _watch(os.environ.get("HYDRA_HOME"))
    sys.addaudithook(_hook)
    _installed = True


@contextlib.contextmanager
def suspended() -> Iterator[None]:
    """Lift the guard in this process (``live_daemon`` tests only)."""
    global _suspended
    before, _suspended = _suspended, True
    try:
        yield
    finally:
        _suspended = before


def drain() -> list[str]:
    """Blocked attempts not yet reported, from this process and its children."""
    found = list(_attempts)
    _attempts.clear()
    own = f"{os.getpid()}\t"
    for path, seen in list(_logs.items()):
        text = _read(path)
        _logs[path] = len(text)
        found += [
            f"[child process {line.split(chr(9))[0]}] {line.split(chr(9), 1)[-1]}"
            for line in text[seen:].splitlines()
            if line and not line.startswith(own)
        ]
    return found

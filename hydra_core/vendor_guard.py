"""Refuse to start a real vendor CLI from the test suite (Hydra#246).

The suite has two layers against starting ``claude``, ``codex`` or ``agy``, and
a third on Windows.

**This module, in process.** Under ``HYDRA_TEST_NO_DAEMONS=1`` -- the switch
that already stops the dispatcher forking stdio daemons (E2-26) -- a start
raises :class:`VendorCLIBlocked` and records the attempt. The record is what
fails the test: callers such as ``squad_node._run_claude_cli`` swallow every
exception. The check is a ``sys.addaudithook`` hook on ``subprocess.Popen`` and
``os.system``. Every subprocess start in CPython raises the former
(``subprocess.run``, ``proc.run_text``, ``popen_detached``, asyncio and anyio
process creation), and a test that replaces the subprocess function with a fake
never raises it. ``hydra_core/__init__`` installs the hook, and under the suite
``tests/_vendor_guard_site/sitecustomize.py`` installs it in Python children
that never import ``hydra_core``. That file loads this module by path, so this
module must import only the standard library. A child in which the install
fails says so in the session log, which fails the run.

A shell's command line is read too (``bash -lc``, ``cmd /k``, ``pwsh -co``, a
positional ``powershell`` command), including a program behind ``VAR=value``,
``call``, ``start``, ``exec``, ``env`` or ``&``. Matching is by program name.
On Windows the hook also refuses any program that sits beside a real vendor
``.exe`` or ``.com``, because that program would find it first by bare name.

**Stand-ins on PATH.** ``tests/_vendor_guard_plugin.py`` writes refusing
``claude``, ``codex`` and ``agy`` stand-ins for each session and puts them first
on the suite's ``PATH``, so they do not depend on how a child is launched: shell
scripts, and on Windows ``.cmd`` files and ``.exe`` launchers built with the one
inside pip (a bare name handed to ``CreateProcess`` finds nothing else). A
session that cannot build the ``.exe`` ones does not start. On Windows it also
drops the ``PATH`` directories holding a real CLI, and refuses to start if a
real ``.exe`` or ``.com`` would still win: in a directory it has to keep, or in
one ``CreateProcess`` searches before ``PATH``. It sets
``NoDefaultCurrentDirectoryInExePath``, after which ``CreateProcess``, cmd and
node no longer look in the working directory (``Start-Process`` still does). The
stand-ins stay after the session, so a process that outlives it is still
refused; a later session removes them once the session has ended and is a day
old.

**The process watcher (Windows).** ``tests/_vendor_guard_watcher.py`` puts the
pytest process in a job object and terminates any descendant whose image is
``claude``, ``codex`` or ``agy`` (``.exe``/``.com``) and not a stand-in, however
it was launched. It is a backstop: it acts just after the process is created,
so a real CLI may run briefly. A session that cannot set it up does not start.

The job sets no limits, so it kills nothing when pytest exits, but it does
affect the processes under pytest. None can leave it:
``CREATE_BREAKAWAY_FROM_JOB`` fails with access denied, and
``proc.popen_detached`` (used for smoke jobs) retries without the flag, so its
child is watched like any other. A surrounding job that a child could have left,
by asking or silently, keeps it as well, so it dies with that job if the host or
CI runner tears it down.

All layers report to the session's log. A stand-in has the path written into
it. This hook gets it from ``HYDRA_TEST_VENDOR_LOG``, which a Python child
started under the suite can also recover through its ``PYTHONPATH``. A process
without a usable log writes the attempt to stderr and still refuses.

Once installed the hook stays armed for the life of the process, so a test that
deletes the variable to exercise a gateway path keeps the protection. The only
opt-out is the ``live_daemon`` marker (:func:`suspended`, the original ``PATH``,
and no watcher action on a child of pytest created while the test runs, or on
that child's descendants). With the variable unset at import the hook is not
installed.

Limits:

* The watcher matches image names. A CLI that runs as another program (an npm
  ``claude`` is ``node.exe``) or a renamed copy is not seen by it. The other two
  layers still cover the names on the command line and on ``PATH``.
* Its window: the process exists, and may have done something, before it is
  terminated. Processes it has started by then are terminated only if they are
  vendor-named too.
* A process that has exited, with no handle to it left anywhere, cannot be
  opened when the watcher gets to it: nothing is recorded, not even its name.
  Windows also does not guarantee job notifications; each test's teardown lists
  the job, which catches only what is still running.
* A process a service starts for the caller (WMI, the task scheduler, COM,
  elevation) is not a descendant of pytest, so it is not in the job and not
  watched.
* Off Windows there is no watcher: an absolute path to a real CLI, or a replaced
  ``PATH`` (``bash -l`` included), in a process this hook cannot see (``-I``,
  ``-S``, ``-E``, a replaced ``PYTHONPATH``, anything not Python) is not caught.
* After pytest exits nothing watches, and nothing reads the log. A surviving
  process still meets the stand-ins until a later session removes them, a day
  or more on.
* A live_daemon test's descendant is no longer recognised if an intermediate
  parent exited unseen; it is then terminated like any other.

This hook alone, in a child that lost both ``HYDRA_TEST_VENDOR_LOG`` and the
``PYTHONPATH`` it is recovered from, refuses and says so on stderr only. The
stand-ins do not depend on either.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

__all__ = ["VendorCLIBlocked", "install", "set_session_log", "suspended", "record", "drain"]

ENABLE_ENV = "HYDRA_TEST_NO_DAEMONS"
LOG_ENV = "HYDRA_TEST_VENDOR_LOG"
VENDOR_CLIS = frozenset({"claude", "codex", "agy"})
# A file the suite puts beside a session's stand-in directory.
MARKER = "hydra-vendor-guard"

_NATIVE = (".exe", ".com")  # what Windows starts by bare name
_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1", ".com")
_POSIX_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ash", "ksh"})
_POWERSHELLS = frozenset({"powershell", "pwsh"})
# PowerShell parameters whose value is the next argument (any prefix will do).
_POWERSHELL_VALUED = (
    "configurationname", "custompipename", "encodedcommand", "executionpolicy",
    "inputformat", "outputformat", "psconsolefile", "settingsfile", "version",
    "windowstyle", "workingdirectory",
)
_POWERSHELL_VALUED_ALIASES = frozenset({"ec", "ep", "if", "of", "wd"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_QUOTED = r'"(?:\\.|[^"\\])*"'
# One argument of a command line.
_ARGUMENT = re.compile(rf'(?:{_QUOTED}|[^\s"])+')
# A shell word, or a run of command separators.
_SHELL_TOKEN = re.compile(
    rf"""(?P<separator>[;&|\n]+)|(?P<word>(?:{_QUOTED}|'[^']*'|[^\s;&|"'])+)""")

_installed = False
_suspended = False
_attempts: list[str] = []
_log: Path | None = None
_log_seen = 0


class VendorCLIBlocked(RuntimeError):
    """A test tried to start a real vendor CLI."""


def _unquote(word: str) -> str:
    if len(word) > 1 and word[0] == word[-1] and word[0] in "\"'":
        return word[1:-1].replace('\\"', '"')
    return word


def _stem(token: str) -> str:
    name = re.split(r"[\\/]", token.strip("\"'"))[-1].lower()
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _strip_prefixes(words: list[str]) -> list[str]:
    """Drop what may stand in front of the program in a command."""
    while words:
        head = _unquote(words[0]).lstrip("@({")
        name = _stem(head)
        if not head or _ASSIGNMENT.match(head) or name in ("call", "exec", "&"):
            words = words[1:]
        elif name == "env":
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[2 if words[0] == "-u" else 1:]
        elif name == "start":
            words = words[1:]
            # cmd's switches and its quoted window title, in either order.
            titled = False
            while len(words) > 1:
                if re.fullmatch(r"/[A-Za-z]+", words[0]):
                    words = words[1:]
                elif words[0].startswith('"') and not titled:
                    words, titled = words[1:], True
                else:
                    break
        else:
            break
    return words


def _command_programs(words: list[str]) -> list[str]:
    """The program ``words`` starts and, for a shell, what its command starts."""
    words = _strip_prefixes(words)
    if not words:
        return []
    program = _unquote(words[0]).lstrip("@({")
    name, rest = _stem(program), words[1:]
    command = None
    if name == "cmd":
        for index, word in enumerate(rest):
            # /c and /k, also joined to the command or to earlier switches.
            flag = re.match(r"(?:/[A-Za-z](?=/))*/[ckCK](.*)", word, re.DOTALL)
            if flag:
                command = " ".join([flag.group(1), *rest[index + 1:]])
                break
    elif name in _POSIX_SHELLS:
        index, has_command = 0, False
        while index < len(rest):
            word = _unquote(rest[index])
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", word):
                has_command = True
            elif re.fullmatch(r"[-+][A-Za-z]*[oO]", word):
                index += 1  # the option's value
            elif not word.startswith(("-", "+")):
                command = word if has_command else None
                break
            index += 1
    elif name in _POWERSHELLS:
        index = 0
        while index < len(rest):
            flag = _unquote(rest[index]).lower()
            if len(flag) < 2 or flag[0] not in "-/":
                # Windows PowerShell runs a bare argument and the rest as a
                # command; to pwsh it names a script file.
                if name == "powershell":
                    command = " ".join(rest[index:])
                break
            parameter = flag[1:]
            if "command".startswith(parameter):
                command = " ".join(rest[index + 1:])
                break
            if "file".startswith(parameter):
                break
            if parameter in _POWERSHELL_VALUED_ALIASES or any(
                    p.startswith(parameter) for p in _POWERSHELL_VALUED):
                index += 1
            index += 1
    return [program] + (_shell_programs(command) if command else [])


def _shell_programs(command: str) -> list[str]:
    """Every program a shell command line starts."""
    command = command.strip()
    if len(command) > 1 and command[0] == command[-1] and command[0] in "\"'":
        command = command[1:-1].replace('\\"', '"')
    segments: list[list[str]] = [[]]
    for token in _SHELL_TOKEN.finditer(command):
        if token.group("separator"):
            segments.append([])
        else:
            segments[-1].append(token.group("word"))
    return [program for words in segments for program in _command_programs(words)]


def _programs(executable: Any, args: Any) -> list[str]:
    """Every program a ``subprocess.Popen`` audit event would start."""
    # Windows reports the joined command line, POSIX the argument list.
    if isinstance(args, (str, bytes)):
        argv = _ARGUMENT.findall(os.fsdecode(args))
    else:
        argv = [os.fsdecode(a) for a in args]
    found = [os.fsdecode(executable)] if executable else []
    return found + _command_programs(argv)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _real_cli_beside(program: str, cwd: Any) -> str | None:
    """A real vendor executable in ``program``'s own directory (Windows).

    Windows looks there first when the program starts another by bare name.
    A session's stand-in directory does not count.
    """
    if os.name != "nt":
        return None
    program = program.strip("\"'")
    if not os.path.splitext(program)[1]:
        program += ".exe"
    if os.path.dirname(program):
        # CreateProcess resolves a relative path against this process's cwd,
        # a shell against the child's.
        paths = [program, os.path.join(os.fsdecode(cwd or os.curdir), program)]
    else:
        paths = [shutil.which(program) or ""]
    for path in paths:
        if not os.path.isfile(path):
            continue
        folder = os.path.dirname(os.path.abspath(path))
        if os.path.isfile(os.path.join(folder, os.pardir, MARKER)):
            continue
        for name in sorted(VENDOR_CLIS):
            for suffix in _NATIVE:
                beside = os.path.join(folder, name + suffix)
                if os.path.isfile(beside):
                    return beside
    return None


def record(message: str) -> None:
    """Note an attempt, here and in the session's log."""
    _attempts.append(message)
    target = _log or os.environ.get(LOG_ENV)
    try:
        if not target:
            raise OSError(f"{LOG_ENV} is not set")
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\t{message}\n")
    except OSError as exc:
        sys.stderr.write(f"vendor guard: {message} (not logged: {exc})\n")


def _block(what: str, cwd: Any) -> None:
    message = (
        f"refused to start {what} (cwd={cwd!r}) under "
        f"{ENABLE_ENV}=1; give the test a fake, or mark it live_daemon"
    )
    record(message)
    raise VendorCLIBlocked(message)


def _hook(event: str, event_args: tuple) -> None:
    if _suspended or event not in ("subprocess.Popen", "os.system"):
        return
    cwd = None
    if event == "os.system":
        programs = _shell_programs(os.fsdecode(event_args[0]))
    else:
        executable, args, cwd, _env = event_args
        programs = _programs(executable, args)
    for program in programs:
        if _stem(program) in VENDOR_CLIS:
            _block(f"vendor CLI {program!r}", cwd)
    for program in programs:
        beside = _real_cli_beside(program, cwd)
        if beside:
            _block(f"{program!r}, which sits beside the real {beside!r}", cwd)


def install() -> None:
    """Arm the guard if the test variable is set. Idempotent."""
    global _installed
    if _installed or os.environ.get(ENABLE_ENV) != "1":
        return
    sys.addaudithook(_hook)
    _installed = True


def set_session_log(path: Path) -> None:
    """Watch ``path`` for children's attempts and hand it to them."""
    global _log, _log_seen
    path.parent.mkdir(parents=True, exist_ok=True)
    os.environ[LOG_ENV] = str(path)
    _log, _log_seen = path, len(_read(path))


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
    global _log_seen
    found = list(_attempts)
    _attempts.clear()
    if _log is None:
        return found
    text = _read(_log)
    seen, _log_seen = _log_seen, len(text)
    for line in text[seen:].splitlines():
        pid, _, message = line.partition("\t")
        if message and pid != str(os.getpid()):
            found.append(f"[child process {pid}] {message}")
    return found

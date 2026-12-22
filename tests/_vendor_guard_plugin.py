"""Fail any test that tried to start a real vendor CLI (Hydra#246).

Also writes this session's refusing stand-ins and puts them first on ``PATH``.

``tests/conftest.py`` imports these hooks; ``test_vendor_cli_guard.py`` loads
the module into nested pytest runs with ``-p``. See
``hydra_core/vendor_guard.py`` for what is blocked.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Iterable
from pathlib import Path

import pytest

from hydra_core import vendor_guard

_TESTS = Path(__file__).resolve().parent
_SITE = str(_TESTS / "_vendor_guard_site")
_ROOT = Path(os.environ.get("HYDRA_TEST_VENDOR_ROOT")
             or _TESTS.parent / ".tmp-pytest" / "vendor-cli")
# Programs the suite starts by name: a directory holding one stays on PATH.
_NEEDED = ("python", "python3", "py", "git", "node", "bash", "sh", "pwsh", "powershell")
_SUFFIXES = ("", ".exe", ".com", ".cmd", ".bat", ".ps1")
_NATIVE = (".exe", ".com")  # what CreateProcess and node start by bare name
_MARKER = "hydra-vendor-guard"  # marks a directory as ours, and dates it

# The stand-ins. @LOG@ is the session's log, quoted for each language, so that
# recording does not depend on the child's environment.
_MESSAGE = ("refused to start vendor CLI '@NAME@' through the PATH stand-in under the "
            "test suite; give the test a fake, or mark it live_daemon")
_SH = r"""#!/bin/sh
log='@LOG@'
msg="@MESSAGE@ (cwd='$PWD')"
printf 'stand-in\t%s\n' "$msg" >>"$log" || printf 'vendor guard: could not write the log\n' >&2
printf 'vendor guard: %s\n' "$msg" >&2
exit 97
"""
# cmd reads the lines after chcp as UTF-8; delayed expansion does not rescan.
_CMD = """@echo off
setlocal DisableDelayedExpansion
"%SystemRoot%\\System32\\chcp.com" 65001 >nul
set "log=@LOG@"
setlocal EnableDelayedExpansion
set "msg=@MESSAGE@ (cwd='!CD!')"
(>>"!log!" echo stand-in\t!msg!) || >&2 echo vendor guard: could not write the log
>&2 echo vendor guard: !msg!
exit /b 97
"""
_PY = r'''import os, sys

def main():
    message = "@MESSAGE@ (cwd=" + repr(os.getcwd()) + ")"
    try:
        with open(@LOG@, "a", encoding="utf-8") as fh:
            fh.write("stand-in\t" + message + "\n")
    except OSError as exc:
        sys.stderr.write("vendor guard: could not write the log: " + repr(exc) + "\n")
    sys.stderr.write("vendor guard: " + message + "\n")
    sys.exit(97)

main()
'''


def build_launchers(target: Path, script: str) -> None:
    """Write ``claude.exe``, ``codex.exe`` and ``agy.exe`` running ``script``.

    Uses the launcher that ships inside pip. ``@NAME@`` is the CLI's name.
    """
    from pip._vendor.distlib.scripts import ScriptMaker

    maker = ScriptMaker(None, str(target))
    maker.variants = {""}
    for name in sorted(vendor_guard.VENDOR_CLIS):
        maker.script_template = script.replace("@NAME@", name).replace("%", "%%")
        maker.make(f"{name} = {name}:main", options={"interpreter_args": ["-I", "-S"]})
        if not (target / f"{name}.exe").is_file():
            raise OSError(f"no {name}.exe was written")


def write_stand_ins(target: Path, log: Path, windows: bool = os.name == "nt") -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in sorted(vendor_guard.VENDOR_CLIS):
        message = _MESSAGE.replace("@NAME@", name)
        script = target / name
        script.write_text(
            _SH.replace("@MESSAGE@", message).replace("@LOG@", str(log).replace("'", "'\\''")),
            encoding="utf-8", newline="\n")
        script.chmod(0o755)
        if windows:
            (target / f"{name}.cmd").write_text(
                _CMD.replace("@MESSAGE@", message).replace("@LOG@", str(log).replace("%", "%%")),
                encoding="utf-8", newline="\r\n")
    if windows:
        try:
            build_launchers(target, _PY.replace("@MESSAGE@", _MESSAGE)
                            .replace("@LOG@", repr(str(log))))
        except Exception as exc:
            raise pytest.UsageError(
                f"vendor guard: could not build the .exe stand-ins: {exc!r}. If pip is "
                "missing from this interpreter, run `python -m ensurepip` (Hydra#246).") from exc


def _refuse_executables(folder: str) -> None:
    for name in sorted(vendor_guard.VENDOR_CLIS):
        for suffix in _NATIVE:
            file = os.path.join(folder, name + suffix)
            if os.path.isfile(file):
                raise pytest.UsageError(
                    f"vendor guard: a bare-name start can reach {file} before the "
                    "stand-ins. Move or uninstall it (Hydra#246).")


def searched_first(interpreters: Iterable[str], checkout: Path, windows_dir: str) -> list[str]:
    """Where Windows ``CreateProcess`` looks before ``PATH``."""
    return [*map(os.path.dirname, interpreters), str(checkout), str(checkout / "tests"),
            os.path.join(windows_dir, "System32"), windows_dir]


def suite_path(path: str, bin_dir: str, windows: bool = os.name == "nt",
               first: Iterable[str] = ()) -> str:
    """``path`` with the stand-ins first and, on Windows, the real CLIs gone.

    Windows looks up a bare name as ``.exe`` in the ``first`` folders and then
    along ``PATH``. POSIX looks directory by directory, so being first is enough.
    """
    if windows:
        for folder in first:
            _refuse_executables(folder)
    kept = [bin_dir]
    for entry in path.split(os.pathsep):
        if not entry or entry == bin_dir:
            continue
        if windows:
            folder = entry.strip('"')
            if any(os.path.isfile(os.path.join(folder, name + suffix))
                   for name in vendor_guard.VENDOR_CLIS for suffix in _SUFFIXES):
                if not any(os.path.isfile(os.path.join(folder, tool + ".exe"))
                           for tool in _NEEDED):
                    continue
                # Kept for its tools: scripts lose to the stand-ins, and an
                # executable is refused.
                _refuse_executables(folder)
        kept.append(entry)
    return os.pathsep.join(kept)


def _is_link(path: str) -> bool:
    """A symlink or, on Windows, any reparse point such as a junction."""
    info = os.lstat(path)
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def prune(root: Path, max_age: float = 24 * 3600) -> None:
    """Remove old session directories and logs of ours under ``root``."""
    cutoff = time.time() - max_age
    with contextlib.suppress(OSError):
        for entry in list(os.scandir(root)):
            with contextlib.suppress(OSError):
                if _is_link(entry.path):
                    continue
                if re.fullmatch(r"[0-9a-f]{12}", entry.name):
                    if os.lstat(os.path.join(entry.path, _MARKER)).st_mtime < cutoff:
                        shutil.rmtree(entry.path, ignore_errors=True)
                elif re.fullmatch(r"[0-9a-f]{32}\.log", entry.name):
                    if os.lstat(entry.path).st_mtime < cutoff:
                        os.remove(entry.path)


# This session's directory: stand-ins and log. It stays behind, so that a
# process outliving pytest is still refused; a later session prunes it.
prune(_ROOT)
_SESSION = _ROOT / uuid.uuid4().hex[:12]
_BIN = str(_SESSION / "bin")
_LOG = _SESSION / "attempts.log"

# The PATH as given, for live_daemon tests only.
_ORIGINAL_PATH = os.environ.get("PATH", "")
_suite_path = suite_path(_ORIGINAL_PATH, _BIN, first=searched_first(
    (sys.executable, getattr(sys, "_base_executable", sys.executable)),
    _TESTS.parent, os.environ.get("SystemRoot", r"C:\Windows")))
_SESSION.mkdir(parents=True)
(_SESSION / _MARKER).touch()
(_SESSION / "vendor-guard-log").write_text(str(_LOG), encoding="utf-8")
write_stand_ins(Path(_BIN), _LOG)
os.environ["PATH"] = _suite_path

# Children inherit both: the shim that arms the guard in them, and the directory
# where it finds this session's log if the variable naming it is gone.
os.environ["PYTHONPATH"] = os.pathsep.join(
    [_SITE, str(_SESSION)] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                              if p and p != _SITE])
vendor_guard.install()
vendor_guard.set_session_log(_LOG)


@pytest.fixture(autouse=True)
def _vendor_cli_guard(request, monkeypatch):
    if request.node.get_closest_marker("live_daemon") is not None:
        monkeypatch.delenv(vendor_guard.ENABLE_ENV, raising=False)
        monkeypatch.setenv("PATH", _ORIGINAL_PATH)
        with vendor_guard.suspended():
            yield
        return
    yield
    attempts = vendor_guard.drain()
    if attempts:
        pytest.fail("\n".join(attempts), pytrace=False)


def pytest_sessionfinish(session, exitstatus):
    """Catch attempts made after the last teardown."""
    attempts = vendor_guard.drain()
    if attempts:
        print("\n" + "\n".join(attempts))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED

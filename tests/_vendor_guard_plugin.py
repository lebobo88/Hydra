"""Fail any test that tried to start a real vendor CLI (Hydra#246).

Also puts the refusing stand-ins first on ``PATH``: the scripts in
``_vendor_guard_bin`` and, on Windows, ``.exe`` launchers built for this session.

``tests/conftest.py`` imports these hooks; ``test_vendor_cli_guard.py`` loads
the module into nested pytest runs with ``-p``. See
``hydra_core/vendor_guard.py`` for what is blocked.
"""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

import pytest

from hydra_core import vendor_guard

_TESTS = Path(__file__).resolve().parent
_SITE = str(_TESTS / "_vendor_guard_site")
_BIN = str(_TESTS / "_vendor_guard_bin")
# This session's own directory: the .exe stand-ins and the log of attempts.
_SESSION = Path(os.environ.get("HYDRA_TEST_VENDOR_ROOT")
                or _TESTS.parent / ".tmp-pytest" / "vendor-cli") / uuid.uuid4().hex[:12]
# Programs the suite starts by name: a directory holding one stays on PATH.
_NEEDED = ("python", "python3", "py", "git", "node", "bash", "sh", "pwsh", "powershell")
_SUFFIXES = ("", ".exe", ".com", ".cmd", ".bat", ".ps1")

# What a .exe stand-in runs, under -I -S. distlib fills in the name.
_STAND_IN = '''import os, sys

def main():
    message = ("refused to start vendor CLI '%(module)s' through the PATH stand-in "
               "(cwd=" + repr(os.getcwd()) + ") under the test suite; "
               "give the test a fake, or mark it live_daemon")
    log = os.environ.get("HYDRA_TEST_VENDOR_LOG")
    if log:
        try:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("stand-in\\t" + message + "\\n")
        except OSError:
            pass
    sys.stderr.write("vendor guard: " + message + "\\n")
    sys.exit(97)

main()
'''


def build_launchers(target: Path, script: str) -> str:
    """Write ``claude.exe``, ``codex.exe`` and ``agy.exe`` running ``script``.

    Uses the launcher that ships inside pip (Windows only).
    """
    from pip._vendor.distlib.scripts import ScriptMaker

    target.mkdir(parents=True, exist_ok=True)
    maker = ScriptMaker(None, str(target))
    maker.variants = {""}
    maker.script_template = script
    for name in sorted(vendor_guard.VENDOR_CLIS):
        maker.make(f"{name} = {name}:main", options={"interpreter_args": ["-I", "-S"]})
        if not (target / f"{name}.exe").is_file():
            raise OSError(f"no {name}.exe was written")
    return str(target)


def suite_path(path: str, windows: bool = os.name == "nt",
               exe_dir: str | None = None) -> str:
    """``path`` with the stand-ins first and, on Windows, the real CLIs gone.

    Windows ``CreateProcess`` looks up a bare name as ``.exe`` only, so it would
    pass over a ``.cmd`` stand-in and find a real ``.exe`` further along;
    ``exe_dir`` holds the ``.exe`` stand-ins that stop it. POSIX looks directory
    by directory, so the stand-ins being first is enough.
    """
    kept = [exe_dir, _BIN] if exe_dir else [_BIN]
    for entry in path.split(os.pathsep):
        if not entry or entry in kept:
            continue
        if windows:
            folder = entry.strip('"')
            found = [name + suffix
                     for name in sorted(vendor_guard.VENDOR_CLIS) for suffix in _SUFFIXES
                     if os.path.isfile(os.path.join(folder, name + suffix))]
            if found:
                if not any(os.path.isfile(os.path.join(folder, tool + ".exe"))
                           for tool in _NEEDED):
                    continue
                # Kept for its tools. The stand-ins come first in every lookup,
                # but without the .exe ones a bare name would reach an
                # executable here, so do not run at all.
                if not exe_dir and any(f.endswith((".exe", ".com")) for f in found):
                    raise pytest.UsageError(
                        f"vendor guard: {folder} holds {', '.join(found)} next to tools "
                        "the suite needs, so a bare-name start cannot be refused. "
                        "Move the CLI or take that directory off PATH (Hydra#246).")
        kept.append(entry)
    return os.pathsep.join(kept)


_EXE_BIN: str | None = None
_EXE_ERROR: str | None = None
if os.name == "nt":
    try:
        _EXE_BIN = build_launchers(_SESSION / "bin", _STAND_IN)
    except Exception as exc:  # fall back to removing the real ones
        _EXE_ERROR = repr(exc)

# The PATH as given, for live_daemon tests only.
_ORIGINAL_PATH = os.environ.get("PATH", "")
os.environ["PATH"] = suite_path(_ORIGINAL_PATH, exe_dir=_EXE_BIN)

# Children inherit both: the shim that arms the guard in them, and a log that
# belongs to this session alone.
os.environ["PYTHONPATH"] = os.pathsep.join(
    [_SITE] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
               if p and p != _SITE])
vendor_guard.install()
vendor_guard.set_session_log(_SESSION / "attempts.log")

# Set once an attempt has failed something; the session directory then stays.
_reported = False


@pytest.fixture(autouse=True)
def _vendor_cli_guard(request, monkeypatch):
    global _reported
    if request.node.get_closest_marker("live_daemon") is not None:
        monkeypatch.delenv(vendor_guard.ENABLE_ENV, raising=False)
        monkeypatch.setenv("PATH", _ORIGINAL_PATH)
        with vendor_guard.suspended():
            yield
        return
    yield
    attempts = vendor_guard.drain()
    if attempts:
        _reported = True
        pytest.fail("\n".join(attempts), pytrace=False)


def pytest_sessionstart(session):
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if _EXE_ERROR and reporter:
        reporter.write_line(
            f"WARNING vendor guard: no .exe stand-ins ({_EXE_ERROR}). A bare-name start "
            "from an unguarded process is still refused but not recorded (Hydra#246).",
            yellow=True)


def pytest_sessionfinish(session, exitstatus):
    """Catch attempts made after the last teardown."""
    global _reported
    attempts = vendor_guard.drain()
    if attempts:
        _reported = True
        print("\n" + "\n".join(attempts))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_unconfigure(config):
    """Remove this session's directory, unless it has something to show."""
    if not (_reported or vendor_guard.drain()):
        shutil.rmtree(_SESSION, ignore_errors=True)

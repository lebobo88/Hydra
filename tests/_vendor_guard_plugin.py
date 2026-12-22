"""Fail any test that tried to start a real vendor CLI (Hydra#246).

Also puts the refusing stand-ins of ``_vendor_guard_bin`` first on ``PATH``.

``tests/conftest.py`` imports these hooks; ``test_vendor_cli_guard.py`` loads
the module into nested pytest runs with ``-p``. See
``hydra_core/vendor_guard.py`` for what is blocked.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from hydra_core import vendor_guard

_TESTS = Path(__file__).resolve().parent
_SITE = str(_TESTS / "_vendor_guard_site")
_BIN = str(_TESTS / "_vendor_guard_bin")
# Programs the suite starts by name: a directory holding one stays on PATH.
_NEEDED = ("python", "python3", "py", "git", "node", "bash", "sh", "pwsh", "powershell")
_SUFFIXES = ("", ".exe", ".com", ".cmd", ".bat", ".ps1")


def suite_path(path: str, windows: bool = os.name == "nt") -> str:
    """``path`` with the stand-ins first and, on Windows, the real CLIs gone.

    Windows ``CreateProcess`` looks up a bare name as ``.exe`` only, so it would
    pass over a ``.cmd`` stand-in and find a real ``.exe`` further along. POSIX
    looks directory by directory, so the stand-ins being first is enough.
    """
    kept = [_BIN]
    for entry in path.split(os.pathsep):
        if not entry or entry == _BIN:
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
                # Kept for its tools. A script in it loses to the stand-ins in
                # every lookup; an executable would not, so do not run at all.
                if any(f.endswith((".exe", ".com")) for f in found):
                    raise pytest.UsageError(
                        f"vendor guard: {folder} holds {', '.join(found)} next to tools "
                        "the suite needs, so a bare-name start cannot be refused. "
                        "Move the CLI or take that directory off PATH (Hydra#246).")
        kept.append(entry)
    return os.pathsep.join(kept)


# The PATH as given, for live_daemon tests only.
_ORIGINAL_PATH = os.environ.get("PATH", "")
os.environ["PATH"] = suite_path(_ORIGINAL_PATH)

# Children inherit both: the shim that arms the guard in them, and a log that
# belongs to this session alone.
os.environ["PYTHONPATH"] = os.pathsep.join(
    [_SITE] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
               if p and p != _SITE])
vendor_guard.install()
vendor_guard.set_session_log(
    _TESTS.parent / ".tmp-pytest" / "vendor-cli" / f"{uuid.uuid4().hex}.log")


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

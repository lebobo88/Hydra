"""Fail any test that tried to start a real vendor CLI (Hydra#246).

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

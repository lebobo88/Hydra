"""Fail any test that tried to start a real vendor CLI (Hydra#246).

``tests/conftest.py`` imports these hooks; ``test_vendor_cli_guard.py`` loads
the module into a nested pytest run with ``-p``. See
``hydra_core/vendor_guard.py`` for what is blocked.
"""
from __future__ import annotations

import pytest

from hydra_core import vendor_guard

vendor_guard.install()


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
    """Catch attempts made after the last teardown (late child processes)."""
    attempts = vendor_guard.drain()
    if attempts:
        print("\n" + "\n".join(attempts))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED

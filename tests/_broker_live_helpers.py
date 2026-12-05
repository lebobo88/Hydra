"""Importable (non-live) helpers for the W3.5 live broker test.

Kept out of the live-marked module so their contracts are exercised by the
hermetic suite (``tests/test_broker_live_helpers.py``).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Callable
from typing import Any

import pytest

_BAD_STATUSES = ("rejected", "failed")


def _assert_call_ok(resp: object) -> None:
    """Assert ``resp`` is a successful ``BrokerDispatcher.call_mcp`` result.

    Success is exactly one of two shapes: a non-empty dict with none of
    isError-truthy / ok False / an 'error' key / status in {rejected, failed},
    or a non-empty str. Anything else (None, {}, '', int, list, ...) fails.
    """
    if isinstance(resp, str):
        assert resp, "empty string response"
        return
    assert isinstance(resp, dict), f"unexpected response type {type(resp).__name__}"
    assert resp, "empty dict response"
    assert not resp.get("isError"), f"isError response: {resp!r:.200}"
    assert resp.get("ok") is not False, f"refused: {resp!r:.200}"
    assert "error" not in resp, f"error response: {resp!r:.200}"
    assert resp.get("status") not in _BAD_STATUSES, (
        f"status {resp.get('status')!r}")


class _BrokerThread:
    """Runs the gateway core + broker on a dedicated event loop thread."""

    def __init__(self, drain_timeout: float = 30.0) -> None:
        self.drain_timeout = drain_timeout
        self.drain_future: concurrent.futures.Future[Any] | None = None
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever,
                                       name="live-broker-loop", daemon=True)
        self.thread.start()

    def run(self, coro, timeout: float = 120.0):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except BaseException:
            fut.cancel()  # a timed-out / failed call must not linger
            raise

    async def _drain(self) -> None:
        current = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not current]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _shutdown(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=10)
        stopped = not self.thread.is_alive()
        if stopped:
            self.loop.close()
        assert stopped, "broker loop thread did not stop"

    def stop(self, drain_timeout: float | None = None) -> None:
        timeout = self.drain_timeout if drain_timeout is None else drain_timeout
        if not self.thread.is_alive():
            self._shutdown()
            return
        self.drain_future = asyncio.run_coroutine_threadsafe(
            self._drain(), self.loop)
        try:
            self.drain_future.result(timeout)
        except concurrent.futures.TimeoutError:
            self.drain_future.cancel()
            self._shutdown()
            raise AssertionError(
                f"broker loop drain did not finish within {timeout}s") from None
        except BaseException:
            self._shutdown()
            raise
        else:
            self._shutdown()


def start_live_broker(build_core: Callable[[], Any],
                      write_endpoint: Callable[[Any], Any],
                      serve: Callable[[Any], Any],
                      close_listener: Callable[[Any], None] | None = None,
                      ) -> tuple[Any, Any, Any]:
    """Build core, bind the broker, publish the endpoint; return all three.

    Only the loopback bind (``serve``) may turn an OSError into a skip;
    failures building the core or writing the endpoint are real errors.
    """
    core = build_core()
    try:
        listener = serve(core)
    except OSError as exc:
        pytest.skip("broker start failed: cannot bind loopback listener "
                    f"({type(exc).__name__})")
    try:
        endpoint = write_endpoint(listener)
    except BaseException:
        if close_listener is not None:
            close_listener(listener)
        raise
    return core, listener, endpoint

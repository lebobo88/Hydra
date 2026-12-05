"""Hermetic contract tests for tests/_broker_live_helpers.py (no sockets/daemons)."""
from __future__ import annotations

import asyncio

import pytest

from tests._broker_live_helpers import (
    _assert_call_ok, _BrokerThread, start_live_broker)


def test_accepts_non_empty_str() -> None:
    _assert_call_ok("ok")


def test_accepts_start_stage_shaped_dict() -> None:
    _assert_call_ok({"status": "started", "stage_id": "s1", "run_id": "r1"})


@pytest.mark.parametrize("bad", [
    "", 1, [], {}, None, {"isError": True}, {"ok": False},
    {"error": "x"}, {"status": "rejected"}, {"status": "failed"},
], ids=["empty-str", "int", "list", "empty-dict", "none", "isError", "ok-false",
        "error-key", "rejected", "failed"])
def test_rejects_bad_response(bad: object) -> None:
    with pytest.raises(AssertionError):
        _assert_call_ok(bad)


def test_drain_timeout_cancels_and_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(self) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(_BrokerThread, "_drain", _never)
    bt = _BrokerThread()
    with pytest.raises(AssertionError, match="drain"):
        bt.stop(0.3)
    assert bt.drain_future is not None and bt.drain_future.cancelled()
    assert not bt.loop.is_running()
    assert not bt.thread.is_alive()


def test_drain_exception_propagates_after_shutdown(
        monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(self) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(_BrokerThread, "_drain", _boom)
    bt = _BrokerThread()
    with pytest.raises(RuntimeError, match="boom"):
        bt.stop(5.0)
    assert not bt.loop.is_running()
    assert not bt.thread.is_alive()


def test_clean_stop() -> None:
    bt = _BrokerThread()
    bt.stop(5.0)
    assert not bt.thread.is_alive()


def _ok(*_a: object) -> object:
    return object()


def _oserror(*_a: object) -> object:
    raise OSError("boom")


def test_build_core_oserror_propagates() -> None:
    with pytest.raises(OSError) as ei:
        start_live_broker(_oserror, _ok, _ok)
    assert not isinstance(ei.value, pytest.skip.Exception)


def test_write_endpoint_oserror_propagates_and_closes() -> None:
    closed: list[object] = []
    with pytest.raises(OSError):
        start_live_broker(_ok, _oserror, _ok, close_listener=closed.append)
    assert len(closed) == 1


def test_serve_oserror_skips() -> None:
    with pytest.raises(pytest.skip.Exception):
        start_live_broker(_ok, _ok, _oserror)


def test_success_returns_triple() -> None:
    core, listener, endpoint = start_live_broker(
        lambda: "c", lambda lst: "e:" + lst, lambda c: "l:" + c)
    assert (core, listener, endpoint) == ("c", "l:c", "e:l:c")

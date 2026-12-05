"""Hermetic contract tests for tests/_broker_live_helpers.py (no sockets/daemons)."""
from __future__ import annotations

import asyncio

import pytest

from tests._broker_live_helpers import (
    _assert_call_ok, _BrokerThread, start_live_broker)


_ROW = {"scope": "run:r1", "tokens_in": 1, "tokens_out": 2, "cost_usd": 0.5,
        "updated_at": "2026-01-01T00:00:00Z"}
_JUDGE = {"agent": "judge-cross-vendor", "tier": "cross_vendor",
          "preferred_producers": ["codex"], "preferred_models": ["m"],
          "closing": True}

GOOD = {
    "doctor": {"cli_versions": {"claude": "1"}, "db_reachable": True,
               "vendors_configured": {"openai": True}, "judge_capabilities": {},
               "cross_vendor_ready": True, "notes": [], "duration_ms": 12},
    "budget_status": [_ROW],
    "gate_eligible_judges": {
        "required_cross_vendor": True, "base_tier": "cross_vendor",
        "upgraded": False, "reason": "JUDGE-1", "rubric_id": None,
        "allowed_judges": [_JUDGE], "judge_capabilities": {}},
}
TOOLS = sorted(GOOD)
REQUIRED = {
    "doctor": ["cli_versions", "db_reachable", "vendors_configured",
               "judge_capabilities", "cross_vendor_ready", "notes", "duration_ms"],
    "gate_eligible_judges": ["required_cross_vendor", "base_tier", "upgraded",
                             "reason", "allowed_judges", "judge_capabilities"],
}
WRONG_TYPE = {
    "doctor": [("db_reachable", "yes"), ("cli_versions", []), ("notes", "n"),
               ("duration_ms", True), ("cross_vendor_ready", 1)],
    "gate_eligible_judges": [("required_cross_vendor", "yes"),
                             ("required_cross_vendor", False),
                             ("upgraded", "no"), ("allowed_judges", {}),
                             ("allowed_judges", []), ("base_tier", "weird"),
                             ("reason", 5), ("judge_capabilities", [])],
}


@pytest.mark.parametrize("tool", TOOLS)
def test_accepts_realistic_success(tool: str) -> None:
    _assert_call_ok(tool, GOOD[tool])


def test_budget_status_accepts_empty_row_list() -> None:
    _assert_call_ok("budget_status", [])


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("bad", [
    "", "ok", "tool execution failed", 1, [{}], None, {}, {"isError": True},
    {"ok": False}, {"error": "x"}, {"status": "rejected"}, {"status": "failed"},
    {"status": "error"}, {"unrelated": True}, {"x": 1, "y": 2},
], ids=["empty-str", "str", "failure-str", "int", "list-empty-row", "none",
        "empty-dict", "isError", "ok-false", "error-key", "rejected", "failed",
        "status-error", "unrelated", "nonempty-unrelated"])
def test_rejects_bad_response(tool: str, bad: object) -> None:
    with pytest.raises(AssertionError):
        _assert_call_ok(tool, bad)


@pytest.mark.parametrize("tool", sorted(REQUIRED))
def test_rejects_each_missing_required_field(tool: str) -> None:
    for field in REQUIRED[tool]:
        payload = {k: v for k, v in GOOD[tool].items() if k != field}
        with pytest.raises(AssertionError):
            _assert_call_ok(tool, payload)


@pytest.mark.parametrize("tool", sorted(WRONG_TYPE))
def test_rejects_wrong_field_type(tool: str) -> None:
    for field, value in WRONG_TYPE[tool]:
        payload = {**GOOD[tool], field: value}
        with pytest.raises(AssertionError):
            _assert_call_ok(tool, payload)


@pytest.mark.parametrize("tool", sorted(REQUIRED))
def test_marker_keys_rejected_even_with_valid_payload(tool: str) -> None:
    for marker in ({"error": "x"}, {"isError": True}, {"ok": False},
                   {"status": "error"}):
        with pytest.raises(AssertionError):
            _assert_call_ok(tool, {**GOOD[tool], **marker})


def test_budget_status_rejects_bad_rows() -> None:
    for bad in ([_ROW, "x"], [{**_ROW, "scope": 3}], [{"scope": "run:r1"}],
                [{**_ROW, "cost_usd": "1"}], {"rows": [_ROW]}):
        with pytest.raises(AssertionError):
            _assert_call_ok("budget_status", bad)


def test_gate_rejects_judges_without_closing_lane() -> None:
    bad = {**GOOD["gate_eligible_judges"],
           "allowed_judges": [{**_JUDGE, "closing": False}]}
    with pytest.raises(AssertionError):
        _assert_call_ok("gate_eligible_judges", bad)


@pytest.mark.parametrize("tool", ["nope", "", "start_stage"])
def test_rejects_unknown_tool(tool: str) -> None:
    with pytest.raises(AssertionError):
        _assert_call_ok(tool, GOOD["doctor"])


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

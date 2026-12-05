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

_BAD_STATUSES = ("rejected", "failed", "error")


def _is_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _require(resp: dict, field: str, kind: str) -> None:
    assert field in resp, f"missing required field {field!r}: {resp!r:.200}"
    v = resp[field]
    ok = {
        "bool": isinstance(v, bool),
        "str": isinstance(v, str),
        "num": _is_num(v),
        "dict": isinstance(v, dict),
        "list": isinstance(v, list),
    }[kind]
    assert ok, f"field {field!r} must be {kind}, got {type(v).__name__}"


def _check_doctor(resp: object) -> None:
    # doctor() returns this object: pair-programmer
    # daemon/src/orchestrator/runs.ts:4312-4337 (served as JSON via
    # daemon/src/mcp/harness-server.ts:1007-1011, 1577).
    assert isinstance(resp, dict), f"doctor must be a dict, got {type(resp).__name__}"
    for field, kind in (("cli_versions", "dict"), ("db_reachable", "bool"),
                        ("vendors_configured", "dict"),
                        ("judge_capabilities", "dict"),
                        ("cross_vendor_ready", "bool"), ("notes", "list"),
                        ("duration_ms", "num")):
        _require(resp, field, kind)


def _check_budget_status(resp: object) -> None:
    # With no scope, budgetStatus() returns `SELECT * FROM budgets ... .all()`,
    # a JSON LIST of row objects (runs.ts:3945-3950; harness-server.ts:999-1005).
    # An empty list is a legitimate fresh-DB success. Row columns: schema.ts:203-209.
    assert isinstance(resp, list), (
        f"budget_status must be a list of rows, got {type(resp).__name__}")
    for row in resp:
        assert isinstance(row, dict), f"budget row must be a dict: {row!r:.200}"
        for field, kind in (("scope", "str"), ("tokens_in", "num"),
                            ("tokens_out", "num"), ("cost_usd", "num"),
                            ("updated_at", "str")):
            _require(row, field, kind)


def _check_gate_eligible_judges(resp: object) -> None:
    # Returns {...GateDecision, allowed_judges, judge_capabilities}:
    # harness-server.ts:1407-1445. GateDecision fields: gates.ts:92-98
    # (required_cross_vendor is unconditionally true, gates.ts:366-372);
    # allowed_judges entries carry `agent` and `closing`: gates.ts:525-531.
    assert isinstance(resp, dict), (
        f"gate_eligible_judges must be a dict, got {type(resp).__name__}")
    for field, kind in (("required_cross_vendor", "bool"), ("base_tier", "str"),
                        ("upgraded", "bool"), ("reason", "str"),
                        ("allowed_judges", "list"), ("judge_capabilities", "dict")):
        _require(resp, field, kind)
    assert resp["required_cross_vendor"] is True, "JUDGE-1: cross-vendor must be required"
    assert resp["base_tier"] in ("cross_vendor", "same_vendor"), resp["base_tier"]
    assert resp["allowed_judges"], "no allowed judges"
    for judge in resp["allowed_judges"]:
        assert isinstance(judge, dict), f"judge entry must be a dict: {judge!r:.200}"
        _require(judge, "agent", "str")
        _require(judge, "closing", "bool")
    assert any(j["closing"] for j in resp["allowed_judges"]), "no closing judge lane"


_TOOL_CONTRACTS = {
    "doctor": _check_doctor,
    "budget_status": _check_budget_status,
    "gate_eligible_judges": _check_gate_eligible_judges,
}


def _assert_call_ok(tool: str, resp: object) -> None:
    """Assert ``resp`` is a successful ``BrokerDispatcher.call_mcp`` result of ``tool``.

    Generic failure markers are rejected first, then the per-tool success
    contract (``_TOOL_CONTRACTS``) must hold. Strings are never accepted: all
    three tools return JSON that BrokerDispatcher decodes. Unknown tools fail.
    """
    assert tool in _TOOL_CONTRACTS, f"no success contract for tool {tool!r}"
    assert resp is not None, "None response"
    assert not isinstance(resp, str), f"undecoded string response: {resp!r:.200}"
    if isinstance(resp, dict):
        assert not resp.get("isError"), f"isError response: {resp!r:.200}"
        assert resp.get("ok") is not False, f"refused: {resp!r:.200}"
        assert "error" not in resp, f"error response: {resp!r:.200}"
        assert resp.get("status") not in _BAD_STATUSES, (
            f"status {resp.get('status')!r}")
    _TOOL_CONTRACTS[tool](resp)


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

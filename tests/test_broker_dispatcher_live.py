"""Live W3.5 check: attended verbs share ONE pp_harness session via the broker.

Starts a gateway broker in-process (on a background event loop) from the public
pieces, builds the dispatcher through ``cli._attended_live_dispatcher`` and
makes three read-only pp_harness calls standing in for step / submit /
finalize. The gateway pool must hold exactly one pp_harness session across all
three. Everything stays inside the conftest-redirected HYDRA_HOME; the broker
token is never printed. Skips (never fails) when a prerequisite is missing.

Run with ``pytest -m live_daemon tests/test_broker_dispatcher_live.py``.
"""
from __future__ import annotations

import asyncio
import os
import secrets
import threading
from pathlib import Path

import pytest

from hydra_core import cli, gateway_broker
from hydra_core.broker_dispatcher import BrokerDispatcher
from hydra_core.dispatcher import _load_mcp_config
from hydra_core.host_bridge import _pp_gate_type

HYDRA_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.live_daemon


class _BrokerThread:
    """Runs the gateway core + broker on a dedicated event loop thread."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever,
                                       name="live-broker-loop", daemon=True)
        self.thread.start()

    def run(self, coro, timeout: float = 120.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=10)
        self.loop.close()


def test_three_attended_calls_share_one_pp_harness_session() -> None:
    try:
        from mcp_servers.hydra_gateway.server import (
            AsyncBackendPool, _broker_handler, build_gateway_core)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"gateway server module unavailable: {type(exc).__name__}")

    specs = _load_mcp_config(HYDRA_ROOT)
    if "pp_harness" not in specs:
        pytest.skip("pp_harness backend unavailable: no spec resolvable")

    bt = _BrokerThread()
    pool = AsyncBackendPool(specs)
    core = None
    listener = None
    endpoint: Path | None = None
    try:
        core = build_gateway_core(specs, HYDRA_ROOT, pool=pool)
        token = secrets.token_bytes(gateway_broker.TOKEN_BYTES).hex()
        try:
            listener = bt.run(gateway_broker.serve(_broker_handler(core), token))
            endpoint = gateway_broker.write_endpoint(
                os.environ, token, listener.port, secrets.token_hex(8))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"broker start failed: {type(exc).__name__}")

        dispatcher = cli._attended_live_dispatcher(HYDRA_ROOT)
        assert isinstance(dispatcher, BrokerDispatcher)

        gate = _pp_gate_type("code", "code_style")
        calls = [
            ("doctor", {}),
            ("budget_status", {}),
            ("gate_eligible_judges", {
                "gate_type": gate, "generator_producer": "claude",
                "prompt_keywords": "w3.5 live broker check"}),
        ]
        seen_sessions: list[object] = []
        for tool, args in calls:
            dispatcher.call_mcp("pp_harness", tool, args,
                                squad_id="engineering")
            sessions = dict(pool._sessions)
            if "pp_harness" not in sessions:
                pytest.skip("pp_harness backend unavailable: "
                            f"no session after {tool}")
            seen_sessions.append(sessions["pp_harness"])

        assert sorted(pool._sessions) == ["pp_harness"]
        assert len({id(s) for s in seen_sessions}) == 1
    finally:
        if endpoint is not None:
            gateway_broker.remove_endpoint(endpoint)
        try:
            if listener is not None:
                bt.run(listener.close(), 30)
            bt.run(pool.close(), 60)
        finally:
            bt.stop()

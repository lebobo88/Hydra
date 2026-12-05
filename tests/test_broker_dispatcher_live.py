"""Live W3.5 check: attended verbs share ONE pp_harness session via the broker.

Starts a gateway broker in-process (on a background event loop) from the public
pieces, builds the dispatcher through ``cli._attended_live_dispatcher`` and
makes three read-only pp_harness calls standing in for step / submit /
finalize. The gateway pool must hold exactly one pp_harness session across all
three. Everything stays inside the conftest-redirected HYDRA_HOME; the broker
token is never printed. Skips only on named prerequisites (gateway module import, pp_harness spec/
launcher, loopback bind); once connected, any lost session or failed call fails.

Run with ``pytest -m live_daemon tests/test_broker_dispatcher_live.py``.
"""
from __future__ import annotations

import asyncio
import os
import secrets
import shutil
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

    def stop(self) -> None:
        try:
            if self.thread.is_alive():
                try:
                    asyncio.run_coroutine_threadsafe(
                        self._drain(), self.loop).result(30)
                except Exception:  # noqa: BLE001 - still stop the loop below
                    pass
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=10)
            stopped = not self.thread.is_alive()
            if stopped:
                self.loop.close()
            assert stopped, "broker loop thread did not stop"


def _assert_call_ok(tool: str, result: object) -> None:
    """A successful gateway response: no refusal/error envelope, not rejected."""
    assert result is not None, f"{tool}: empty response"
    if isinstance(result, dict):
        assert result.get("ok") is not False, f"{tool}: refused: {result!r:.200}"
        assert "error" not in result, f"{tool}: error response: {result!r:.200}"
        assert result.get("status") not in ("rejected", "failed"), (
            f"{tool}: status {result.get('status')!r}")


def test_three_attended_calls_share_one_pp_harness_session() -> None:
    try:
        from mcp_servers.hydra_gateway.server import (
            AsyncBackendPool, _broker_handler, build_gateway_core)
    except ImportError as exc:
        pytest.skip(f"gateway server module unavailable: {exc.name}")

    specs = _load_mcp_config(HYDRA_ROOT)
    if "pp_harness" not in specs:
        pytest.skip("pp_harness backend unavailable: no spec resolvable")
    command = str(specs["pp_harness"].get("command") or "")
    if not command or shutil.which(command) is None:
        pytest.skip("pp_harness backend unavailable: launcher command "
                    "not found on PATH")

    bt = _BrokerThread()
    pool = AsyncBackendPool(specs)
    listener = None
    endpoint: Path | None = None
    try:
        try:
            core = build_gateway_core(specs, HYDRA_ROOT, pool=pool)
            token = secrets.token_bytes(gateway_broker.TOKEN_BYTES).hex()
            listener = bt.run(gateway_broker.serve(_broker_handler(core), token))
            endpoint = gateway_broker.write_endpoint(
                os.environ, token, listener.port, secrets.token_hex(8))
        except OSError as exc:
            pytest.skip("broker start failed: cannot bind loopback listener "
                        f"or write endpoint ({type(exc).__name__})")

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
        first_session: object | None = None
        for index, (tool, args) in enumerate(calls):
            result = dispatcher.call_mcp("pp_harness", tool, args,
                                         squad_id="engineering")
            sessions = dict(pool._sessions)
            assert "pp_harness" in sessions, f"session lost after {tool}"
            if first_session is None:
                first_session = sessions["pp_harness"]
            assert sessions["pp_harness"] is first_session, (
                f"pp_harness session changed after {tool}")
            _assert_call_ok(tool, result)

        assert sorted(pool._sessions) == ["pp_harness"]
    finally:
        try:
            if endpoint is not None:
                gateway_broker.remove_endpoint(endpoint)
        finally:
            try:
                if listener is not None:
                    bt.run(listener.close(), 30)
            finally:
                try:
                    bt.run(pool.close(), 60)
                finally:
                    bt.stop()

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

import os
import secrets
import shutil
from pathlib import Path

import pytest

from hydra_core import cli, gateway_broker
from hydra_core.broker_dispatcher import BrokerDispatcher
from hydra_core.dispatcher import _load_mcp_config
from hydra_core.host_bridge import _pp_gate_type
from tests._broker_live_helpers import (
    _assert_call_ok, _BrokerThread, start_live_broker)

HYDRA_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.live_daemon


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
        token = secrets.token_bytes(gateway_broker.TOKEN_BYTES).hex()
        _core, listener, endpoint = start_live_broker(
            lambda: build_gateway_core(specs, HYDRA_ROOT, pool=pool),
            lambda lst: gateway_broker.write_endpoint(
                os.environ, token, lst.port, secrets.token_hex(8)),
            lambda core: bt.run(
                gateway_broker.serve(_broker_handler(core), token)),
            close_listener=lambda lst: bt.run(lst.close(), 30))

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

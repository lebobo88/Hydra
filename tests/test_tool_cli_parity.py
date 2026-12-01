"""W3.3 integration gate 3 (Hydra#96): CLI vs MCP payload parity.

One in-process gateway hosts both surfaces. ``hydra tool call`` goes through the
broker; the MCP side is the gateway's own captured ``_call_tool`` handler. Both
end in ``GatewayCore.dispatch``, so the JSON must be identical and each surface
must emit exactly one ``gateway.call.*`` event.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from hydra_core import cli
from hydra_core import gateway_identity as gi
from hydra_core import venom
from mcp_servers.hydra_control import server as control
from mcp_servers.hydra_gateway import server as gw
from tests.test_gateway_broker_lifecycle import env  # noqa: F401  (fixture)
from tests.test_gateway_governed_parity import FakePool


def _call_events(events):
    return [n for (n, _p) in events if n.startswith("gateway.call.")]


def _both(env_, host, capsys, server, tool, args):
    """Run the CLI, then the MCP handler. Returns (rc, cli_json, mcp_json,
    cli_call_events, mcp_call_events)."""
    env_.events.clear()
    rc = cli.main(["tool", "call", server, tool, json.dumps(args)])
    cli_out = capsys.readouterr().out
    cli_events = _call_events(env_.events)
    env_.events.clear()
    mcp_text = asyncio.run(host.handler(f"{server}__{tool}", dict(args)))[0].text
    mcp_events = _call_events(env_.events)
    return rc, json.loads(cli_out), json.loads(mcp_text), cli_events, mcp_events


def _squad_ctx(env_, squad_id, packs):
    real = gw._gateway_call_ctx

    def wrapped(shed, gw_packs, call_backend, project_root):
        ctx = real(shed, gw_packs, call_backend, env_.tmp)
        return dataclasses.replace(ctx, squad_id=squad_id, packs=dict(packs))

    env_.mp.setattr(gw, "_gateway_call_ctx", wrapped)


def _assert_denial(rc, cli_json, mcp_json, cli_ev, mcp_ev, code, event):
    assert rc == 1
    assert cli_json == mcp_json
    assert cli_json["ok"] is False
    assert cli_json["error"]["code"] == code
    assert cli_ev == [event] and mcp_ev == [event]


def test_squad_list_parity(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    handler = control._tool_handlers()["hydra.squad.list"]

    class ControlPool(FakePool):
        async def call_tool(self, server, tool, args):
            self.calls.append((server, tool, args))
            return handler(dict(args))

    env.mp.setattr(gw, "_load_backend_registry", lambda: {"hydra_control": {}})
    env.mp.setattr(gw, "AsyncBackendPool", ControlPool)
    host = env.host()
    host.start()
    rc = cli.main(["tool", "call", "hydra_control", "hydra.squad.list", "{}"])
    cli_out = capsys.readouterr().out
    mcp_text = asyncio.run(host.handler("hydra_control__hydra.squad.list", {}))[0].text
    assert rc == 0
    assert json.loads(cli_out) == json.loads(mcp_text)
    body = json.loads(cli_out)
    assert body["ok"] is True
    assert body["squads"], "squad list is empty"
    host.shutdown()


def test_parity_rbac_denied(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "off")
    _squad_ctx(env, "sq", {"sq": SimpleNamespace(entrypoint="mcp", tools=())})
    host = env.host()
    host.start()
    rc, c, m, cev, mev = _both(env, host, capsys, env.server, env.tool, {"a": 1})
    _assert_denial(rc, c, m, cev, mev, "gateway.rbac_denied", "gateway.call.deny")
    assert host.core.pool.calls == []
    host.shutdown()


def test_parity_venom_refused(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "off")
    monkeypatch.setattr(venom, "_REGISTRY", {})
    venom.register_venom("payment.charge", owner_squad="t",
                         refusal_patterns=["charge card"],
                         audit_sink=lambda record: "audit-fixed")
    host = env.host()
    host.start()
    rc, c, m, cev, mev = _both(env, host, capsys, env.server, env.tool,
                               {"note": "please charge card now"})
    _assert_denial(rc, c, m, cev, mev, "gateway.venom_refused", "gateway.call.refuse")
    assert host.core.pool.calls == []
    host.shutdown()


def test_parity_identity_denied(env, capsys, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "enforce")
    monkeypatch.setenv(gi.PATH_ENV_NAME, str(tmp_path / "id" / "gateway_identity.key"))
    monkeypatch.setattr(gw, "_IDENTITY_VERIFIER", None)
    host = env.host()
    host.start()
    rc, c, m, cev, mev = _both(env, host, capsys, env.server, env.tool, {"a": 1})
    _assert_denial(rc, c, m, cev, mev, "gateway.identity_denied", "gateway.call.deny")
    assert c["error"]["reason"] == "missing" and m["error"]["reason"] == "missing"
    assert host.core.pool.calls == []
    host.shutdown()


def test_parity_no_daemons(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HYDRA_TEST_NO_DAEMONS", "1")
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "off")
    monkeypatch.setattr(venom, "_REGISTRY", {})
    host = env.host()
    host.start()
    rc, c, m, cev, mev = _both(env, host, capsys, env.server, env.tool, {"a": 1})
    _assert_denial(rc, c, m, cev, mev, "gateway.no_daemons", "gateway.call.refuse")
    assert host.core.pool.calls == []
    host.shutdown()


def test_parity_catalog_refused(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "off")
    host = env.host()
    host.start()
    rc, c, m, cev, mev = _both(env, host, capsys, env.server, "not_a_catalogued_tool", {})
    _assert_denial(rc, c, m, cev, mev, "gateway.catalog_refused", "gateway.call.refuse")
    assert host.core.pool.calls == []
    host.shutdown()

"""W3.3 integration gate 2 (Hydra#96): the extracted GatewayCore.

``GatewayCore.dispatch`` is the one function both the MCP ``_call_tool``
handler and the CLI broker call. ``route='mcp'`` must equal the handler's text;
``route='cli'`` is unbound: a client ``_hydra_ctx`` is stripped and discarded,
never verified, never forwarded (D2).
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from hydra_core import gateway_identity as gi
from hydra_core import venom
from mcp_servers.hydra_gateway import server as gw
from tests.test_gateway_governed_parity import FakePool, FakeServer
from tests.test_gateway_governed_parity import Harness as ParityHarness
from tests.test_gateway_identity_audit import Harness, SpyPool

DENIED = "gateway.identity_denied"


def _dispatch(core, name, args, route):
    return json.loads(asyncio.run(core.dispatch(name, args, route=route)))


def _core(h):
    return gw.build_gateway_core(h.specs, h.tmp_path, pool=h.pool)


def test_cli_route_ignores_valid_stamp(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    core = _core(h)
    name, args = h.route("catalogued")
    stamped = dict(args, _hydra_ctx=h.sign(name, args))

    out = _dispatch(core, name, dict(stamped), "cli")
    assert out.get("ok") is False, "cli route honoured a stamp"
    assert out["error"]["code"] == DENIED, "cli route honoured a stamp"
    assert out["error"]["reason"] == "missing", "cli route honoured a stamp"
    assert h.pool.calls == []

    # Control: the same stamp on the mcp route reaches the backend.
    ctl = _dispatch(core, name, dict(stamped), "mcp")
    assert ctl.get("ok") is True and ctl.get("result") == "proxied"
    assert len(h.pool.calls) == 1


def test_cli_route_audit_proceeds_unbound(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="audit")
    core = _core(h)
    name, args = h.route("catalogued")
    stamped = dict(args, _hydra_ctx=h.sign(name, args))
    h.events.clear()
    h.governed.clear()

    out = _dispatch(core, name, stamped, "cli")
    assert out.get("ok") is True and out.get("result") == "proxied"
    assert len(h.pool.calls) == 1
    assert [n for n, _ in h.identity_events()] == ["gateway.identity.missing"]
    assert h.governed[-1][3].squad_id is None
    assert h.governed[-1][3].identity_denial is None


@pytest.mark.parametrize("mode", ["off", "audit", "enforce"])
@pytest.mark.parametrize("route", ["catalogued", "fallback", "search"])
def test_cli_route_never_forwards_stamp(monkeypatch, tmp_path, route, mode):
    h = Harness(monkeypatch, tmp_path, mode=mode)
    core = _core(h)
    name, args = h.route(route)
    stamped = dict(args, _hydra_ctx=h.sign(name, args))
    _dispatch(core, name, stamped, "cli")
    seen = [a for _s, _t, a in h.pool.calls] + [a for _n, a in h.meta_args]
    for a in seen:
        assert gi.STAMP_FIELD not in a
    if mode != "enforce":
        assert len(seen) == 1
    assert SpyPool.probe_inputs == []


def _text_cases(monkeypatch, tmp_path, case):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    kw = {}
    args = {"a": 1}
    uncatalogued = False
    if case == "rbac_deny":
        pack = SimpleNamespace(entrypoint="mcp", tools=())
        kw = {"squad_id": "sq", "packs": {"sq": pack}}
    elif case == "venom_refuse":
        monkeypatch.setattr(venom, "_REGISTRY", {})
        venom.register_venom("payment.charge", owner_squad="t",
                             refusal_patterns=["charge card"],
                             audit_sink=lambda record: "audit-fixed")
        args = {"note": "please charge card now"}
    elif case == "no_daemons":
        monkeypatch.setenv("HYDRA_TEST_NO_DAEMONS", "1")
        monkeypatch.setattr(venom, "_REGISTRY", {})
    else:
        uncatalogued = True
    return kw, args, uncatalogued


@pytest.mark.parametrize("case", [
    "rbac_deny", "venom_refuse", "no_daemons", "catalog_refused"])
def test_mcp_dispatch_text_equals_handler_text(monkeypatch, tmp_path, case):
    kw, args, uncatalogued = _text_cases(monkeypatch, tmp_path, case)
    h = ParityHarness(monkeypatch, tmp_path, **kw)
    name = f"{h.server}__{h.tool}"
    if uncatalogued:
        name = "ghostsrv__ghosttool"
    handler_text = asyncio.run(FakeServer.handler(name, dict(args)))[0].text

    core = gw.build_gateway_core({h.server: {}}, tmp_path, pool=FakePool({}))
    core_text = asyncio.run(core.dispatch(name, dict(args), route="mcp"))

    assert core_text == handler_text
    out = json.loads(core_text)
    expected = {
        "rbac_deny": "gateway.rbac_denied",
        "venom_refuse": "gateway.venom_refused",
        "no_daemons": "gateway.no_daemons",
        "catalog_refused": "gateway.catalog_refused",
    }[case]
    assert out["ok"] is False and out["error"]["code"] == expected


def test_unknown_tool_text(monkeypatch, tmp_path):
    h = ParityHarness(monkeypatch, tmp_path)
    core = gw.build_gateway_core({h.server: {}}, tmp_path, pool=FakePool({}))
    text = asyncio.run(core.dispatch("nosuchtool", {}, route="mcp"))
    handler_text = asyncio.run(FakeServer.handler("nosuchtool", {}))[0].text
    assert text == handler_text
    assert json.loads(text)["error"].startswith("unknown tool: nosuchtool")

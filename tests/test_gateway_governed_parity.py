"""W3.1 step 3 (Hydra#94): real-closure parity between the gateway and governed_call.

The ``call_tool`` handler is captured from main()'s OWN ``@server.call_tool()``
registration (same seam as test_gateway_governed_fallback.py), not
reimplemented. For each case the decoded JSON payload the gateway returns is
compared with a direct ``governed_call`` using the same server, tool, args and
an equal ctx (same catalog, packs, squad_id, same fake backend type).

If the gateway bypassed ``governed_call`` and proxied to the backend directly,
the rbac_deny and venom_refuse cases would diverge (and touch the backend).
Telemetry never reaches the repo: ``telemetry.emit`` is replaced by a recorder
and every ctx uses ``project_root=tmp_path``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from types import SimpleNamespace

import pytest

from hydra_core import gateway_runtime as gr
from hydra_core import telemetry, venom
from hydra_core.toolshed import build_default_shed
from mcp_servers.hydra_gateway import server as gw


class FakeServer:
    handler = None

    def __init__(self, *a, **k):
        pass

    def list_tools(self):
        return lambda fn: fn

    def call_tool(self):
        def deco(fn):
            FakeServer.handler = fn
            return fn
        return deco

    def create_initialization_options(self):
        return None

    async def run(self, *a, **k):
        return None


class _FakeStdio:
    async def __aenter__(self):
        return (None, None)

    async def __aexit__(self, *exc):
        return False


class FakePool:
    instances: list = []

    def __init__(self, specs=None):
        self.calls: list = []
        FakePool.instances.append(self)

    async def call_tool(self, server, tool, args):
        self.calls.append((server, tool, args))
        return {"ok": True, "result": "proxied"}

    async def close(self):
        return None


def _first_catalogued():
    shed = build_default_shed()
    server = sorted(shed._catalog)[0]
    return server, shed._catalog[server][0].name


class Harness:
    """Captures the gateway's real handler and a ctx-equal direct-call path."""

    def __init__(self, monkeypatch, tmp_path, *, squad_id=None, packs=None):
        import mcp.server
        import mcp.server.stdio

        self.tmp_path = tmp_path
        self.server, self.tool = _first_catalogued()
        self.events: list = []
        self.built_ctxs: list = []
        monkeypatch.setattr(
            telemetry, "emit",
            lambda root, wid, name, payload=None, *a, **k:
                self.events.append((name, payload)))

        real_builder = gw._gateway_call_ctx

        def wrapped(shed, gw_packs, call_backend, project_root):
            ctx = real_builder(shed, gw_packs, call_backend, tmp_path)
            ctx = dataclasses.replace(
                ctx, squad_id=squad_id,
                packs=dict(packs) if packs is not None else ctx.packs)
            self.built_ctxs.append(ctx)
            return ctx

        monkeypatch.setattr(gw, "_gateway_call_ctx", wrapped)
        monkeypatch.setattr(mcp.server, "Server", FakeServer)
        monkeypatch.setattr(mcp.server.stdio, "stdio_server", lambda: _FakeStdio())
        monkeypatch.setattr(gw, "_load_backend_registry", lambda: {self.server: {}})
        monkeypatch.setattr(gw, "_load_schema_cache", lambda: {})
        monkeypatch.setattr(gw, "discover_squads", lambda root: {})
        monkeypatch.setattr(gw, "AsyncBackendPool", FakePool)
        FakeServer.handler = None
        FakePool.instances.clear()
        gw.main()
        self.handler = FakeServer.handler
        assert self.handler is not None
        assert len(self.built_ctxs) == 1
        self.gateway_pool = FakePool.instances[0]
        gctx = self.built_ctxs[0]
        # Direct path: equal ctx (same catalog/packs/squad_id), same fake backend type.
        self.direct_pool = FakePool({})
        self.direct_ctx = gr.GatewayCallContext(
            call_backend=self.direct_pool.call_tool,
            catalog={k: set(v) for k, v in gctx.catalog.items()},
            squad_id=gctx.squad_id, packs=gctx.packs,
            project_root=tmp_path)

    def both(self, args):
        name = f"{self.server}__{self.tool}"
        self.events.clear()
        out = asyncio.run(self.handler(name, dict(args)))
        gateway_payload = json.loads(out[0].text)
        gateway_events = list(self.events)
        self.events.clear()
        direct = asyncio.run(gr.governed_call(
            self.server, self.tool, dict(args), self.direct_ctx))
        direct_payload = json.loads(json.dumps(direct, default=str))
        direct_events = list(self.events)
        return gateway_payload, direct_payload, gateway_events, direct_events


def _assert_one_event_each(g_events, d_events, name):
    # W3.2 / OD4: count only gateway.call.* events (identity events are separate)
    g_events = [e for e in g_events if e[0].startswith("gateway.call.")]
    d_events = [e for e in d_events if e[0].startswith("gateway.call.")]
    assert len(g_events) == 1 and len(d_events) == 1
    assert g_events[0][0] == d_events[0][0] == name


def test_captured_handler_is_the_gateways_own_registration(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path)
    assert h.handler is FakeServer.handler
    assert "main" in h.handler.__qualname__
    assert h.handler.__name__ == "_call_tool"
    assert h.handler.__code__.co_filename == gw.__file__
    assert h.handler.__module__ == gw.__name__


def test_parity_rbac_deny(monkeypatch, tmp_path):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    pack = SimpleNamespace(entrypoint="mcp", tools=())  # declares nothing
    h = Harness(monkeypatch, tmp_path, squad_id="sq", packs={"sq": pack})
    assert h.built_ctxs[0].squad_id == h.direct_ctx.squad_id == "sq"
    g, d, ge, de = h.both({"a": 1})
    assert g == d
    assert g["ok"] is False
    assert g["error"]["code"] == "gateway.rbac_denied"
    assert h.gateway_pool.calls == [] and h.direct_pool.calls == []
    _assert_one_event_each(ge, de, gr.EVENT_DENY)


def test_parity_venom_refuse(monkeypatch, tmp_path):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    monkeypatch.setattr(venom, "_REGISTRY", {})
    venom.register_venom("payment.charge", owner_squad="t",
                         refusal_patterns=["charge card"],
                         audit_sink=lambda record: "audit-fixed")
    h = Harness(monkeypatch, tmp_path)
    g, d, ge, de = h.both({"note": "please charge card now"})
    assert g == d
    assert g["ok"] is False
    assert g["error"]["code"] == "gateway.venom_refused"
    assert h.gateway_pool.calls == [] and h.direct_pool.calls == []
    _assert_one_event_each(ge, de, gr.EVENT_REFUSE)


def test_parity_no_daemons(monkeypatch, tmp_path):
    assert os.environ.get("HYDRA_TEST_NO_DAEMONS") == "1"
    monkeypatch.setattr(venom, "_REGISTRY", {})
    h = Harness(monkeypatch, tmp_path)
    g, d, ge, de = h.both({"a": 1})
    assert os.environ.get("HYDRA_TEST_NO_DAEMONS") == "1"
    assert g == d
    assert g["ok"] is False
    assert g["error"]["code"] == "gateway.no_daemons"
    assert h.gateway_pool.calls == [] and h.direct_pool.calls == []
    _assert_one_event_each(ge, de, gr.EVENT_REFUSE)

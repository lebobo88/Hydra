"""W3.1 step 2 (Hydra#94): the gateway's real call_tool handler is governed.

The handler is captured from main()'s own ``@server.call_tool()`` registration
by substituting a recording ``Server`` (no stdio, no daemons).
"""
from __future__ import annotations

import asyncio
import json

import pytest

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

    def __init__(self, specs):
        self.calls = []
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


def _capture_handler(monkeypatch, specs, pool_cls):
    import mcp.server
    import mcp.server.stdio

    monkeypatch.setattr(mcp.server, "Server", FakeServer)
    monkeypatch.setattr(mcp.server.stdio, "stdio_server", lambda: _FakeStdio())
    monkeypatch.setattr(gw, "_load_backend_registry", lambda: specs)
    monkeypatch.setattr(gw, "_load_schema_cache", lambda: {})
    monkeypatch.setattr(gw, "discover_squads", lambda root: {})
    monkeypatch.setattr(gw, "AsyncBackendPool", pool_cls)
    FakeServer.handler = None
    FakePool.instances.clear()
    gw.main()
    assert FakeServer.handler is not None
    return FakeServer.handler


def _call(handler, name, args=None):
    out = asyncio.run(handler(name, args or {}))
    return json.loads(out[0].text)


def test_uncatalogued_fallback_refused_and_backend_untouched(monkeypatch):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    server, _tool = _first_catalogued()
    handler = _capture_handler(monkeypatch, {server: {}}, FakePool)
    for name in (f"{server}__no_such_tool", "nosuchserver__x"):
        payload = _call(handler, name)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "gateway.catalog_refused"
        assert set(payload["error"]) == {"code", "server", "tool", "reason"}
    assert FakePool.instances[0].calls == []


def test_catalogued_fallback_route_is_proxied(monkeypatch):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    server, tool = _first_catalogued()
    # Empty specs -> nothing advertised -> the name takes the fallback branch.
    handler = _capture_handler(monkeypatch, {}, FakePool)
    payload = _call(handler, f"{server}__{tool}", {"a": 1})
    assert payload == {"ok": True, "result": "proxied"}
    assert FakePool.instances[0].calls == [(server, tool, {"a": 1})]


def test_catalogued_normal_route_is_proxied(monkeypatch):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    server, tool = _first_catalogued()
    handler = _capture_handler(monkeypatch, {server: {}}, FakePool)
    payload = _call(handler, f"{server}__{tool}")
    assert payload == {"ok": True, "result": "proxied"}
    assert len(FakePool.instances[0].calls) == 1
    assert FakePool.instances[0].calls[0][:2] == (server, tool)


def test_catalogued_unconfigured_backend_not_connected_unchanged(monkeypatch):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    server, tool = _first_catalogued()
    handler = _capture_handler(monkeypatch, {}, gw.AsyncBackendPool)
    payload = _call(handler, f"{server}__{tool}")
    # Byte-for-byte the pre-existing AsyncBackendPool.call_tool failure.
    assert payload == {"status": "failed",
                       "error": f"backend {server!r} not connected"}


def test_gateway_call_ctx_is_injectable_and_unstamped(monkeypatch):
    """Tests may substitute the ctx builder; production never stamps identity."""
    shed = build_default_shed()
    ctx = gw._gateway_call_ctx(shed, {}, FakePool({}).call_tool, gw.Path("."))
    assert ctx.squad_id is None
    server, tool = _first_catalogued()
    assert tool in ctx.catalog[server]

"""W3.2 step 4 (Hydra#95): central gateway baseline grants."""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest

from hydra_core import boundary, gateway_baseline as gb, gateway_runtime as gr
from hydra_core import squad_loader, telemetry
from hydra_core.toolshed import build_default_shed

WRITE_RE = re.compile(r"(?i)(write|delete|update|put|insert|evolve|propose|set|upsert|forget)")
MEM_TOOL = ("hydra_memory", "hydra-mem.read_episodic")
MEM_WRITE = ("hydra_memory", "hydra-mem.write_episodic")
GARLAND_SHIM = ("rlm_creative", "rlm.command.list")
SENATE_SHIM = ("senate", "senate.command.list")


def _catalog():
    return {s: {e.name for e in es} for s, es in build_default_shed()._catalog.items()}


class Backend:
    def __init__(self):
        self.calls = []

    async def __call__(self, server, tool, args):
        self.calls.append((server, tool))
        return {"ok": True, "result": 1}


def _pack(slug, entry="claude-native"):
    return SimpleNamespace(slug=slug, entrypoint=entry, tools=())


@pytest.fixture
def events(monkeypatch):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    rec: list = []
    monkeypatch.setattr(
        telemetry, "emit", lambda root, wf, name, payload=None, *a, **k: rec.append(name))
    return rec


def _call(squad, server, tool, mode="enforce"):
    be = Backend()
    ctx = gr.GatewayCallContext(
        call_backend=be, catalog=_catalog(), squad_id=squad,
        packs={"garland": _pack("garland"), "engineering": _pack("engineering", "mcp")},
        handoffs=[], rbac_mode=mode)
    return asyncio.run(gr.governed_call(server, tool, {}, ctx)), be


def test_every_baseline_tool_is_catalogued():
    cat = _catalog()
    pairs = set(gb.READ_ONLY_MEMORY_TOOLS)
    for shim in gb.PACK_SHIMS.values():
        pairs |= set(shim)
    assert pairs
    for server, tool in pairs:
        assert tool in cat.get(server, ()), (server, tool)


def test_every_active_pack_has_shim_entry_or_named_exemption(monkeypatch):
    assert gb.unclassified_active_packs() == []
    for reason in gb.SHIM_EXEMPTIONS.values():
        assert reason
    assert not set(gb.PACK_SHIMS) & set(gb.SHIM_EXEMPTIONS)
    real = squad_loader.discover_squads()
    monkeypatch.setattr(squad_loader, "discover_squads",
                        lambda *a, **k: {**real, "newpack": _pack("newpack")})
    assert gb.unclassified_active_packs() == ["newpack"]


def test_marketing_packs_listed_explicitly():
    for slug in ("marketing-strategy", "marketing-creative", "marketing-research",
                 "marketing-production", "marketing-ops"):
        assert slug in gb.PACK_SHIMS or slug in gb.SHIM_EXEMPTIONS


def test_memory_baseline_is_read_only():
    servers = {s for s, _ in gb.READ_ONLY_MEMORY_TOOLS}
    assert "hydra_memory" in servers and "eights" in servers
    for _, tool in gb.READ_ONLY_MEMORY_TOOLS:
        assert not WRITE_RE.search(tool), tool


def test_own_shim_and_memory_pass(events):
    for server, tool in (GARLAND_SHIM, MEM_TOOL):
        events.clear()
        out, be = _call("garland", server, tool)
        assert out == {"ok": True, "result": 1}
        assert be.calls == [(server, tool)]
        assert events == ["gateway.call.allow"]


def test_exempt_pack_gets_memory_only(events):
    out, be = _call("engineering", *MEM_TOOL)
    assert out.get("ok") is True and len(be.calls) == 1
    out, be = _call("engineering", *GARLAND_SHIM)
    assert out["error"]["code"] == "gateway.rbac_denied"
    assert be.calls == []


def test_other_pack_shim_still_denied(events):
    for server, tool in (SENATE_SHIM, MEM_WRITE):
        out, be = _call("garland", server, tool)
        assert out["error"]["code"] == "gateway.rbac_denied"
        assert be.calls == []


def test_baseline_skips_rbac_in_shadow_mode(events):
    out, be = _call("garland", *MEM_TOOL, mode="shadow")
    assert out.get("ok") is True and events == ["gateway.call.allow"]


def test_dispatcher_rbac_unchanged():
    got = boundary.check_tool_rbac(
        "rlm_creative", "rlm.command.list", "garland",
        packs={"garland": _pack("garland")}, handoffs=[])
    assert got == ("RBAC: squad 'garland' is not authorized for tool "
                   "'rlm.command.list' on server 'rlm_creative'. Declared tools: []")

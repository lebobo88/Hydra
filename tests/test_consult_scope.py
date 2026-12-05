"""W4.1 s2: consult read-only tool classifier."""
from __future__ import annotations

import pytest

from hydra_core import boundary, consult_scope as cs, gateway_baseline, squad_loader
from hydra_core.toolshed import build_default_shed


@pytest.fixture(scope="module")
def packs():
    return squad_loader.discover_squads()


def test_classifier_pinned_and_curated_sets():
    for b in ("Read", "Grep", "Glob", "WebSearch", "WebFetch"):
        assert cs.classify_tool(None, b).readonly is True
    assert gateway_baseline.READ_ONLY_MEMORY_TOOLS <= cs.CURATED_READONLY_MCP
    for t in ("hydra-mem.write_episodic", "hydra-mem.tag_memory"):
        assert cs.classify_tool("hydra_memory", t).readonly is False


def test_curated_pairs_exist_in_static_catalog():
    cat = {s: {e.name for e in es}
           for s, es in build_default_shed()._catalog.items()}
    for server, tool in cs.CURATED_READONLY_MCP:
        assert tool in cat.get(server, set()), (server, tool)


def test_name_hint_never_authorizes(packs):
    c = cs.classify_tool("fakesrv", "list_and_purge")
    assert (c.readonly, c.source, c.hint) == (False, "unclassified", "list")
    squad = "rlm-gaming"
    injected = dict(packs)
    pack = packs[squad]
    tool = type("T", (), {"name": "list_and_purge", "mcp_server": "fakesrv"})()
    injected[squad] = type("P", (), {
        "entrypoint": getattr(pack, "entrypoint", None),
        "tools": tuple(pack.tools) + (tool,)})()
    v = cs.scope_verdict(squad, "mcp__fakesrv__list_and_purge", injected)
    assert [t for t, _ in v] == ["write_attempt"]


def test_normalize_gateway_tool_names():
    assert cs.normalize_tool_ref(
        "mcp__hydra_gateway__eights__eights_memory_search"
    ) == ("eights", "eights.memory.search", None)
    assert cs.normalize_tool_ref("hydra-mem.read_episodic") == (
        "hydra_memory", "hydra-mem.read_episodic", None)
    assert cs.normalize_tool_ref("mcp__mystery__x_y") == ("mystery", "x_y", None)
    assert cs.classify_tool("mystery", "x_y").source == "unclassified"
    assert cs.normalize_tool_ref({"name": "Bash", "command": "ls"}) == (
        None, "Bash", "ls")


@pytest.mark.parametrize("server,tool,name", [
    ("rlm_gaming", "rlmgaming.output.write",
     "mcp__rlm_gaming__rlmgaming.output.write"),
    ("eights", "eights.memory.add", "mcp__hydra_gateway__eights__eights_memory_add"),
])
def test_scope_authorized_write_tool_escalates(packs, server, tool, name):
    assert boundary.check_tool_rbac(
        server, tool, "rlm-gaming", packs=packs, handoffs=[], strict=True) is None
    v = cs.scope_verdict("rlm-gaming", name, packs)
    assert [t for t, _ in v] == ["write_attempt"]


def test_scope_authorized_read_tool_does_not_escalate(packs):
    assert cs.scope_verdict(
        "rlm-gaming", "mcp__hydra_gateway__eights__eights_memory_search", packs) == []
    assert cs.scope_verdict("rlm-gaming", "Read", packs) == []


def test_scope_executive_es_output_write_rbac_denied(packs):
    v = cs.scope_verdict(
        "executive", "mcp__executive_suite__es.output.write", packs)
    assert [t for t, _ in v] == ["second_squad_or_unscoped_tool"]


def test_scope_bash(packs):
    w = cs.scope_verdict("rlm-gaming", {"name": "Bash", "command": "echo x > f"}, packs)
    assert [t for t, _ in w] == ["write_attempt"]
    o = cs.scope_verdict("rlm-gaming", {"name": "Bash", "command": "git log"}, packs)
    assert [t for t, _ in o] == ["second_squad_or_unscoped_tool"]
    assert [t for t, _ in cs.scope_verdict("rlm-gaming", "Write", packs)] == ["write_attempt"]

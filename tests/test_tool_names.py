"""Gateway and plugin tool-name forms (Hydra#272 S1). Hermetic."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from hydra_core import cli, consult_scope, gateway_identity as gi, tool_names as tn
from hydra_core.tool_names import GatewayToolName

REPO = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO / "plugins" / "hydra" / "hooks" / "hydra_hook.py"


def _load_hook() -> Any:
    spec = importlib.util.spec_from_file_location("hydra_hook_tool_names", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load_hook()


def _visible(tool: str) -> str:
    return tool.replace(".", "_").replace("-", "_")


CURATED = sorted(consult_scope.CURATED_READONLY_MCP)
GATEWAY_NAMES = [f"{tn.GATEWAY_PREFIX}{s}__{_visible(t)}" for s, t in CURATED]


def test_split_returns_all_four_fields() -> None:
    assert tn.split_gateway_tool(
        "mcp__hydra_gateway__hydra_memory__hydra-mem_semantic_search"
    ) == GatewayToolName(kind="gateway", plugin=None, server="hydra_memory",
                         tool="hydra-mem_semantic_search")
    assert tn.split_gateway_tool(
        "mcp__plugin_hydra_hydra_gateway__hydra_memory__hydra-mem_semantic_search"
    ) == GatewayToolName(kind="plugin", plugin="hydra", server="hydra_memory",
                         tool="hydra-mem_semantic_search")
    assert tn.split_gateway_tool(
        "mcp__plugin_my-plug_hydra_gateway__eights__memory_query"
    ) == GatewayToolName(kind="plugin", plugin="my-plug", server="eights",
                         tool="memory_query")


@pytest.mark.parametrize("name", [
    "mcp__plugin__hydra_gateway__s__t",
    "mcp__hydra_gateway__s",
    "mcp__hydra_gatewayx__s__t",
    "mcp__plugin_hydra_hydra_gatewayx__s__t",
    "mcp__hydra_gateway__s__",
    "mcp__hydra_gateway____t",
    "hydra_gateway__s__t",
    "Read",
    None,
    # another server whose tool is named "hydra_gateway__..."
    "mcp__plugin_x_evil__hydra_gateway__s__t",
    "mcp__plugin_evil_server__more__hydra_gateway__s__t",
])
def test_malformed_names_are_rejected(name: object) -> None:
    assert tn.split_gateway_tool(name) is None
    assert tn.is_gateway_tool(name) is False
    if isinstance(name, str):
        assert tn.gateway_twin(name) is None
        if name.startswith("mcp__plugin"):
            assert tn.to_direct(name) == name


@pytest.mark.parametrize("g", GATEWAY_NAMES)
def test_twin_round_trip(g: str) -> None:
    twin = tn.gateway_twin(g)
    assert twin is not None and twin != g
    assert tn.gateway_twin(twin) == g
    a, b = tn.split_gateway_tool(g), tn.split_gateway_tool(twin)
    assert a is not None and b is not None
    assert (a.server, a.tool) == (b.server, b.tool)
    assert (a.kind, a.plugin) == ("gateway", None)
    assert (b.kind, b.plugin) == ("plugin", tn.DEFAULT_PLUGIN)


def test_to_direct_strips_either_prefix_including_meta_tools() -> None:
    for prefix in (tn.GATEWAY_PREFIX, tn.plugin_prefix("my-plug")):
        assert tn.to_direct(prefix + "eights__memory_query") == "mcp__eights__memory_query"
        assert tn.to_direct(prefix + "gateway_health") == "mcp__gateway_health"
    assert tn.to_direct("mcp__eights__memory_query") == "mcp__eights__memory_query"


@pytest.mark.parametrize("server,tool", CURATED)
def test_normalize_tool_ref_agrees_across_forms(server: str, tool: str) -> None:
    direct = f"mcp__{server}__{_visible(tool)}"
    gateway = f"{tn.GATEWAY_PREFIX}{server}__{_visible(tool)}"
    plugin = tn.gateway_twin(gateway)
    for name in (direct, gateway, plugin):
        assert consult_scope.normalize_tool_ref(name) == (server, tool, None), name


def test_expected_tool_names_covers_both_forms() -> None:
    assert gi.expected_tool_names("eights__memory_query", plugin="my-plug") == (
        "mcp__hydra_gateway__eights__memory_query",
        "mcp__plugin_my-plug_hydra_gateway__eights__memory_query")


def test_hook_mirror_parity() -> None:
    assert hook.GATEWAY_PREFIX_RE.pattern == tn.GATEWAY_PREFIX_RE.pattern
    assert hook.GATEWAY_TOOL_PREFIX == tn.GATEWAY_PREFIX
    assert hook.GATEWAY_PLUGIN_TOOL_PREFIX == tn.plugin_prefix()


def test_hook_readonly_names_carry_all_three_forms() -> None:
    for g in GATEWAY_NAMES:
        for name in (g, tn.to_direct(g), tn.gateway_twin(g)):
            assert name in hook.READONLY_TOOL_NAMES, name


def test_hook_plugin_form_pre_is_routed_but_unbound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = hook._handle_gateway_pre

    def spy(payload: dict[str, Any], tool_name: str, environ: Any) -> int:
        calls.append(tool_name)
        return real(payload, tool_name, environ)

    monkeypatch.setattr(hook, "_handle_gateway_pre", spy)
    name = "mcp__plugin_hydra_hydra_gateway__hydra_memory__hydra-mem_semantic_search"
    root = tmp_path / "proj"
    root.mkdir()
    key = tmp_path / "keys" / "gateway_identity.key"
    env = {"CLAUDE_PROJECT_DIR": str(root),
           "HYDRA_GATEWAY_IDENTITY_KEY_PATH": str(key)}
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": name,
        "tool_input": {"query": "status"},
        "mcp_server": {"name": "plugin:hydra:hydra_gateway", "source": "plugin"},
    }

    rc = hook.main(["hydra_hook.py", "pre"], json.dumps(payload), env)

    assert rc == 0
    assert calls == [name]
    assert capsys.readouterr().out == ""  # no updatedInput, so no _hydra_ctx
    assert not key.exists()
    audit = (root / ".hydra" / "hydra_hook.audit.jsonl").read_text(encoding="utf-8")
    stamps = [x for x in map(json.loads, audit.splitlines())
              if x.get("event") == "gateway_stamp"]
    assert [(x["decision"], x["reason"]) for x in stamps] == [
        ("unbound", "mcp_server_name")]


def test_migrate_hooks_leaves_plugin_form_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = "mcp__plugin_hydra_hydra_gateway__eights__memory_query"
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps({"allow": [plugin, "mcp__eights__memory_query"]}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    expected = {"allow": [plugin, "mcp__hydra_gateway__eights__memory_query"]}

    for _ in range(2):  # idempotent
        assert cli._cmd_gateway_migrate_hooks(argparse.Namespace()) == 0
        assert json.loads(settings.read_text(encoding="utf-8")) == expected

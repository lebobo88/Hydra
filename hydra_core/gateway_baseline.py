"""Central gateway baseline grants (W3.2 step 4, Hydra#95).

Every identified squad may, through the gateway only, call:

* the read-only memory tools in :data:`READ_ONLY_MEMORY_TOOLS`, and
* its OWN skill-pack shim pair (``command.list`` / ``output.write``) from
  :data:`PACK_SHIMS`.

All tool names come from the static ToolShed catalog
(``hydra_core.toolshed.build_default_shed()._catalog``); a test asserts each
pair exists there. ``boundary.check_tool_rbac`` and ``MCPStdioDispatcher`` RBAC
are untouched -- this baseline is consulted only by ``gateway_runtime``.

``PACK_SHIMS`` is derived lazily (module ``__getattr__``) from
``squad_node._SKILL_PACK_SHIMS`` (lazy import, as at ``boundary.py``) so this
module never imports ``squad_node`` at import time.
"""
from __future__ import annotations

from typing import Any

#: (server, tool) pairs, catalogued in build_default_shed()._catalog.
READ_ONLY_MEMORY_TOOLS: frozenset[tuple[str, str]] = frozenset({
    ("hydra_memory", "hydra-mem.read_episodic"),
    ("hydra_memory", "hydra-mem.list_workflow"),
    ("hydra_memory", "hydra-mem.semantic_search"),
    ("eights", "eights.memory.search"),
    ("eights", "eights.memory.get"),
})

#: Packs whose own shim pair is granted centrally.
_BASELINE_SHIM_PACKS: tuple[str, ...] = ("garland", "legal-compliance")
_SHIM_TOOL_SUFFIXES: tuple[str, ...] = (".command.list", ".output.write")

_cached_shims: dict[str, frozenset[tuple[str, str]]] | None = None


def _derive_pack_shims() -> dict[str, frozenset[tuple[str, str]]]:
    from .squad_node import _SKILL_PACK_SHIMS  # noqa: PLC0415 - lazy, avoids cycle
    out: dict[str, frozenset[tuple[str, str]]] = {}
    for slug in _BASELINE_SHIM_PACKS:
        shim = _SKILL_PACK_SHIMS[slug]
        out[slug] = frozenset(
            (shim["server"], f"{shim['prefix']}{suffix}")
            for suffix in _SHIM_TOOL_SUFFIXES)
    return out


def __getattr__(name: str) -> Any:
    global _cached_shims
    if name == "PACK_SHIMS":
        if _cached_shims is None:
            _cached_shims = _derive_pack_shims()
        return _cached_shims
    raise AttributeError(name)


_NO_SHIM = "no centrally granted skill shim; baseline grants memory reads only"
_NOT_YET = ("shim exists in squad_node but is not centrally granted yet; "
            "baseline grants memory reads only (Hydra#119)")

#: squad_id -> reason it has no PACK_SHIMS entry. Every active pack has exactly
#: one of a PACK_SHIMS entry or a SHIM_EXEMPTIONS entry.
SHIM_EXEMPTIONS: dict[str, str] = {
    "engineering": _NO_SHIM + " (mcp pair-programmer harness)",
    "executive": _NO_SHIM,
    "planning": _NO_SHIM,
    "healthcare": _NO_SHIM + " (stub)",
    "sales-gtm": _NO_SHIM + " (stub)",
    "research-ds": _NO_SHIM + " (stub)",
    "rlm-gaming": _NOT_YET,
    "customer-support": _NOT_YET,
    "marketing-strategy": _NOT_YET,
    "marketing-creative": _NOT_YET,
    "marketing-research": _NOT_YET,
    "marketing-production": _NOT_YET,
    "marketing-ops": _NOT_YET,
}


def baseline_allows(squad_id: str | None, server: str, tool: str) -> bool:
    """True when the identified squad is centrally granted ``server``/``tool``."""
    if squad_id is None:
        return False
    if (server, tool) in READ_ONLY_MEMORY_TOOLS:
        return True
    return (server, tool) in __getattr__("PACK_SHIMS").get(squad_id, frozenset())


def unclassified_active_packs() -> list[str]:
    """Active (non-stub) discovered packs with not exactly one of a shim entry
    or a named exemption."""
    from . import squad_loader  # noqa: PLC0415
    shims = __getattr__("PACK_SHIMS")
    bad: list[str] = []
    for slug, pack in squad_loader.discover_squads().items():
        if getattr(pack, "entrypoint", None) == "stub":
            continue
        in_shim = slug in shims
        reason = SHIM_EXEMPTIONS.get(slug)
        if in_shim == bool(reason):  # both or neither
            bad.append(slug)
    return sorted(bad)

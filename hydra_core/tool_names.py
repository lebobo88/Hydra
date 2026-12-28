"""Gateway tool-name forms (Hydra#272). Pure: stdlib only, no provider imports.

A gateway tool reaches the host under one of two names:

* gateway form: ``mcp__hydra_gateway__<server>__<tool>``
* plugin form:  ``mcp__plugin_<plugin>_hydra_gateway__<server>__<tool>``

``plugins/hydra/hooks/hydra_hook.py`` cannot import this module and carries a
mirror of :data:`GATEWAY_PREFIX_RE`; a parity test pins the two patterns.
"""
from __future__ import annotations

import re
from typing import Literal, NamedTuple

GATEWAY_SERVER: str = "hydra_gateway"
DEFAULT_PLUGIN: str = "hydra"

#: Un-anchored, for hooks.json matchers and tests.
GATEWAY_PREFIX_FRAGMENT: str = (
    r"mcp__(?:plugin_[A-Za-z0-9_-]+?_)?hydra_gateway__")
GATEWAY_PREFIX_RE: re.Pattern[str] = re.compile("^" + GATEWAY_PREFIX_FRAGMENT)

GATEWAY_PREFIX: str = f"mcp__{GATEWAY_SERVER}__"
_PLUGIN_HEAD = "mcp__plugin_"
_PLUGIN_TAIL = f"_{GATEWAY_SERVER}__"

Kind = Literal["gateway", "plugin"]


class GatewayToolName(NamedTuple):
    kind: Kind
    plugin: str | None
    server: str
    tool: str


def plugin_prefix(plugin: str = DEFAULT_PLUGIN) -> str:
    """The plugin-form prefix for ``plugin``."""
    return f"{_PLUGIN_HEAD}{plugin}{_PLUGIN_TAIL}"


def _match_prefix(name: object) -> tuple[Kind, str | None, str] | None:
    """``(kind, plugin, remainder)`` when ``name`` carries a gateway prefix.

    The fragment alone lets the plugin part span a ``__`` delimiter, so that
    ``mcp__plugin_x_y__hydra_gateway__s__t`` (server ``plugin_x_y``) would
    pass as a gateway name. Such a plugin part is refused here."""
    if not isinstance(name, str):
        return None
    m = GATEWAY_PREFIX_RE.match(name)
    if m is None:
        return None
    rest = name[m.end():]
    if m.group() == GATEWAY_PREFIX:
        return "gateway", None, rest
    plugin = m.group()[len(_PLUGIN_HEAD):-len(_PLUGIN_TAIL)]
    if "__" in plugin or plugin.endswith("_"):
        return None
    return "plugin", plugin, rest


def split_gateway_tool(name: object) -> GatewayToolName | None:
    """Parse either form; ``None`` for anything else, including a missing or
    empty server or tool segment and a trailing ``__``."""
    parsed = _match_prefix(name)
    if parsed is None:
        return None
    kind, plugin, rest = parsed
    server, _sep, tool = rest.partition("__")
    if not server or not tool or tool.endswith("__"):
        return None
    return GatewayToolName(kind, plugin, server, tool)


def is_gateway_tool(name: object) -> bool:
    return split_gateway_tool(name) is not None


def gateway_twin(name: str, plugin: str = DEFAULT_PLUGIN) -> str | None:
    """Gateway form -> ``plugin``'s plugin form; any plugin form -> gateway
    form (``plugin`` is then unused). ``None`` if ``name`` is neither."""
    parts = split_gateway_tool(name)
    if parts is None:
        return None
    prefix = plugin_prefix(plugin) if parts.kind == "gateway" else GATEWAY_PREFIX
    return f"{prefix}{parts.server}__{parts.tool}"


def to_direct(name: str) -> str:
    """Swap either gateway prefix for ``mcp__``; other names are unchanged.

    Prefix-only on purpose: single-segment gateway meta-tools
    (``gateway.health``) are stripped too."""
    parsed = _match_prefix(name)
    return name if parsed is None else "mcp__" + parsed[2]

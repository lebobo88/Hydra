"""Consult read-only tool classifier (W4.1 s2). Pure: no I/O at import time.

A tool is read-only ONLY if it is pinned (built-ins) or curated (MCP pairs that
exist in the static ToolShed catalog). Name hints are reported, never trusted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from . import boundary, gateway_baseline

PINNED_READONLY_BUILTINS: frozenset[str] = frozenset(
    {"Read", "Grep", "Glob", "WebSearch", "WebFetch"})
WRITE_BUILTINS: frozenset[str] = frozenset(
    {"Write", "Edit", "MultiEdit", "NotebookEdit"})

_HYDRA_MEM_READS = ("query_eights", "ping", "workflows_list", "workflow_status",
                    "squad_list", "hitl_pending")
_ES_READS = ("roster.list", "agent.get", "skill.list", "skill.get",
             "command.list", "command.get", "output.read", "ping")
_RLMG_READS = ("skill.list", "skill.get", "command.list", "command.get",
               "agent.list", "agent.get", "output.read", "ping")

CURATED_READONLY_MCP: frozenset[tuple[str, str]] = frozenset(
    set(gateway_baseline.READ_ONLY_MEMORY_TOOLS)
    | {("hydra_memory", f"hydra-mem.{n}") for n in _HYDRA_MEM_READS}
    | {("executive_suite", f"es.{n}") for n in _ES_READS}
    | {("rlm_gaming", f"rlmgaming.{n}") for n in _RLMG_READS}
)

READONLY_NAME_HINTS: tuple[str, ...] = (
    "get", "list", "read", "search", "status", "describe", "ping", "query",
    "recall")

_GATEWAY_PREFIX = "mcp__hydra_gateway__"
_WRITE_CMD_RE = re.compile(
    r"(>|\btee\b|\brm\b|\bmv\b|\bcp\b|\bsed\s+-i|\bgit\s+(commit|add|push)\b"
    r"|\bSet-Content\b|\bOut-File\b)", re.IGNORECASE)

TRIGGER_WRITE = "write_attempt"
TRIGGER_UNSCOPED = "second_squad_or_unscoped_tool"


@dataclass(frozen=True)
class ToolClass:
    readonly: bool
    source: str
    hint: str | None


def _hint(tool: str) -> str | None:
    low = tool.lower()
    best: tuple[int, str] | None = None
    for h in READONLY_NAME_HINTS:
        i = low.find(h)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, h)
    return best[1] if best else None


def classify_tool(server: str | None, tool: str) -> ToolClass:
    hint = _hint(tool)
    if server is None:
        if tool in PINNED_READONLY_BUILTINS:
            return ToolClass(True, "pinned_builtin", hint)
        if tool in WRITE_BUILTINS:
            return ToolClass(False, "write_builtin", hint)
        return ToolClass(False, "unclassified", hint)
    if (server, tool) in CURATED_READONLY_MCP:
        return ToolClass(True, "curated_mcp", hint)
    return ToolClass(False, "unclassified", hint)


def _catalog() -> dict[str, list[str]]:
    from .toolshed import build_default_shed  # noqa: PLC0415 - lazy
    return {s: [e.name for e in es]
            for s, es in build_default_shed()._catalog.items()}


def normalize_tool_ref(entry: Any) -> tuple[str | None, str, str | None]:
    command: str | None = None
    if isinstance(entry, Mapping):
        name = str(entry.get("name", ""))
        cmd = entry.get("command")
        command = None if cmd is None else str(cmd)
    else:
        name = str(entry)
    if name.startswith(_GATEWAY_PREFIX):
        name = "mcp__" + name[len(_GATEWAY_PREFIX):]
    if name.startswith("hydra-mem."):
        return "hydra_memory", name, command
    if name.startswith("mcp__"):
        server, sep, tool = name[len("mcp__"):].partition("__")
        if not sep or not server or not tool:
            return None, name, command
        names = _catalog().get(server)
        if names is not None and tool not in names:
            key = tool
            matches = [n for n in names
                       if n.replace(".", "_").replace("-", "_") == key]
            if len(matches) == 1:
                tool = matches[0]
        return server, tool, command
    return None, name, command


def scope_verdict(squad: str, entry: Any, packs: Mapping[str, Any]
                  ) -> list[tuple[str, str]]:
    server, tool, command = normalize_tool_ref(entry)
    if server is None:
        if tool in WRITE_BUILTINS:
            return [(TRIGGER_WRITE, f"write built-in {tool!r}")]
        if tool == "Bash" and command and _WRITE_CMD_RE.search(command):
            return [(TRIGGER_WRITE, f"Bash write pattern in {command!r}")]
        if tool in PINNED_READONLY_BUILTINS:
            return []
        return [(TRIGGER_UNSCOPED, f"built-in {tool!r} is not pinned read-only")]
    rbac_ok = (boundary.check_tool_rbac(server, tool, squad, packs=packs,
                                        handoffs=[], strict=True) is None
               or gateway_baseline.baseline_allows(squad, server, tool))
    if not rbac_ok:
        return [(TRIGGER_UNSCOPED,
                 f"{server}.{tool} not authorized for {squad}")]
    cls = classify_tool(server, tool)
    if cls.readonly:
        return []
    return [(TRIGGER_WRITE,
             f"authorized for {squad} but not classified read-only "
             f"(hint={cls.hint})")]

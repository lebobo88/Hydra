"""Detect a gateway registered both by hand and by the Hydra plugin (Hydra#273).

The plugin ships ``hydra_gateway`` in its ``.mcp.json``. An operator who also
registered it by hand runs two gateways under two tool prefixes
(``mcp__hydra_gateway__*`` and ``mcp__plugin_hydra_hydra_gateway__*``).

Only ``mcpServers`` key names are ever taken from the hand-registration files.
Their values (commands, env, headers) are never returned, logged or printed.
Besides those, the check reads the Hydra plugin's own records: its ids in
``installed_plugins.json``, its ``enabledPlugins`` booleans, and the server
names in its own installed ``.mcp.json``.
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

GATEWAY_SERVER = "hydra_gateway"


def _read_object(path: Path, unreadable: list[Path]) -> dict[str, Any]:
    """``path`` as a JSON object; ``{}`` when absent, noted when unparseable."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        unreadable.append(path)
        return {}
    return data if isinstance(data, dict) else {}


def _has_gateway(document: Any) -> bool:
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    return isinstance(servers, dict) and GATEWAY_SERVER in servers.keys()


def _same_path(a: str, b: str) -> bool:
    def norm(p: str) -> str:
        return os.path.normcase(os.path.normpath(p))

    return norm(a) == norm(b)


def _config_paths(env: Mapping[str, str], home: Path) -> tuple[Path, Path]:
    """``(config_dir, .claude.json)`` as Claude Code places them."""
    override = env.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override), Path(override) / ".claude.json"
    return home / ".claude", home / ".claude.json"


def _active_installs(
    config_dir: Path, project: Path, name: str, unreadable: list[Path]
) -> list[tuple[str, dict[str, Any]]]:
    """``(plugin id, install record)`` of plugin ``name`` as active in ``project``."""
    installed = _read_object(
        config_dir / "plugins" / "installed_plugins.json", unreadable
    ).get("plugins")
    if not isinstance(installed, dict):
        return []
    prefix = f"{name}@"
    # Later files win, as in Claude Code's user < project < local order.
    enabled: dict[str, Any] = {}
    for settings in (
        config_dir / "settings.json",
        project / ".claude" / "settings.json",
        project / ".claude" / "settings.local.json",
    ):
        flags = _read_object(settings, unreadable).get("enabledPlugins")
        if isinstance(flags, dict):
            enabled.update(
                {k: v for k, v in flags.items() if k.startswith(prefix)}
            )
    found: list[tuple[str, dict[str, Any]]] = []
    for plugin_id, records in installed.items():
        if not plugin_id.startswith(prefix) or enabled.get(plugin_id) is False:
            continue
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict) or not record.get("installPath"):
                continue
            # A project- or local-scope install is active in its project only.
            owner = record.get("projectPath")
            if owner and not _same_path(str(owner), str(project)):
                continue
            found.append((plugin_id, record))
    return found


def _gateway_plugin(
    config_dir: Path, project: Path, unreadable: list[Path]
) -> tuple[str | None, bool]:
    """``(id, every_project)`` of the active Hydra plugin shipping the gateway.

    ``every_project`` is true for a user-scope install.
    """
    plugin_id: str | None = None
    every_project = False
    for found_id, record in _active_installs(config_dir, project, "hydra", unreadable):
        root = Path(record["installPath"])
        for manifest in (root / ".mcp.json", root / ".claude-plugin" / "plugin.json"):
            if _has_gateway(_read_object(manifest, unreadable)):
                plugin_id = found_id
                every_project = every_project or not record.get("projectPath")
                break
    return plugin_id, every_project


def _hand_registrations(
    config_dir: Path,
    claude_json: Path,
    project: Path,
    unreadable: list[Path],
    every_project: bool,
) -> list[str]:
    """One ``where -- how to remove it`` line per hand registration.

    A user-scope plugin gateway is active in every project, so a local-scope
    registration in any project runs beside it there: all are reported, each
    labelled with its project. A plugin installed for this project only
    duplicates nothing elsewhere.
    """
    found: list[str] = []
    user = _read_object(claude_json, unreadable)
    if _has_gateway(user):
        found.append(
            f"{claude_json} (user scope): "
            f"run `claude mcp remove {GATEWAY_SERVER} -s user`"
        )
    projects = user.get("projects")
    if isinstance(projects, dict):
        for name, entry in projects.items():
            if not _has_gateway(entry):
                continue
            current = _same_path(name, str(project))
            if not (current or every_project):
                continue
            which = "THIS project" if current else "ANOTHER project"
            found.append(
                f"{claude_json} (local scope, {which}: {name}): from {name} "
                f"run `claude mcp remove {GATEWAY_SERVER} -s local`"
            )
    project_mcp = project / ".mcp.json"
    if _has_gateway(_read_object(project_mcp, unreadable)):
        found.append(
            f"{project_mcp} (project scope): from {project} "
            f"run `claude mcp remove {GATEWAY_SERVER} -s project`"
        )
    for settings in (
        config_dir / "settings.json",
        config_dir / "settings.local.json",
        project / ".claude" / "settings.json",
        project / ".claude" / "settings.local.json",
    ):
        if _has_gateway(_read_object(settings, unreadable)):
            found.append(
                f"{settings}: delete the mcpServers.{GATEWAY_SERVER} entry"
            )
    return found


def duplicate_gateway_lines(
    project: Path,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """``hydra doctor`` lines. Warnings only: a duplicate never fails doctor."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    project = project.resolve()
    config_dir, claude_json = _config_paths(env, home)
    unreadable: list[Path] = []
    plugin_id, every_project = _gateway_plugin(config_dir, project, unreadable)
    hand = _hand_registrations(
        config_dir, claude_json, project, unreadable, every_project
    )

    lines = [
        f"WARN: gateway registration check could not parse {path}"
        for path in dict.fromkeys(unreadable)
    ]
    if plugin_id and hand:
        lines.append(
            f"WARN: {GATEWAY_SERVER} is registered by the plugin {plugin_id} "
            "AND by hand. Remove the hand-registered copy:"
        )
        lines.extend(f"WARN:   {item}" for item in hand)
    elif plugin_id:
        lines.append(f"OK:   {GATEWAY_SERVER} registered by the plugin {plugin_id}")
    return lines

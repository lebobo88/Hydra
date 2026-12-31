"""``hydra doctor`` notices for gaps in the plugin install (Hydra#273).

Two gaps an operator cannot see from ``claude plugin install``:

* a squad routes to a pack that the ``hydra`` plugin does not depend on;
* the installed ``pp`` plugin has no built daemon (pair-programmer#119).

Both are warnings: neither fails doctor.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

from .gateway_registration import _active_installs, _config_paths
from .native_packs import NATIVE_PACKS

PLUGIN_MANIFEST = (
    Path(__file__).resolve().parents[1]
    / "plugins" / "hydra" / ".claude-plugin" / "plugin.json"
)
#: Squads whose pack is not in ``NATIVE_PACKS`` (other entrypoints).
_OTHER_PACKS = {"engineering": "pp", "customer-support": "xenia"}
#: Why a pack is left out, and where that is tracked.
_EXCLUDED = {
    "rlm-creative": "v1.0.0 plugin.json fails to load (lebobo88/RLM-Creative#25)",
    "senate": "v1.0.0 plugin.json fails to load (lebobo88/Senate#17)",
}


def _squads_by_pack(squads: Iterable[str]) -> dict[str, list[str]]:
    packs: dict[str, list[str]] = {}
    for slug in squads:
        native = NATIVE_PACKS.get(slug)
        name = native.plugin if native else _OTHER_PACKS.get(slug)
        if name and name != "hydra":
            packs.setdefault(name, []).append(slug)
    return packs


def uninstalled_pack_lines(
    squads: Iterable[str], manifest: Path = PLUGIN_MANIFEST
) -> list[str]:
    """One line per routed pack that the plugin's dependencies do not include."""
    try:
        declared = json.loads(manifest.read_text(encoding="utf-8"))["dependencies"]
        installed = {str(d).split("@")[0] for d in declared}
    except (OSError, ValueError, KeyError, TypeError):
        return [f"WARN: plugin pack check could not read dependencies from {manifest}"]
    return [
        f"WARN: the hydra plugin does not install pack {name} "
        f"(squad {', '.join(sorted(slugs))}): "
        f"{_EXCLUDED.get(name, 'not a declared dependency')}"
        for name, slugs in sorted(_squads_by_pack(squads).items())
        if name not in installed
    ]


def unbuilt_pp_lines(
    project: Path,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """Warn when the installed ``pp`` plugin has no ``daemon/dist``."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    config_dir, _ = _config_paths(env, home)
    lines = []
    for plugin_id, record in _active_installs(config_dir, project.resolve(), "pp", []):
        root = Path(record["installPath"])
        if not (root / "daemon" / "dist" / "index.js").is_file():
            lines.append(
                f"WARN: plugin {plugin_id} has no daemon/dist, so its MCP servers "
                f"and hooks fail (lebobo88/pair-programmer#119). Build it: run "
                f"`npm ci && npm run build` in {root / 'daemon'}"
            )
    return lines

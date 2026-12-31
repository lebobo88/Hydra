"""Start the Hydra MCP gateway from the installed plugin (Hydra#273).

``claude plugin install`` copies only ``plugins/hydra`` into the plugin cache,
so the gateway code is not beside this file there. ``HYDRA_ROOT``, when set, is
the only checkout considered: if it holds no gateway the launcher fails rather
than run some other checkout's code. When it is unset or empty, the checkout is
the ``../../..`` anchor (``--plugin-dir`` on a checkout), then
``AIAPP_BASE/Hydra``.

Nothing here reads or sets a credential. Backend specs and the operator key
stay in ``~/.hydra``.

stdout belongs to the MCP transport: every message goes to stderr.
"""
from __future__ import annotations

import os
import runpy
import sys
from collections.abc import Mapping
from pathlib import Path

_GATEWAY = Path("mcp_servers") / "hydra_gateway" / "server.py"


class InvalidHydraRoot(Exception):
    """``HYDRA_ROOT`` is set to a path that holds no gateway."""


def resolve_root(env: Mapping[str, str], script: Path) -> Path | None:
    """The Hydra checkout holding the gateway, or ``None``."""
    explicit = env.get("HYDRA_ROOT")
    if explicit:
        if not (Path(explicit) / _GATEWAY).is_file():
            raise InvalidHydraRoot(explicit)
        return Path(explicit).resolve()
    candidates: list[Path] = []
    parents = script.resolve().parents
    if len(parents) > 3:
        candidates.append(parents[3])
    if env.get("AIAPP_BASE"):
        candidates.append(Path(env["AIAPP_BASE"]) / "Hydra")
    for candidate in candidates:
        if (candidate / _GATEWAY).is_file():
            return candidate.resolve()
    return None


def main() -> int:
    try:
        root = resolve_root(os.environ, Path(__file__))
    except InvalidHydraRoot as exc:
        print(
            f"hydra-gateway: HYDRA_ROOT points at a path with no gateway: {exc} "
            f"(expected {_GATEWAY.as_posix()} under it). Fix or unset HYDRA_ROOT, "
            "then restart Claude Code.",
            file=sys.stderr,
        )
        return 2
    if root is None:
        print(
            "hydra-gateway: cannot locate the Hydra checkout: HYDRA_ROOT is not "
            "set, and neither the plugin folder's checkout nor AIAPP_BASE/Hydra "
            "holds the gateway. Set HYDRA_ROOT (or AIAPP_BASE) before starting "
            "Claude Code.",
            file=sys.stderr,
        )
        return 127
    # Same process environment as the hand registration this replaces:
    # cwd and PYTHONPATH both point at the checkout.
    os.environ["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(root), os.environ.get("PYTHONPATH", "")) if p
    )
    os.chdir(root)
    sys.path.insert(0, str(root))
    runpy.run_module("mcp_servers.hydra_gateway", run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

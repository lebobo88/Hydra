"""Start the Hydra MCP gateway from the installed plugin (Hydra#273).

``claude plugin install`` copies only ``plugins/hydra`` into the plugin cache,
so the gateway code is not beside this file there. The Hydra checkout is
resolved in the same order as ``bin/hydra``: ``HYDRA_ROOT``, then the
``../../..`` anchor (``--plugin-dir`` on a checkout), then ``AIAPP_BASE/Hydra``.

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


def resolve_root(env: Mapping[str, str], script: Path) -> Path | None:
    """The Hydra checkout holding the gateway, or ``None``."""
    candidates: list[Path] = []
    if env.get("HYDRA_ROOT"):
        candidates.append(Path(env["HYDRA_ROOT"]))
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
    root = resolve_root(os.environ, Path(__file__))
    if root is None:
        print(
            "hydra-gateway: cannot locate the Hydra checkout; set HYDRA_ROOT "
            "(or AIAPP_BASE) before starting Claude Code",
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

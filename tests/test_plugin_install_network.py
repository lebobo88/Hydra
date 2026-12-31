"""Hydra#273 acceptance: one `claude plugin install` brings Hydra and its packs.

Clones the pack tags from GitHub and runs the real `claude` plugin commands, so
it is skipped by default. It needs both markers: `network` for GitHub, and
`live_daemon` to lift the vendor-CLI guard (Hydra#246):

    pytest -m "network and live_daemon" tests/test_plugin_install_network.py

Everything Claude Code and Hydra write goes under a temporary HOME and
`CLAUDE_CONFIG_DIR`. No model is called: there is no `claude -p`.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from test_plugin_packaging import NOT_INSTALLABLE, PACKS

ROOT = Path(__file__).resolve().parents[1]

pytestmark = [pytest.mark.network, pytest.mark.live_daemon]


@pytest.fixture()
def sandbox():
    # The system temp dir, not the repo's: plugin cache paths are long.
    base = Path(tempfile.mkdtemp(prefix="h273-"))
    home, config = base / "home", base / "cfg"
    home.mkdir()
    config.mkdir()
    (home / "backends.json").write_text("{}", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE", "ANTHROPIC", "HYDRA_", "AIAPP_"))}
    env.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "CLAUDE_CONFIG_DIR": str(config),
        "HYDRA_HOME": str(home / ".hydra"),
        "HYDRA_EPISODIC_DB": str(home / ".hydra" / "episodic.db"),
        "HYDRA_CHECKPOINT_DB": str(home / ".hydra" / "checkpoints.db"),
        "HYDRA_BACKENDS": str(home / "backends.json"),
        "HYDRA_ROOT": str(ROOT),
    })
    yield base, config, env
    shutil.rmtree(base, ignore_errors=True)


def test_one_install_command_brings_the_packs_and_doctor_passes(sandbox) -> None:
    base, config, env = sandbox
    claude = shutil.which("claude")
    if claude is None:
        pytest.skip("claude CLI not on PATH")

    def run(*argv: str) -> str:
        proc = subprocess.run(
            list(argv), env=env, cwd=base, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=900,
        )
        assert proc.returncode == 0, f"{argv}\n{proc.stdout}\n{proc.stderr}"
        return proc.stdout

    run(claude, "plugin", "validate", str(ROOT))
    run(claude, "plugin", "validate", str(ROOT / "plugins" / "hydra"))
    run(claude, "plugin", "marketplace", "add", str(ROOT))
    run(claude, "plugin", "install", "hydra@hydra-local")  # the one command

    listed = {p["id"]: p for p in json.loads(run(claude, "plugin", "list", "--json"))
              if p["id"].endswith("@hydra-local")}
    # The fixed list, not the manifest's: a dropped dependency must fail here.
    packs = set(PACKS) - NOT_INSTALLABLE
    expected = {f"{n}@hydra-local" for n in {"hydra", *packs}}
    assert set(listed) == expected
    for plugin_id, record in listed.items():
        assert record["enabled"] and not record.get("errors"), (plugin_id, record)

    _assert_gateway_serves(Path(listed["hydra@hydra-local"]["installPath"]), env)

    doctor = [sys.executable, "-m", "hydra_core.cli", "--project", str(ROOT), "doctor"]
    env["PYTHONPATH"] = str(ROOT)
    out = run(*doctor)
    assert "registered by the plugin hydra@hydra-local" in out
    assert "AND by hand" not in out

    claude_json = config / ".claude.json"
    data = (json.loads(claude_json.read_text(encoding="utf-8"))
            if claude_json.is_file() else {})
    data["mcpServers"] = {"hydra_gateway": {"command": "fake"}}
    claude_json.write_text(json.dumps(data), encoding="utf-8")
    assert "AND by hand" in run(*doctor)


def _assert_gateway_serves(install_path: Path, env: dict[str, str]) -> None:
    """Start the server exactly as the installed `.mcp.json` declares it."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = json.loads((install_path / ".mcp.json").read_text(encoding="utf-8"))[
        "mcpServers"]["hydra_gateway"]
    params = StdioServerParameters(
        command=sys.executable,
        args=[a.replace("${CLAUDE_PLUGIN_ROOT}", str(install_path))
              for a in server["args"]],
        env=env,
    )

    async def names() -> set[str]:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return {t.name for t in (await session.list_tools()).tools}

    assert "gateway.health" in asyncio.run(asyncio.wait_for(names(), 120))

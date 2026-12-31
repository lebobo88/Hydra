"""Hydra#273: gateway `.mcp.json`, pinned pack dependencies, one marketplace,
and the duplicate-gateway warning.

Hermetic: no network, no `claude`, and every config read is under `tmp_path`.
The real install runs in `test_plugin_install_network.py`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hydra_core.gateway_registration import duplicate_gateway_lines
from hydra_core.plugin_coverage import unbuilt_pp_lines, uninstalled_pack_lines
from hydra_core.squad_loader import discover_squads

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "hydra"
UNPRINTABLE = "doctor must never print this"

#: plugin name -> (repository, tag, subdirectory or None)
PACKS = {
    "agentsmith": ("AgentSmith", "v0.1.0", None),
    "pp": ("pair-programmer", "v0.1.0", None),
    "xenia": ("Xenia-Support", "v1.1.0", None),
    "rlm-creative": ("RLM-Creative", "v1.0.0", None),
    "senate": ("Senate", "v1.0.0", None),
    "rlm-gaming": ("RLM-Gaming", "v0.1.0", None),
    "executive-suite": ("ExecutiveSuite", "v1.0.0", "plugins/executive-suite"),
    "marketbliss": ("MarketBliss", "v1.0.0", "plugins/marketbliss"),
}
#: Their tagged plugin.json is rejected by Claude Code 2.1.358, and one such
#: dependency fails the whole `hydra` install. Listed, not depended on.
NOT_INSTALLABLE = {"rlm-creative", "senate"}


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _entries() -> dict[str, dict]:
    plugins = _json(ROOT / ".claude-plugin" / "marketplace.json")["plugins"]
    assert len({p["name"] for p in plugins}) == len(plugins)
    return {p["name"]: p for p in plugins}


def test_marketplace_lists_hydra_and_every_pack_at_its_tag() -> None:
    entries = _entries()
    assert set(entries) == {"hydra", *PACKS}
    for name, (repo, tag, subdir) in PACKS.items():
        if subdir is None:
            expected = {"source": "github", "repo": f"lebobo88/{repo}", "ref": tag}
        else:
            # A full https URL: `owner/repo` shorthand on git-subdir cloned over
            # SSH and failed on a machine with no GitHub host key.
            expected = {
                "source": "git-subdir",
                "url": f"https://github.com/lebobo88/{repo}.git",
                "path": subdir,
                "ref": tag,
            }
        assert entries[name]["source"] == expected, name


def test_no_marketplace_source_escapes_its_root() -> None:
    for name, entry in _entries().items():
        source = entry["source"]
        if isinstance(source, str):
            assert source.startswith("./") and ".." not in source, name
            assert (ROOT / source).resolve().is_relative_to(ROOT), name
            assert (ROOT / source / ".claude-plugin" / "plugin.json").is_file()
        else:
            path = source.get("path", "")
            assert ".." not in path and not path.startswith(("/", "\\")), name


def test_hydra_depends_on_every_installable_pack() -> None:
    manifest = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    assert manifest["version"] == "0.2.0"
    dependencies = manifest["dependencies"]
    # Bare names: a `version` range resolves against `{name}--v{version}` tags,
    # which the packs do not have. The pin is the entry's `ref`.
    assert all(isinstance(d, str) for d in dependencies)
    assert sorted(dependencies) == sorted(set(PACKS) - NOT_INSTALLABLE)
    for name in dependencies:
        assert _entries()[name]["source"]["ref"] == PACKS[name][1], name


def test_packs_left_out_say_why() -> None:
    for name in NOT_INSTALLABLE:
        assert "does not install" in _entries()[name]["description"]


def test_plugin_mcp_config_registers_the_gateway_and_holds_no_credential() -> None:
    config = _json(PLUGIN / ".mcp.json")
    assert list(config["mcpServers"]) == ["hydra_gateway"]
    server = config["mcpServers"]["hydra_gateway"]
    assert set(server) == {"type", "command", "args"}  # no env, no headers
    assert server["command"] == "${HYDRA_PYTHON:-python}"
    assert server["args"] == ["${CLAUDE_PLUGIN_ROOT}/scripts/gateway_launch.py"]
    assert (PLUGIN / "scripts" / "gateway_launch.py").is_file()
    text = (PLUGIN / ".mcp.json").read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-fA-F]{32,}", text)
    assert not re.search(r"(?i)key|token|secret|password|bearer", text)
    assert not re.search(r'"(?:[A-Za-z]:[\\/]|/)', text)  # no machine paths


def _cached_copy(tmp_path: Path) -> Path:
    """The launcher as `plugin install` leaves it: away from the checkout."""
    target = tmp_path / "cache" / "hydra-local" / "hydra" / "0.2.0" / "scripts"
    target.mkdir(parents=True)
    return Path(shutil.copy(PLUGIN / "scripts" / "gateway_launch.py", target))


def _launcher_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("HYDRA_ROOT", "AIAPP_BASE")}
    env.update({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
                "HYDRA_HOME": str(tmp_path / ".hydra")}, **extra)
    return env


def test_installed_launcher_serves_the_gateway(tmp_path: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=[str(_cached_copy(tmp_path))],
        env=_launcher_env(tmp_path, HYDRA_ROOT=str(ROOT)),
        cwd=str(tmp_path),
    )

    async def tool_names() -> set[str]:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return {t.name for t in (await session.list_tools()).tools}

    names = asyncio.run(asyncio.wait_for(tool_names(), 60))
    assert "gateway.health" in names


def test_launcher_without_a_checkout_fails_loud(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(_cached_copy(tmp_path))],
        env=_launcher_env(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 127
    assert proc.stdout == ""
    assert "cannot locate the Hydra checkout" in proc.stderr
    assert "Set HYDRA_ROOT" in proc.stderr


def _fake_checkout(root: Path, launched: Path) -> None:
    """A checkout whose "gateway" only records that it was started."""
    package = root / "mcp_servers" / "hydra_gateway"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "server.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        f"open({str(launched)!r}, 'w').close()\n", encoding="utf-8")


@pytest.mark.parametrize("fallback", ["anchor", "aiapp_base"])
def test_invalid_hydra_root_never_launches_another_checkout(
    tmp_path: Path, fallback: str
) -> None:
    launched = tmp_path / "launched"
    other = tmp_path / "base" / "Hydra"
    _fake_checkout(other, launched)
    extra = {}
    if fallback == "anchor":
        script = other / "plugins" / "hydra" / "scripts" / "gateway_launch.py"
        script.parent.mkdir(parents=True)
        shutil.copy(PLUGIN / "scripts" / "gateway_launch.py", script)
    else:
        script = _cached_copy(tmp_path)
        extra["AIAPP_BASE"] = str(tmp_path / "base")

    def launch(**env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script)],
            env=_launcher_env(tmp_path, **extra, **env),
            capture_output=True, text=True, timeout=60,
        )

    wrong = tmp_path / "no-gateway-here"
    proc = launch(HYDRA_ROOT=str(wrong))
    assert proc.returncode == 2, proc.stderr
    assert "HYDRA_ROOT points at a path with no gateway" in proc.stderr
    assert str(wrong) in proc.stderr
    assert proc.stdout == ""
    assert not launched.exists()
    # Control: without HYDRA_ROOT that same checkout is what starts.
    assert launch().returncode == 0
    assert launched.exists()


# --------------------------------------------------------------------------
# Duplicate-gateway warning
# --------------------------------------------------------------------------

HAND = {"mcpServers": {"hydra_gateway": {
    "command": UNPRINTABLE, "env": {"SOME_SETTING": UNPRINTABLE}}}}


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture()
def machine(tmp_path: Path) -> tuple[Path, Path]:
    """``(home, project)`` with the plugin installed and enabled."""
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir(parents=True)
    _write(home / ".claude" / "plugins" / "installed_plugins.json", {
        "version": 2,
        "plugins": {"hydra@hydra-local": [
            {"scope": "user", "installPath": str(PLUGIN)}]},
    })
    return home, project


def _lines(home: Path, project: Path, env=None) -> str:
    return "\n".join(
        duplicate_gateway_lines(project, env=env or {}, home=home))


def test_plugin_alone_does_not_warn(machine) -> None:
    out = _lines(*machine)
    assert "WARN" not in out
    assert "registered by the plugin hydra@hydra-local" in out


@pytest.mark.parametrize("place, removal", [
    ("user", "claude mcp remove hydra_gateway -s user"),
    ("local", "claude mcp remove hydra_gateway -s local"),
    ("project", "claude mcp remove hydra_gateway -s project"),
    ("settings", "delete the mcpServers.hydra_gateway entry"),
    ("project_settings", "delete the mcpServers.hydra_gateway entry"),
])
def test_hand_registration_warns_with_removal_and_no_values(
    machine, place: str, removal: str
) -> None:
    home, project = machine
    path, data = {
        "user": (home / ".claude.json", HAND),
        "local": (home / ".claude.json", {"projects": {str(project): HAND}}),
        "project": (project / ".mcp.json", HAND),
        "settings": (home / ".claude" / "settings.json", HAND),
        "project_settings": (project / ".claude" / "settings.local.json", HAND),
    }[place]
    _write(path, data)
    out = _lines(home, project)
    assert "AND by hand" in out
    assert removal in out
    assert UNPRINTABLE not in out


def test_local_registrations_are_labelled_by_project(
    machine, tmp_path: Path
) -> None:
    home, project = machine
    other = str(tmp_path / "elsewhere")
    _write(home / ".claude.json",
           {"projects": {str(project): HAND, other: HAND}})
    local = [ln for ln in _lines(home, project).splitlines() if "local scope" in ln]
    assert len(local) == 2
    here, there = local
    assert f"THIS project: {project}" in here and "ANOTHER" not in here
    assert f"ANOTHER project: {other}" in there and f"from {other} run" in there


def test_project_scope_plugin_ignores_other_projects(
    machine, tmp_path: Path
) -> None:
    home, project = machine
    _write(home / ".claude" / "plugins" / "installed_plugins.json", {
        "plugins": {"hydra@hydra-local": [
            {"scope": "project", "installPath": str(PLUGIN),
             "projectPath": str(project)}]},
    })
    _write(home / ".claude.json",
           {"projects": {str(tmp_path / "elsewhere"): HAND}})
    assert "WARN" not in _lines(home, project)


def test_claude_config_dir_is_where_it_looks(machine, tmp_path: Path) -> None:
    home, project = machine
    config = tmp_path / "cfg"
    shutil.copytree(home / ".claude", config)
    _write(config / ".claude.json", HAND)
    out = _lines(tmp_path / "empty-home", project,
                 env={"CLAUDE_CONFIG_DIR": str(config)})
    assert "AND by hand" in out


@pytest.mark.parametrize("setup", ["disabled", "other_project", "old_plugin",
                                   "not_installed"])
def test_no_warning_unless_the_plugin_really_registers_it(
    machine, tmp_path: Path, setup: str
) -> None:
    home, project = machine
    _write(home / ".claude.json", HAND)
    installed = home / ".claude" / "plugins" / "installed_plugins.json"
    if setup == "disabled":
        _write(home / ".claude" / "settings.json",
               {"enabledPlugins": {"hydra@hydra-local": False}})
    elif setup == "not_installed":
        installed.unlink()
    else:
        record = {"scope": "user", "installPath": str(tmp_path / "no-mcp")}
        if setup == "other_project":
            record = {"scope": "project", "installPath": str(PLUGIN),
                      "projectPath": str(tmp_path / "elsewhere")}
        _write(installed, {"plugins": {"hydra@hydra-local": [record]}})
    assert "WARN" not in _lines(home, project)


def test_unparseable_file_is_named_without_its_content(machine) -> None:
    home, project = machine
    (home / ".claude.json").write_text("{" + UNPRINTABLE, encoding="utf-8")
    out = _lines(home, project)
    assert "could not parse" in out and UNPRINTABLE not in out


def test_doctor_prints_the_duplicate_warning(machine) -> None:
    home, _project = machine
    _write(home / ".claude.json", HAND)
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    env.pop("CLAUDE_CONFIG_DIR", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hydra_core.cli", "--project", str(ROOT), "doctor"],
        cwd=ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=300,
    )
    assert "AND by hand" in proc.stdout, proc.stdout + proc.stderr
    assert "claude mcp remove hydra_gateway -s user" in proc.stdout
    assert UNPRINTABLE not in proc.stdout + proc.stderr
    for issue in ("lebobo88/RLM-Creative#25", "lebobo88/Senate#17"):
        assert issue in proc.stdout


# --------------------------------------------------------------------------
# Install gaps
# --------------------------------------------------------------------------


def test_every_routed_pack_left_out_is_reported() -> None:
    lines = uninstalled_pack_lines(discover_squads(ROOT))
    assert len(lines) == 2, lines
    creative, legal = lines
    assert "rlm-creative (squad garland)" in creative
    assert "v1.0.0 plugin.json fails to load (lebobo88/RLM-Creative#25)" in creative
    assert "senate (squad legal-compliance)" in legal
    assert "v1.0.0 plugin.json fails to load (lebobo88/Senate#17)" in legal


def test_a_dropped_dependency_is_reported_and_description_admits_gaps(
    tmp_path: Path,
) -> None:
    manifest = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    for name in NOT_INSTALLABLE:
        assert name in manifest["description"]
    assert "does not install" in manifest["description"]
    manifest["dependencies"].remove("pp")
    _write(tmp_path / "plugin.json", manifest)
    lines = uninstalled_pack_lines(discover_squads(ROOT), tmp_path / "plugin.json")
    assert any("pack pp (squad engineering)" in line for line in lines), lines


@pytest.mark.parametrize("built", [False, True])
def test_unbuilt_pp_daemon_is_reported(machine, tmp_path: Path, built: bool) -> None:
    home, project = machine
    install = tmp_path / "pp"
    (install / "daemon").mkdir(parents=True)
    if built:
        (install / "daemon" / "dist").mkdir()
        (install / "daemon" / "dist" / "index.js").write_text("", encoding="utf-8")
    _write(home / ".claude" / "plugins" / "installed_plugins.json", {
        "plugins": {"pp@hydra-local": [
            {"scope": "user", "installPath": str(install)}]},
    })
    out = "\n".join(unbuilt_pp_lines(project, env={}, home=home))
    assert ("lebobo88/pair-programmer#119" in out) is not built

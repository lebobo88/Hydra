"""W3.3 (Hydra#96) -- the bare ``hydra`` launcher in ``plugins/hydra/bin``.

The launcher resolves the checkout without ``CLAUDE_PLUGIN_ROOT`` (HYDRA_ROOT,
then the ``../../..`` script anchor, then ``$AIAPP_BASE/Hydra``) and runs
``hydra_core.cli``. Hermetic: no daemon, no network. The one live probe is
marked ``live_daemon`` and excluded by default.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "plugins" / "hydra" / "bin"
BASH_LAUNCHER = BIN / "hydra"
CMD_LAUNCHER = BIN / "hydra.cmd"
HOOK = REPO / "plugins" / "hydra" / "hooks" / "hydra-block-bash-writes.ps1"

_BASH = shutil.which("bash")
_PWSH = shutil.which("pwsh") or shutil.which("powershell")

_needs_bash = pytest.mark.skipif(_BASH is None, reason="bash not on PATH")
_needs_nt = pytest.mark.skipif(os.name != "nt", reason="cmd launcher is Windows-only")
_needs_pwsh = pytest.mark.skipif(_PWSH is None, reason="pwsh/powershell not on PATH")


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("HYDRA_ROOT", "AIAPP_BASE", "HYDRA_PYTHON", "CLAUDE_PLUGIN_ROOT")}
    env.update(extra)
    return env


def _run_bash(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run([_BASH, str(BASH_LAUNCHER), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def _run_cmd(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["cmd", "/c", str(CMD_LAUNCHER), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def _assert_root_discovered(res: subprocess.CompletedProcess) -> None:
    assert res.returncode == 0, "launcher root discovery failed (exit != 0)"
    out = res.stdout.strip()
    assert Path(out).resolve() == REPO.resolve(), "launcher root is not the repo root"
    assert (Path(out) / "hydra_core" / "cli.py").exists(), "launcher root lacks hydra_core/cli.py"
    assert Path(out).name != "plugins", "launcher anchor stopped at plugins/"


@_needs_bash
def test_launcher_discovers_root_without_env(tmp_path: Path) -> None:
    res = _run_bash(["--launcher-root"], tmp_path, _clean_env())
    _assert_root_discovered(res)


@_needs_nt
def test_cmd_launcher_discovers_root_without_env(tmp_path: Path) -> None:
    res = _run_cmd(["--launcher-root"], tmp_path, _clean_env())
    _assert_root_discovered(res)


@_needs_bash
def test_bash_launcher_help(tmp_path: Path) -> None:
    res = _run_bash(["tool", "--help"], tmp_path, _clean_env())
    assert res.returncode == 0, res.stderr
    for word in ("list", "describe", "call"):
        assert word in res.stdout


@_needs_nt
def test_cmd_launcher_help(tmp_path: Path) -> None:
    res = _run_cmd(["tool", "--help"], tmp_path, _clean_env())
    assert res.returncode == 0, res.stderr
    for word in ("list", "describe", "call"):
        assert word in res.stdout


def test_launcher_files_are_lf_and_executable() -> None:
    data = BASH_LAUNCHER.read_bytes()
    assert data.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r" not in data
    attrs = (BIN / ".gitattributes").read_text(encoding="utf-8")
    assert "hydra text eol=lf" in attrs


def test_launcher_never_reads_plugin_root() -> None:
    for f in (BASH_LAUNCHER, CMD_LAUNCHER):
        assert "CLAUDE_PLUGIN_ROOT" not in f.read_text(encoding="utf-8"), f.name


@_needs_bash
def test_launcher_unresolvable_root(tmp_path: Path) -> None:
    # Copy the launcher outside any checkout so the ../../.. anchor misses too.
    d = tmp_path / "a" / "b" / "c"
    d.mkdir(parents=True)
    script = d / "hydra"
    script.write_bytes(BASH_LAUNCHER.read_bytes())
    secret = "SECRET-ARGV-TOKEN-12345"
    res = subprocess.run([_BASH, str(script), secret, "tool"], cwd=tmp_path,
                         env=_clean_env(HYDRA_ROOT=str(tmp_path / "nope")),
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 127
    assert "cannot locate the Hydra checkout; set HYDRA_ROOT" in res.stderr
    assert secret not in res.stdout + res.stderr


@_needs_pwsh
def test_bash_writes_hook_allows_tool_call(tmp_path: Path) -> None:
    payload = {"tool_name": "Bash", "cwd": str(tmp_path),
               "tool_input": {"command": "hydra tool call hydra_control hydra.squad.list '{}'"}}
    env = dict(os.environ)
    env["HYDRA_ENFORCE_ROUTING"] = "1"
    env["CLAUDE_PROJECT_DIR"] = str(REPO)
    env.pop("HYDRA_PP_STAGE_ACTIVE", None)
    res = subprocess.run([_PWSH, "-NoProfile", "-File", str(HOOK)], input=json.dumps(payload),
                         capture_output=True, text=True, env=env, timeout=120)
    assert res.returncode == 0, f"hook blocked `hydra tool call`: {res.stderr}"


@pytest.mark.live_daemon
@_needs_bash
def test_live_bare_hydra_on_bash_path() -> None:
    msg = "bin/ not on Bash PATH: revision gate, return to operator"
    found = subprocess.run([_BASH, "-c", "command -v hydra"], capture_output=True,
                           text=True, timeout=60)
    assert found.returncode == 0 and found.stdout.strip(), msg
    root = subprocess.run([_BASH, "-c", "hydra --launcher-root"], capture_output=True,
                          text=True, timeout=120)
    assert root.returncode == 0, msg
    launcher_root = root.stdout.strip()

    def _norm(p: str) -> str:
        if shutil.which("cygpath"):
            p = subprocess.run(["cygpath", "-m", p], capture_output=True, text=True).stdout.strip()
        return os.path.normcase(os.path.normpath(p))

    expected = Path(launcher_root) / "plugins" / "hydra" / "bin" / "hydra"
    assert _norm(found.stdout.strip()) == _norm(str(expected)), msg
    assert (Path(launcher_root) / "hydra_core" / "cli.py").exists(), msg

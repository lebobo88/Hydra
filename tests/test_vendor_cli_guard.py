"""The suite-wide guard against real vendor CLIs (Hydra#246).

Every program started here is a recording fake in ``tmp_path``. Bare names are
resolved through a ``PATH`` that puts the fake first.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hydra_core import vendor_guard
from hydra_core.proc import popen_detached, run_text

ROOT = Path(__file__).resolve().parents[1]
CLIS = ("claude", "codex", "agy")
# Windows CreateProcess only appends ".exe" itself, so a batch fake needs its
# extension spelled out. The guard matches on the stem either way.
EXT = ".cmd" if os.name == "nt" else ""


@pytest.fixture
def fakes(tmp_path, monkeypatch) -> Path:
    """Put recording fakes first on PATH; return the call log."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name in CLIS:
        fake = bindir / f"{name}{EXT}"
        if os.name == "nt":
            fake.write_text(f'@echo {name}>>"{log}"\r\n', encoding="ascii")
        else:
            fake.write_text(f'#!/bin/sh\necho {name} >>"{log}"\n', encoding="ascii")
            fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def _child(code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return run_text([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                    capture_output=True, timeout=60)


@pytest.mark.parametrize("name", CLIS)
def test_blocks_and_records_a_vendor_cli(fakes, name):
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        run_text([f"{name}{EXT}", "-p", "hi"], capture_output=True)
    attempts = vendor_guard.drain()
    assert len(attempts) == 1 and name in attempts[0]
    assert not fakes.exists()


def test_blocks_shell_and_detached_starts(fakes):
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        subprocess.run("echo x && codex --version", shell=True)
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        popen_detached([f"agy{EXT}"])
    assert len(vendor_guard.drain()) == 2
    assert not fakes.exists()


def test_stays_armed_when_a_test_deletes_the_variable(fakes, monkeypatch):
    monkeypatch.delenv(vendor_guard.ENABLE_ENV)
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        run_text([f"claude{EXT}"])
    assert vendor_guard.drain()


def test_allows_a_fake_named_by_its_temp_path(fakes):
    run_text([str(fakes.parent / "bin" / f"claude{EXT}")], check=True,
             capture_output=True)
    assert fakes.read_text().split() == ["claude"]


def test_blocks_in_a_child_process_and_reports_it(fakes):
    res = _child(
        "from hydra_core.proc import run_text\n"
        f"try: run_text(['claude{EXT}'])\n"
        "except Exception as e: print(type(e).__name__)\n",
        dict(os.environ),
    )
    assert res.stdout.strip() == "VendorCLIBlocked", res.stderr
    attempts = vendor_guard.drain()
    assert len(attempts) == 1 and attempts[0].startswith("[child process ")
    assert not fakes.exists()


def test_nothing_is_blocked_with_the_variable_unset(fakes):
    env = dict(os.environ)
    env.pop(vendor_guard.ENABLE_ENV)
    calls = "".join(f"run_text(['{n}{EXT}'], check=True)\n" for n in CLIS)
    res = _child("from hydra_core.proc import run_text\n" + calls, env)
    assert res.returncode == 0, res.stderr
    assert fakes.read_text().split() == list(CLIS)


def test_swallowed_attempts_fail_the_test_and_live_daemon_opts_out(fakes, tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    live_daemon: opt out\n", encoding="utf-8")
    (nested / "test_nested.py").write_text(
        "import pytest\n"
        "from hydra_core.proc import run_text\n\n"
        "def test_swallowed():\n"
        "    try:\n"
        f"        run_text(['claude{EXT}'])\n"
        "    except Exception:\n"
        "        pass\n\n"
        "@pytest.mark.live_daemon\n"
        "def test_opted_out():\n"
        f"    run_text(['codex{EXT}'], check=True)\n",
        encoding="utf-8",
    )
    home = tmp_path / "nested-home"
    home.mkdir()
    env = dict(os.environ, HYDRA_HOME=str(home),
               PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "tests")]))
    res = run_text(
        [sys.executable, "-m", "pytest", "-p", "_vendor_guard_plugin",
         "-p", "no:cacheprovider", "-q", "--basetemp", str(nested / "bt"),
         "test_nested.py"],
        cwd=str(nested), env=env, capture_output=True, timeout=120,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    # Both bodies pass; the swallowed attempt errors at teardown.
    assert "2 passed, 1 error" in res.stdout, res.stdout
    assert "ERROR test_nested.py::test_swallowed" in res.stdout, res.stdout
    assert fakes.read_text().split() == ["codex"]
    # The nested run is a child of this one, so its record reaches us too.
    assert len(vendor_guard.drain()) == 1

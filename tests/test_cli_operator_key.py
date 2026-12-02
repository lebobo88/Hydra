"""W3.4 step 3 (Hydra#97): cli.py consumes the operator key through the
capability layer (key file first, deprecated env second) and ships the
operator-run ``hydra operator-key`` subcommand.

Hermetic: every key is ``secrets.token_hex`` under a throwaway HYDRA_HOME.
The real ``~/.hydra`` is never read or written.
"""
from __future__ import annotations

import ast
import argparse
import os
import secrets
import stat
from pathlib import Path

import pytest

from hydra_core import cli
from hydra_core.auth import capability as cap

CLI_SRC = Path(cli.__file__).read_text(encoding="utf-8")


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "hydra-home"
    h.mkdir()
    monkeypatch.setenv("HYDRA_HOME", str(h))
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)
    monkeypatch.delenv("HYDRA_OPERATOR_KEY_ID", raising=False)
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "alice")
    cap._reset_env_deprecation_warning()
    return h


def _write_key(home: Path) -> str:
    key = secrets.token_hex(32)
    cap.write_operator_key_file(cap.operator_key_path(), key.encode("ascii"))
    return key


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(operator=None, **kw)


def test_gate_only_precheck_accepts_file_key(home):
    # Neither source: refused.
    res = cli._precheck_operator_identity_gate_only(_args())
    assert res is not None and res["error"] == "operator_identity_required"
    # File key only (no env): accepted.
    _write_key(home)
    assert "HYDRA_OPERATOR_KEY" not in os.environ
    assert cli._precheck_operator_identity_gate_only(_args()) is None


def test_force_degraded_path_degrades_with_file_key(home, monkeypatch):
    _write_key(home)
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "unknown")
    pending = {"capability": "hitl_approve", "gate_node": "approval"}
    patch_, operator, refusal = cli._resolve_operator_capability_for_resume(
        _args(), "wf-1", "approve", pending, gate_only=False,
    )
    assert refusal is None
    assert operator == "unknown"
    assert patch_ is not None and patch_["sig"]["degraded"] is True
    # The key file was not disturbed by the degraded path.
    assert cap.operator_key_configured()


def test_env_only_resume_mint_unchanged(home, monkeypatch):
    """The live setup: only HYDRA_OPERATOR_KEY in env, no key file."""
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", secrets.token_hex(32))
    assert not cap.operator_key_path().exists()
    pending = {"capability": "hitl_approve", "gate_node": "approval"}
    patch_, _op, refusal = cli._resolve_operator_capability_for_resume(
        _args(), "wf-2", "approve", pending, gate_only=True,
    )
    assert refusal is None
    assert patch_ is not None and not patch_["sig"].get("degraded")
    res = cap.verify_operator_capability(
        patch_, expected_capability="hitl_approve", expected_workflow_id="wf-2",
        expected_resource_id="wf-2",
    )
    assert res["valid"] is True
    # The env var is still present afterwards (no pop/restore side effect).
    assert os.environ.get("HYDRA_OPERATOR_KEY")


def test_operator_key_init_generate_and_from_env(home, monkeypatch, capsys):
    path = cap.operator_key_path()
    assert cli.main(["operator-key", "init", "--generate"]) == 0
    assert path.exists()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    written = path.read_text(encoding="utf-8")
    out = capsys.readouterr()
    assert written not in out.out + out.err
    assert str(path) in out.out and "key_id=" in out.out
    assert str(len(written)) not in out.out.replace(str(path), "")

    # A second init refuses, non-zero, without modifying the file.
    before = path.read_bytes()
    assert cli.main(["operator-key", "init", "--generate"]) != 0
    env_key = secrets.token_hex(32)
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", env_key)
    assert cli.main(["operator-key", "init", "--from-env"]) != 0
    assert path.read_bytes() == before
    out = capsys.readouterr()
    assert env_key not in out.out + out.err and written not in out.out + out.err

    # --from-env on a fresh home copies the env key without printing it.
    path.unlink()
    assert cli.main(["operator-key", "init", "--from-env"]) == 0
    assert path.read_text(encoding="utf-8") == env_key
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    out = capsys.readouterr()
    assert env_key not in out.out + out.err
    assert not (home / "backends.json").exists()


def test_operator_key_status_sources(home, monkeypatch, capsys):
    assert cli.main(["operator-key", "status"]) == 0
    assert "none" in capsys.readouterr().out
    env_key = secrets.token_hex(32)
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", env_key)
    assert cli.main(["operator-key", "status"]) == 0
    out = capsys.readouterr().out
    assert "env (deprecated)" in out and env_key not in out
    file_key = _write_key(home)
    assert cli.main(["operator-key", "status"]) == 0
    out = capsys.readouterr().out
    assert "key_file" in out and file_key not in out and env_key not in out


def test_doctor_reports_key_file_source(home, tmp_path, capsys, monkeypatch):
    from test_ra1_ra9_fixes import _run_doctor_wsauth

    key = _write_key(home)
    rc, out = _run_doctor_wsauth(tmp_path, capsys, monkeypatch)
    wsauth = [ln for ln in out.splitlines() if "WS-AUTH" in ln]
    assert any("source=key_file" in ln for ln in wsauth), wsauth
    assert key not in out


def test_from_env_without_env_writes_nothing(home, capsys):
    assert cli.main(["operator-key", "init", "--from-env"]) != 0
    assert not cap.operator_key_path().exists()


def _operator_key_env_offenders(src: str) -> list[int]:
    """Line numbers of any os.environ get/pop/setdefault/[] whose key is the
    "HYDRA_OPERATOR_KEY" constant or an `_ENV_KEY` name/attribute, plus any
    bare Name/Attribute `_ENV_KEY` reference."""
    tree = ast.parse(src)
    offenders: set[int] = set()

    def _is_environ(node: ast.AST) -> bool:
        return isinstance(node, ast.Attribute) and node.attr == "environ"

    def _is_key_ref(node: ast.AST | None) -> bool:
        if isinstance(node, ast.Constant):
            return node.value == "HYDRA_OPERATOR_KEY"
        if isinstance(node, ast.Attribute):
            return node.attr == "_ENV_KEY"
        if isinstance(node, ast.Name):
            return node.id == "_ENV_KEY"
        return False

    for node in ast.walk(tree):
        key = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"get", "pop", "setdefault"} and _is_environ(
                node.func.value
            ):
                if node.args:
                    key = node.args[0]
        elif isinstance(node, ast.Subscript) and _is_environ(node.value):
            key = node.slice
        if _is_key_ref(key):
            offenders.add(node.lineno)
        # Bonus: any reference to the env-name constant at all.
        if isinstance(node, (ast.Attribute, ast.Name)) and _is_key_ref(node):
            offenders.add(node.lineno)
    return sorted(offenders)


def test_cli_has_no_env_access_of_operator_key():
    """cli.py never touches the operator-key env var, by literal or via the
    capability module's `_ENV_KEY` constant (doctor's backends.json probe is a
    dict .get on a parsed spec, not os.environ)."""
    assert _operator_key_env_offenders(CLI_SRC) == []


def test_env_key_scan_catches_indirect_access():
    bad = (
        "import os\n"
        "x = os.environ.get(_cap._ENV_KEY, '')\n"
        "y = os.environ['HYDRA_OPERATOR_KEY']\n"
        "z = os.environ.pop(_ENV_KEY)\n"
    )
    assert _operator_key_env_offenders(bad) == [2, 3, 4]


@pytest.mark.parametrize("make", [
    lambda: secrets.token_hex(32),
    lambda: "not-hex é passphrase " + secrets.token_hex(8),
])
def test_from_env_preserves_key_bytes(home, monkeypatch, make):
    env_key = make()
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", env_key)
    expected, _ = cap._load_operator_key()
    pending = {"capability": "hitl_approve", "gate_node": "approval"}
    patch_, _op, refusal = cli._resolve_operator_capability_for_resume(
        _args(), "wf-fe", "approve", pending, gate_only=True,
    )
    assert refusal is None and not patch_["sig"].get("degraded")
    assert not cap.operator_key_path().exists()

    assert cli.main(["operator-key", "init", "--from-env"]) == 0
    monkeypatch.delenv("HYDRA_OPERATOR_KEY")
    got, _ = cap._load_operator_key()
    assert got == expected
    res = cap.verify_operator_capability(
        patch_, expected_capability="hitl_approve", expected_workflow_id="wf-fe",
        expected_resource_id="wf-fe",
    )
    assert res["valid"] is True


def test_from_env_2048_byte_key_boundary_succeeds(home, monkeypatch, capsys):
    env_key = secrets.token_hex(2048)
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", env_key)
    assert cli.main(["operator-key", "init", "--from-env"]) == 0
    path = cap.operator_key_path()
    assert path.stat().st_size == 4096 == cap._MAX_KEY_FILE_BYTES
    out = capsys.readouterr()
    assert env_key not in out.out + out.err
    monkeypatch.delenv("HYDRA_OPERATOR_KEY")
    pending = {"capability": "hitl_approve", "gate_node": "approval"}
    patch_, _op, refusal = cli._resolve_operator_capability_for_resume(
        _args(), "wf-big", "approve", pending, gate_only=True,
    )
    assert refusal is None and not patch_["sig"].get("degraded")
    res = cap.verify_operator_capability(
        patch_, expected_capability="hitl_approve", expected_workflow_id="wf-big",
        expected_resource_id="wf-big",
    )
    assert res["valid"] is True


def test_from_env_2049_byte_key_refused(home, monkeypatch, capsys):
    env_key = secrets.token_hex(2049)
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", env_key)
    assert cli.main(["operator-key", "init", "--from-env"]) != 0
    assert not cap.operator_key_path().exists()
    assert not cap.operator_key_path().parent.exists()
    out = capsys.readouterr()
    text = out.out + out.err
    assert env_key not in text
    assert "2049" not in text and "4098" not in text
    assert "4096" in out.err


def test_generate_path_uses_shared_size_check(home, monkeypatch, capsys):
    calls: list[int] = []
    real = cli._operator_key_material_fits

    def spy(material: bytes) -> bool:
        calls.append(len(material))
        return real(material)

    monkeypatch.setattr(cli, "_operator_key_material_fits", spy)
    assert cli.main(["operator-key", "init", "--generate"]) == 0
    assert calls == [64]
    # A failing check on --generate refuses and writes nothing.
    cap.operator_key_path().unlink()
    monkeypatch.setattr(cli, "_operator_key_material_fits", lambda m: False)
    assert cli.main(["operator-key", "init", "--generate"]) != 0
    assert not cap.operator_key_path().exists()

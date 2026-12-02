"""W3.4 (Hydra#97): operator key source -- key file first, env fallback."""
from __future__ import annotations

import logging
import os
import secrets

import pytest

from hydra_core.auth import capability as cap

WF = "wf-key-source"
PENDING = {"capability": "approval", "resource_id": "res-1"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    # Throwaway HYDRA_HOME (a child of the hermetic redirect's lineage; never
    # the operator's real ~/.hydra) so a key file never persists across runs.
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)
    monkeypatch.delenv("HYDRA_OPERATOR_KEY_ID", raising=False)
    monkeypatch.delenv("HYDRA_OPERATOR_KEY_FILE", raising=False)
    cap._reset_env_deprecation_warning()
    yield
    cap._reset_env_deprecation_warning()


def _mint(**kw):
    return cap.mint_for_approval(
        workflow_id=WF, pending_hitl=PENDING, operator="alice", **kw
    )


def _verify(tok):
    return cap.verify_operator_capability(
        tok,
        expected_capability="approval",
        expected_workflow_id=WF,
        expected_resource_id="res-1",
    )


def _write_file_key() -> str:
    key = secrets.token_hex(32)
    cap.write_operator_key_file(cap.operator_key_path(), key.encode())
    return key


def test_file_key_mints_and_verifies():
    _write_file_key()
    assert "HYDRA_OPERATOR_KEY" not in os.environ
    tok = _mint()
    assert not tok["sig"].get("degraded")
    assert tok["sig"]["value"]
    assert _verify(tok)["valid"] is True
    assert cap.operator_key_configured() is True


def test_env_only_key_still_mints_and_verifies_and_warns(monkeypatch, caplog):
    key = secrets.token_hex(32)
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", key)
    assert not cap.operator_key_path().exists()
    with caplog.at_level(logging.WARNING, logger=cap.__name__):
        tok = _mint()
        assert _verify(tok)["valid"] is True
        _mint()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert key not in text
    # The path (random tmp dir) may contain digits; check the length token
    # only in the message with the path removed.
    assert str(len(key)) not in text.replace(str(cap.operator_key_path()), "")
    assert "HYDRA_OPERATOR_KEY" in text


def test_file_wins_over_env(monkeypatch):
    _write_file_key()
    tok_file = _mint()
    other = secrets.token_hex(32)
    # Token signed with a different env-only key, minted with no key file.
    other_home = cap.operator_key_path().parent.parent / "other"
    monkeypatch.setenv("HYDRA_HOME", str(other_home))
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", other)
    tok_env = _mint()
    assert not tok_env["sig"].get("degraded")
    # Back to the file home: env key present, file must win.
    monkeypatch.setenv("HYDRA_HOME", str(other_home.parent))
    assert _verify(tok_file)["valid"] is True
    assert _verify(tok_env)["valid"] is False


def test_insecure_file_fails_closed(monkeypatch, tmp_path):
    path = cap.operator_key_path()
    if os.name == "nt":
        target = tmp_path / "real.key"
        target.write_text(secrets.token_hex(32))
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(target, path)
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks on this Windows host")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32))
        os.chmod(path, 0o644)
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", secrets.token_hex(32))
    tok = _mint()
    assert tok["sig"]["degraded"] is True
    assert tok["sig"]["value"] is None
    assert _verify(tok)["valid"] is False
    assert cap.operator_key_configured() is False


def test_no_key_file_override_env(monkeypatch, tmp_path):
    before = cap.operator_key_path()
    monkeypatch.setenv("HYDRA_OPERATOR_KEY_FILE", str(tmp_path / "elsewhere.key"))
    assert cap.operator_key_path() == before
    assert before == tmp_path / "keys" / "operator.key"


def test_force_degraded_ignores_file_and_env(monkeypatch):
    _write_file_key()
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", secrets.token_hex(32))

    def _boom():
        raise AssertionError("key loading must be bypassed under force_degraded")

    monkeypatch.setattr(cap, "_load_operator_key", _boom)
    tok = _mint(force_degraded=True)
    assert tok["sig"]["degraded"] is True
    assert tok["sig"]["value"] is None
    assert _verify(tok)["valid"] is False
    raw = cap.mint_capability(
        {"v": 1, "actor_id": "a", "actor_kind": "human", "capability": "c"},
        force_degraded=True,
    )
    assert raw["sig"]["degraded"] is True
    assert raw["sig"]["value"] is None


def test_swapped_file_after_check_fails_closed(monkeypatch):
    _write_file_key()
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", secrets.token_hex(32))
    real_lstat = os.lstat
    path = str(cap.operator_key_path())

    class _Fake:
        def __init__(self, st):
            self._st = st
            self.st_ino = st.st_ino + 1

        def __getattr__(self, name):
            return getattr(self._st, name)

    def _lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        return _Fake(st) if str(p) == path else st

    monkeypatch.setattr(cap.os, "lstat", _lstat)
    tok = _mint()
    assert tok["sig"]["degraded"] is True
    assert _verify(tok)["valid"] is False
    assert cap.operator_key_configured() is False


@pytest.mark.skipif(
    os.name == "nt" or not hasattr(os, "mkfifo"),
    reason="POSIX-only: requires os.mkfifo",
)
def test_fifo_key_path_fails_closed_promptly(monkeypatch):
    import threading

    monkeypatch.setenv("HYDRA_OPERATOR_KEY", secrets.token_hex(32))
    path = cap.operator_key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path, 0o600)
    out: dict = {}

    def _run():
        out["tok"] = _mint()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "open() on a FIFO key path blocked"
    tok = out["tok"]
    assert tok["sig"]["degraded"] is True  # no env fallback
    assert tok["sig"]["value"] is None
    assert _verify(tok)["valid"] is False


def test_scrub_and_child_env(monkeypatch):
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", secrets.token_hex(32))
    monkeypatch.setenv("HYDRA_OPERATOR_KEY_ID", "kid")
    monkeypatch.setenv("HYDRA_KEEP_ME", "1")
    scrubbed = cap.scrub_operator_key(os.environ)
    assert "HYDRA_OPERATOR_KEY" not in scrubbed
    assert "HYDRA_OPERATOR_KEY_ID" not in scrubbed
    assert scrubbed["HYDRA_KEEP_ME"] == "1"
    assert "HYDRA_OPERATOR_KEY" in os.environ  # input untouched
    assert "HYDRA_OPERATOR_KEY" not in cap.child_env()
    kept = cap.child_env(needs_operator_key=True)
    assert "HYDRA_OPERATOR_KEY" in kept
    assert "HYDRA_OPERATOR_KEY" not in cap.child_env({"HYDRA_OPERATOR_KEY": "x"})


def test_write_operator_key_file_refuses_overwrite():
    path = cap.operator_key_path()
    first = secrets.token_hex(32).encode()
    second = secrets.token_hex(32).encode()
    cap.write_operator_key_file(path, first)
    with pytest.raises(FileExistsError):
        cap.write_operator_key_file(path, second)
    assert path.read_bytes() == first

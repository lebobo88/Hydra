"""W3.2 step 5 (Hydra#95): hermetic adversarial end-to-end tests.

Where both components are involved, ``hydra_hook.main`` (loaded by path) runs
with an explicit environ and tmp key, and its stdout ``updatedInput`` (minus the
``mcp__hydra_gateway__`` prefix on the tool name) is fed to the gateway's REAL
registered ``call_tool`` closure, sharing only the tmp key path. No real
~/.hydra key, daemon or network is used.
"""
from __future__ import annotations

import importlib.util
import json
import os
import secrets
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hydra_core import gateway_identity as gi
from hydra_core import gateway_runtime as gr
from hydra_core import tool_names
from tests.test_gateway_identity_audit import Harness

REPO = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO / "plugins" / "hydra" / "hooks" / "hydra_hook.py"
HOOKS_JSON = REPO / "plugins" / "hydra" / "hooks" / "hooks.json"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "hook_payloads"
DENIED = "gateway.identity_denied"
PREFIX = "mcp__hydra_gateway__"
SUB_TYPE = "rlm-creative:calliope"
FORGED_CTX = {"caller": "orchestrator", "sig": "f" * 64}


def _load_hook():
    spec = importlib.util.spec_from_file_location("hydra_hook_e2e_under_test", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load_hook()


def fixture(name):
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


class Rig:
    """Harness + hook wired through one tmp key path."""

    def __init__(self, monkeypatch, tmp_path, *, mode="enforce"):
        self.h = Harness(monkeypatch, tmp_path, mode=mode)
        self.mode = mode
        self.hook_env = {
            "CLAUDE_PROJECT_DIR": str(self.h.ticket_root),
            gi.PATH_ENV_NAME: str(self.h.key_file),
            gi.IDENTITY_MODE_ENV: mode,
        }
        self.h.packs["garland"] = SimpleNamespace(
            name="garland", entrypoint="mcp", tools=())

    def run_hook(self, capsys, fixture_name, name, args, env=None):
        """Returns ``(rc, stdout_text, call_args)``; ``call_args`` is the
        hook's updatedInput, or the original tool_input if it printed nothing."""
        payload = fixture(fixture_name)
        payload["tool_name"] = PREFIX + name
        payload["tool_input"] = dict(args)
        capsys.readouterr()
        rc = hook.main(["hydra_hook.py", "pre"], json.dumps(payload),
                       env if env is not None else self.hook_env)
        out = capsys.readouterr().out
        call_args = (json.loads(out)["hookSpecificOutput"]["updatedInput"]
                     if out.strip() else dict(args))
        return rc, out, call_args

    def through(self, capsys, fixture_name, name, args, env=None):
        rc, out, call_args = self.run_hook(capsys, fixture_name, name, args, env)
        assert rc == 0, out
        return self.h.invoke(name, call_args)

    def backend_calls(self):
        return len(self.h.pool.calls)


def _err(out):
    assert out.get("ok") is False, out
    return out["error"]


def _forged_stamp(h, name, args, *, sig="a" * 64):
    stamp = {"v": 1, "caller": "orchestrator", "ticket_id": None,
             "agent_type": None, "agent_id": None, "child_session": False,
             "tool": PREFIX + name, "args_sha256": gi.args_digest(args),
             "iat": int(time.time()), "nonce": secrets.token_hex(16)}
    if sig is not None:
        stamp["sig"] = sig
    return stamp


# --------------------------------------------------------------------------- #
# forged / wrong key                                                          #
# --------------------------------------------------------------------------- #

def test_hook_absent_forged_orchestrator_denied(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route("catalogued")
    out = h.invoke(name, dict(args, _hydra_ctx=_forged_stamp(h, name, args)))
    err = _err(out)
    assert err["code"] == DENIED and err["reason"] == "bad_signature"
    out = h.invoke(name, dict(args, _hydra_ctx=_forged_stamp(h, name, args, sig=None)))
    err = _err(out)
    assert err["code"] == DENIED and err["reason"] == "malformed_stamp"
    assert h.pool.calls == []


def test_wrong_key_denied(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path)
    key_a = tmp_path / "key-a" / "gateway_identity.key"
    env_a = dict(rig.hook_env, **{gi.PATH_ENV_NAME: str(key_a)})
    name, args = rig.h.route("catalogued")
    out = rig.through(capsys, "main_session_hydra_agent", name, args, env_a)
    assert key_a.exists()
    assert rig.h.key != key_a.read_bytes()
    err = _err(out)
    assert err["code"] == DENIED and err["reason"] == "bad_signature"
    assert rig.backend_calls() == 0


# --------------------------------------------------------------------------- #
# replay variants                                                             #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("variant", [
    "tool_mismatch", "args_mismatch", "child_flipped", "stale", "replayed"])
def test_replay_variants_denied(monkeypatch, tmp_path, capsys, variant):
    rig = Rig(monkeypatch, tmp_path)
    h = rig.h
    name, args = h.route("catalogued")
    _rc, _out, call_args = rig.run_hook(capsys, "main_session_hydra_agent", name, args)
    assert call_args["_hydra_ctx"]["caller"] == "orchestrator"
    if variant == "tool_mismatch":
        other = f"{h.cat_server}__{h.shed._catalog[h.cat_server][1].name}"
        out = h.invoke(other, call_args)
        reason = "tool_mismatch"
    elif variant == "args_mismatch":
        out = h.invoke(name, dict(call_args, zz_extra=999))
        reason = "args_mismatch"
    elif variant == "child_flipped":
        stamp = dict(call_args["_hydra_ctx"])
        stamp["child_session"] = not stamp["child_session"]
        out = h.invoke(name, dict(call_args, _hydra_ctx=stamp))
        reason = "bad_signature"
    elif variant == "stale":
        import mcp_servers.hydra_gateway.server as gw
        monkeypatch.setattr(gw, "_IDENTITY_VERIFIER", gi.StampVerifier(
            lambda: gi.load_key(h.key_file),
            clock=lambda: time.time() + 121, environ=os.environ))
        out = h.invoke(name, call_args)
        reason = "stale"
    else:
        first = h.invoke(name, dict(call_args))
        assert first.get("ok") is True
        assert h.pool.calls and len(h.pool.calls) == 1
        out = h.invoke(name, dict(call_args))
        reason = "replayed"
        err = _err(out)
        assert err["code"] == DENIED and err["reason"] == reason
        assert len(h.pool.calls) == 1
        return
    err = _err(out)
    assert err["code"] == DENIED and err["reason"] == reason
    assert h.pool.calls == []


# --------------------------------------------------------------------------- #
# hook failure / hooks.json                                                   #
# --------------------------------------------------------------------------- #

def test_hook_internal_exception_exit_2(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path)
    name, args = rig.h.route("catalogued")

    def boom(*a, **k):
        raise RuntimeError("sign failed")
    monkeypatch.setattr(hook, "_sign", boom)
    rc, out, _ = rig.run_hook(capsys, "main_session_hydra_agent", name, args)
    assert rc == 2
    assert out == ""


def test_hooks_json_gateway_entry_onfailure_block():
    groups = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    matcher = "^" + tool_names.GATEWAY_PREFIX_FRAGMENT + ".+$"
    entries = [g for g in groups if g.get("matcher") == matcher]
    assert len(entries) == 1
    assert [x["onFailure"] for x in entries[0]["hooks"]] == ["block"]


# --------------------------------------------------------------------------- #
# the orchestrator is never denied                                            #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("mode", ["off", "audit", "enforce"])
@pytest.mark.parametrize("route", [
    "catalogued", "fallback", "undeclared", "search", "discover"])
def test_main_session_hydra_agent_never_denied(monkeypatch, tmp_path, capsys, mode, route):
    rig = Rig(monkeypatch, tmp_path, mode=mode)
    h = rig.h
    if route == "undeclared":
        name = f"{h.cat_server}__{h.shed._catalog[h.cat_server][1].name}"
        declared = {t.split(".", 1)[1] for p in h.packs.values() for t in p.tools}
        assert name.split("__", 1)[1] not in declared
        args = {"zz_extra": 3}
    else:
        name, args = h.route(route)
    out = rig.through(capsys, "main_session_hydra_agent", name, args)
    code = out.get("error", {}).get("code")
    assert code not in (DENIED, gr.RBAC_DENIED), out
    if route in ("search", "discover"):
        assert len(h.meta_args) == 1 and h.pool.calls == []
    else:
        assert len(h.pool.calls) == 1 and h.meta_args == []


def test_child_session_marker_never_denies(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path, mode="enforce")
    h = rig.h
    env = dict(rig.hook_env, CLAUDE_CODE_CHILD_SESSION="1")
    name, args = h.route("catalogued")
    _rc, _o, call_args = rig.run_hook(capsys, "main_session_hydra_agent", name, args, env)
    assert call_args["_hydra_ctx"]["child_session"] is True
    out = h.invoke(name, call_args)
    assert out.get("error", {}).get("code") not in (DENIED, gr.RBAC_DENIED), out
    assert len(h.pool.calls) == 1
    sname, sargs = h.route("search")
    _rc, _o, sargs2 = rig.run_hook(capsys, "main_session_hydra_agent", sname, sargs, env)
    assert sargs2["_hydra_ctx"]["child_session"] is True
    out = h.invoke(sname, sargs2)
    assert out.get("error", {}).get("code") not in (DENIED, gr.RBAC_DENIED), out
    assert len(h.meta_args) == 1


# --------------------------------------------------------------------------- #
# unbound payloads never carry a forged caller through                        #
# --------------------------------------------------------------------------- #

def test_wrong_source_or_lookalike_server_denied(monkeypatch, tmp_path, capsys):
    for fx in ("gateway_wrong_source", "gateway_no_mcp_server",
               "gateway_lookalike_server"):
        sub = tmp_path / fx
        sub.mkdir()
        rig = Rig(monkeypatch, sub)
        name, args = rig.h.route("catalogued")
        out = rig.through(capsys, fx, name, dict(args, _hydra_ctx=FORGED_CTX))
        err = _err(out)
        assert err["code"] == DENIED and err["reason"] == "missing", fx
        assert rig.backend_calls() == 0


def test_agent_id_unknown_or_absent_type_denied(monkeypatch, tmp_path, capsys):
    for fx in ("subagent_unknown_type", "subagent_no_agent_type"):
        sub = tmp_path / fx
        sub.mkdir()
        rig = Rig(monkeypatch, sub)
        name, args = rig.h.route("catalogued")
        out = rig.through(capsys, fx, name, dict(args, _hydra_ctx=FORGED_CTX))
        err = _err(out)
        assert err["code"] == DENIED and err["reason"] == "missing", fx
        assert rig.backend_calls() == 0


# --------------------------------------------------------------------------- #
# ticket binding                                                              #
# --------------------------------------------------------------------------- #

def test_two_live_tickets_denied(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path)
    h = rig.h
    t1, t2 = secrets.token_hex(16), secrets.token_hex(16)
    h.write_ticket(t1, agent_type=SUB_TYPE, squad="garland")
    h.write_ticket(t2, agent_type=SUB_TYPE, squad="garland")
    name, args = h.route("catalogued")
    err = _err(rig.through(capsys, "subagent_gateway", name, args))
    assert err["code"] == DENIED and err["reason"] == "missing"
    direct = h.sign(name, args, caller="subagent", ticket_id=t1, agent_type=SUB_TYPE)
    err = _err(h.invoke(name, dict(args, _hydra_ctx=direct)))
    assert err["code"] == DENIED and err["reason"] == "ambiguous_candidates"
    assert rig.backend_calls() == 0


@pytest.mark.parametrize("squad,reason", [("", "no_squad"), ("not-a-pack", "unknown_squad")])
def test_no_squad_and_unknown_squad_denied(monkeypatch, tmp_path, capsys, squad, reason):
    rig = Rig(monkeypatch, tmp_path)
    h = rig.h
    h.write_ticket(secrets.token_hex(16), agent_type=SUB_TYPE, squad=squad)
    for route in ("catalogued", "search"):
        name, args = h.route(route)
        _rc, _o, call_args = rig.run_hook(capsys, "subagent_gateway", name, args)
        assert call_args["_hydra_ctx"]["caller"] == "subagent"
        err = _err(h.invoke(name, call_args))
        assert err["code"] == DENIED and err["reason"] == reason
        assert err["message"] == f"identity not bound: {reason}"
    assert h.pool.calls == [] and h.meta_args == []


def test_verified_hook_subagent_reaches_baseline(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path)
    rig.h.write_ticket(secrets.token_hex(16), agent_type=SUB_TYPE, squad="garland")
    name = "hydra_memory__hydra-mem.read_episodic"
    out = rig.through(capsys, "subagent_gateway", name, {"query": "x"})
    assert out.get("ok") is True, out
    assert rig.backend_calls() == 1


# --------------------------------------------------------------------------- #
# insecure key                                                                #
# --------------------------------------------------------------------------- #

def _insecure_all_fixtures(rig, capsys, names):
    h = rig.h
    h.write_ticket(secrets.token_hex(16), agent_type=SUB_TYPE, squad="garland")
    cat, args = h.route("catalogued")
    for fx in names:
        out = rig.through(capsys, fx, cat, dict(args))
        err = _err(out)
        assert err["code"] == DENIED and err["reason"] == "key_insecure", fx
    assert rig.backend_calls() == 0


def test_insecure_key_refused(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path)
    real = gi.key_permission_problem
    monkeypatch.setattr(
        gi, "key_permission_problem",
        lambda st_mode, st_uid, euid, posix: real(0o100644, st_uid, euid, True))
    _insecure_all_fixtures(rig, capsys, ["main_session_hydra_agent", "subagent_gateway"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits only")
def test_insecure_key_refused_real_chmod(monkeypatch, tmp_path, capsys):
    rig = Rig(monkeypatch, tmp_path)
    h = rig.h
    h.write_ticket(secrets.token_hex(16), agent_type=SUB_TYPE, squad="garland")
    cat, args = h.route("catalogued")
    stamped = {}
    for fx in ("main_session_hydra_agent", "subagent_gateway"):
        _rc, _o, stamped[fx] = rig.run_hook(capsys, fx, cat, dict(args))
        assert "_hydra_ctx" in stamped[fx]
    os.chmod(h.key_file, 0o644)
    for fx, call_args in stamped.items():
        err = _err(h.invoke(cat, call_args))
        assert err["code"] == DENIED and err["reason"] == "key_insecure", fx
    assert rig.backend_calls() == 0


# --------------------------------------------------------------------------- #
# committed negative: the deny depends on verification                        #
# --------------------------------------------------------------------------- #

def test_negative_verification_disabled_not_denied(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route("catalogued")
    forged = dict(args, _hydra_ctx=_forged_stamp(h, name, args))
    assert _err(h.invoke(name, dict(forged)))["code"] == DENIED
    assert h.pool.calls == []

    claims = {"v": 1, "caller": "orchestrator", "ticket_id": None,
              "agent_type": None, "agent_id": None, "child_session": False,
              "tool": PREFIX + name, "iat": int(time.time()),
              "nonce": secrets.token_hex(16)}
    monkeypatch.setattr(
        gi.StampVerifier, "verify",
        lambda self, raw, called, clean: gi.StampCheck(True, None, dict(claims)))
    out = h.invoke(name, dict(forged))
    assert out.get("error", {}).get("code") != DENIED
    assert out.get("ok") is True
    assert len(h.pool.calls) == 1

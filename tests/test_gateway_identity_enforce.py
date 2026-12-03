"""W3.2 step 5 (Hydra#95): enforce-mode route and mode matrix.

Reuses the step-2 harness (real registered ``call_tool`` closure, tmp key,
recorded telemetry). Nothing here touches a real ~/.hydra key or a daemon.
"""
from __future__ import annotations

import asyncio
import secrets
from types import SimpleNamespace

import pytest

from hydra_core import boundary
from hydra_core import gateway_identity as gi
from hydra_core import gateway_runtime as gr
from tests.test_gateway_identity_audit import Harness, SpyPool

DENIED = "gateway.identity_denied"
MISSING_MSG = "no valid identity stamp: the Hydra stamping hook is not active"
ALL_ROUTES = ["catalogued", "fallback", "discover", "search"]


def _enable_garland(h):
    h.packs["garland"] = SimpleNamespace(name="garland", entrypoint="mcp", tools=())


def _handler_calls(h):
    """Backend calls plus meta-handler entries (discover probes inside the
    meta handler, so probes are not counted again)."""
    return len(h.pool.calls) + len(h.meta_args)


def _error(out):
    assert out.get("ok") is False, out
    return out["error"]


# --------------------------------------------------------------------------- #
# unstamped, every route                                                      #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("route", ALL_ROUTES)
def test_enforce_unstamped_denied_all_routes(monkeypatch, tmp_path, route):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route(route)
    err = _error(h.invoke(name, dict(args)))
    assert err["code"] == DENIED
    assert err["reason"] == "missing"
    assert MISSING_MSG in err["message"]
    assert h.pool.calls == []
    assert h.meta_args == []
    assert SpyPool.probe_inputs == []
    assert [n for n, _ in h.call_events()] == ["gateway.call.deny"]
    assert [n for n, _ in h.identity_events()] == ["gateway.identity.missing"]


def test_default_mode_is_audit(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    monkeypatch.delenv(gi.IDENTITY_MODE_ENV, raising=False)
    name, args = h.route("catalogued")
    out = h.invoke(name, dict(args))
    assert out.get("ok") is True and out.get("result") == "proxied"
    assert len(h.pool.calls) == 1
    assert [n for n, _ in h.identity_events()] == ["gateway.identity.missing"]


@pytest.mark.parametrize("route", ["catalogued", "search"])
def test_off_mode_unstamped_reaches_handler(monkeypatch, tmp_path, route):
    h = Harness(monkeypatch, tmp_path, mode="off")
    name, args = h.route(route)
    out = h.invoke(name, dict(args))
    assert out.get("error", {}).get("code") != DENIED
    assert _handler_calls(h) == 1
    assert h.identity_events() == []


def test_mode_is_read_per_call(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="audit")
    name, args = h.route("catalogued")
    assert h.invoke(name, dict(args)).get("ok") is True
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "enforce")
    assert _error(h.invoke(name, dict(args)))["code"] == DENIED
    assert len(h.pool.calls) == 1


# --------------------------------------------------------------------------- #
# messages                                                                    #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("case", [
    "bad_signature", "stale", "replayed", "tool_mismatch", "args_mismatch"])
def test_enforce_stamp_level_message(monkeypatch, tmp_path, case):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route("catalogued")
    calls = h.build_calls(case, name, args)
    outs = [h.invoke(name, c) for c in calls]
    err = _error(outs[-1])
    assert err["code"] == DENIED and err["reason"] == case
    assert err["message"] == f"{MISSING_MSG} (reason: {case})"
    assert len(h.pool.calls) == len(calls) - 1


@pytest.mark.parametrize("case", [
    "unknown_ticket", "bad_ticket_id", "expired", "agent_mismatch", "no_squad",
    "unknown_squad", "invalid_ticket", "ambiguous_candidates",
    "orchestrator_agent_type"])
@pytest.mark.parametrize("route", ["catalogued", "search"])
def test_enforce_ticket_level_message(monkeypatch, tmp_path, case, route):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route(route)
    (call,) = h.build_calls(case, name, args)
    err = _error(h.invoke(name, call))
    assert err["code"] == DENIED and err["reason"] == case
    assert err["message"] == f"identity not bound: {case}"
    assert _handler_calls(h) == 0
    assert [n for n, _ in h.call_events()] == ["gateway.call.deny"]
    assert [n for n, _ in h.identity_events()] == ["gateway.identity.mismatch"]


# --------------------------------------------------------------------------- #
# orchestrator is never refused (D8)                                          #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("route", ALL_ROUTES)
def test_enforce_orchestrator_never_denied(monkeypatch, tmp_path, route, child):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route(route)
    (call,) = h.build_calls("orchestrator", name, args, child=child)
    out = h.invoke(name, call)
    assert out.get("error", {}).get("code") not in (DENIED, gr.RBAC_DENIED)
    assert _handler_calls(h) == 1
    assert [n for n, _ in h.call_events()] != ["gateway.call.deny"]


# --------------------------------------------------------------------------- #
# verified squads                                                             #
# --------------------------------------------------------------------------- #

def test_enforce_baseline_passes(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    _enable_garland(h)
    tid = secrets.token_hex(16)
    h.write_ticket(tid, squad="garland")
    shim = "rlm_creative__rlm.command.list"
    mem = "hydra_memory__hydra-mem.read_episodic"
    for name in (shim, mem):
        stamp = h.sign(name, {}, caller="subagent", ticket_id=tid,
                       agent_type="worker-a")
        out = h.invoke(name, {"_hydra_ctx": stamp})
        assert out.get("ok") is True, out
    assert [(s, t) for s, t, _ in h.pool.calls] == [
        ("rlm_creative", "rlm.command.list"),
        ("hydra_memory", "hydra-mem.read_episodic")]
    assert [n for n, _ in h.call_events()] == ["gateway.call.allow"] * 2
    assert [n for n, _ in h.identity_events()] == ["gateway.identity.verified"] * 2


def test_enforce_verified_undeclared_tool_rbac_denied(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    _enable_garland(h)
    tid = secrets.token_hex(16)
    h.write_ticket(tid, squad="garland")
    name = "senate__senate.command.list"
    stamp = h.sign(name, {}, caller="subagent", ticket_id=tid, agent_type="worker-a")
    out = h.invoke(name, {"_hydra_ctx": stamp})
    assert _error(out)["code"] == gr.RBAC_DENIED
    assert h.pool.calls == []
    assert [n for n, _ in h.call_events()] == ["gateway.call.deny"]
    assert "gateway.identity.would_deny" not in [n for n, _ in h.events]


def test_enforce_verified_declared_tool_reaches_backend(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route("catalogued")
    (call,) = h.build_calls("verified_declared", name, args)
    assert h.invoke(name, call).get("ok") is True
    assert len(h.pool.calls) == 1


def test_audit_verified_undeclared_still_shadow(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="audit")
    name, args = h.route("catalogued")
    (call,) = h.build_calls("verified_undeclared", name, args)
    assert h.invoke(name, call).get("ok") is True
    assert "gateway.identity.would_deny" in [n for n, _ in h.events]


def test_enforce_verified_meta_route_not_denied(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="enforce")
    name, args = h.route("search")
    (call,) = h.build_calls("verified_declared", name, args)
    out = h.invoke(name, call)
    assert out.get("error", {}).get("code") != DENIED
    assert len(h.meta_args) == 1


# --------------------------------------------------------------------------- #
# runtime unit tests                                                          #
# --------------------------------------------------------------------------- #

def test_identity_refusal_shape_and_single_deny(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(gr.telemetry, "emit",
                        lambda root, wid, name, payload=None, *a, **k: events.append(name))

    async def backend(*a):  # pragma: no cover - must not run
        raise AssertionError("backend reached")

    ctx = gr.GatewayCallContext(call_backend=backend, project_root=tmp_path)
    out = gr.identity_refusal("s", "t", "missing", "msg", ctx)
    assert out == {"ok": False, "error": {
        "code": DENIED, "server": "s", "tool": "t", "reason": "missing",
        "message": "msg"}}
    assert events == ["gateway.call.deny"]


def test_governed_call_identity_denial_skips_all_stages(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(gr.telemetry, "emit",
                        lambda root, wid, name, payload=None, *a, **k: events.append(name))

    def boom(*a, **k):
        raise AssertionError("stage reached")
    monkeypatch.setattr(boundary, "check_tool_rbac", boom)
    monkeypatch.setattr(boundary, "venom_gate", boom)
    calls = []

    async def backend(*a):
        calls.append(a)
        return {"ok": True}

    ctx = gr.GatewayCallContext(
        call_backend=backend, catalog={"s": {"t"}}, project_root=tmp_path,
        identity_denial="bad_signature")
    out = asyncio.run(gr.governed_call("s", "t", {}, ctx))
    assert out["error"]["code"] == DENIED
    assert out["error"]["reason"] == "bad_signature"
    assert calls == []
    assert events == ["gateway.call.deny"]
    # uncatalogued tool: identity is checked before the catalog stage
    out2 = asyncio.run(gr.governed_call("s", "nope", {}, ctx))
    assert out2["error"]["code"] == DENIED


@pytest.fixture(autouse=True)
def _classify_fake_tools(monkeypatch):
    # W3.4: governed_call refuses unclassified tools fail-closed; these tests
    # use synthetic catalog tools, so register them as not_gate_clearing.
    from hydra_core import gate_clearing as _gc
    table = dict(_gc.GATE_CLEARING)
    for key in [("s", "t")]:
        table[key] = _gc._ng("test fixture tool")
    monkeypatch.setattr(_gc, "GATE_CLEARING", table)


def test_no_denial_leaves_governed_call_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(gr.telemetry, "emit", lambda *a, **k: None)
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)

    async def backend(*a):
        return {"ok": True, "result": 1}

    ctx = gr.GatewayCallContext(call_backend=backend, catalog={"s": {"t"}},
                                project_root=tmp_path)
    assert asyncio.run(gr.governed_call("s", "t", {}, ctx)) == {"ok": True, "result": 1}

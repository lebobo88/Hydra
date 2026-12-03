"""Tests for hydra_core.gateway_runtime (W3.1)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hydra_core import boundary, gateway_runtime as gr, telemetry, venom

SERVER, TOOL = "srv", "do.thing"
SHAPE_KEYS = {"ok", "error"}
ERR_KEYS = {"code", "server", "tool", "reason"}
VENOM_NAME = "payment.charge"
VENOM_ARGS = {"note": "please charge card now"}


class Backend:
    def __init__(self, result=None, exc=None, trail=None):
        self.calls = []
        self.result = {"ok": True, "result": 1} if result is None else result
        self.exc = exc
        self.trail = trail

    async def __call__(self, server, tool, args):
        self.calls.append((server, tool, args))
        if self.trail is not None:
            self.trail.append("backend")
        if self.exc is not None:
            raise self.exc
        return self.result


@pytest.fixture(autouse=True)
def _classify_fake_tools(monkeypatch):
    # W3.4: governed_call refuses unclassified tools fail-closed; these tests
    # use synthetic catalog tools, so register them as not_gate_clearing.
    from hydra_core import gate_clearing as _gc
    table = dict(_gc.GATE_CLEARING)
    for key in [(SERVER, TOOL), (SERVER, VENOM_NAME)]:
        table[key] = _gc._ng("test fixture tool")
    monkeypatch.setattr(_gc, "GATE_CLEARING", table)


@pytest.fixture
def events(monkeypatch):
    rec = []
    monkeypatch.setattr(
        telemetry, "emit",
        lambda root, wf, kind, payload: rec.append((kind, payload)),
    )
    return rec


@pytest.fixture
def live(monkeypatch):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)


@pytest.fixture
def venom_registered(monkeypatch):
    # Isolated registry: other tests may leave payment.charge registered.
    monkeypatch.setattr(venom, "_REGISTRY", {})
    venom.register_venom(VENOM_NAME, owner_squad="t", refusal_patterns=["charge card"])


def make_ctx(backend, **kw):
    kw.setdefault("catalog", {SERVER: {TOOL}})
    return gr.GatewayCallContext(call_backend=backend, **kw)


def run(ctx, args=None, tool=TOOL):
    return asyncio.run(gr.governed_call(SERVER, tool, args or {}, ctx))


def assert_shape(out, code):
    assert set(out) == SHAPE_KEYS and out["ok"] is False
    assert set(out["error"]) == ERR_KEYS
    assert out["error"]["code"] == code
    assert out["error"]["server"] == SERVER
    assert out["error"]["tool"]
    assert out["error"]["reason"]


def deny_ctx(backend):
    pack = SimpleNamespace(entrypoint="mcp", tools=())
    return make_ctx(backend, squad_id="sq", packs={"sq": pack}, handoffs=[])


def test_success(live, events):
    be = Backend()
    assert run(make_ctx(be)) == {"ok": True, "result": 1}
    assert len(be.calls) == 1
    assert [e[0] for e in events] == ["gateway.call.allow"]


@pytest.mark.parametrize("res", [
    {"status": "failed"}, {"ok": False, "x": 1}, {"error": "boom"},
])
def test_failed_backend_dict_returned_unchanged(live, events, res):
    be = Backend(result=res)
    assert run(make_ctx(be)) is res
    assert len(be.calls) == 1
    assert [e[0] for e in events] == ["gateway.call.error"]


def test_error_key_with_result_is_success(live, events):
    res = {"error": None, "result": 2}
    be = Backend(result=res)
    assert run(make_ctx(be)) is res
    assert len(be.calls) == 1
    assert [e[0] for e in events] == ["gateway.call.allow"]


def test_backend_exception(live, events):
    exc = RuntimeError("x")
    be = Backend(exc=exc)
    with pytest.raises(RuntimeError) as ei:
        run(make_ctx(be))
    assert ei.value is exc
    assert len(be.calls) == 1
    assert [e[0] for e in events] == ["gateway.call.error"]


def test_cancelled_error(live, events):
    be = Backend(exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        run(make_ctx(be))
    assert len(be.calls) == 1
    assert [e[0] for e in events] == ["gateway.call.error"]


def test_no_daemons(monkeypatch, events):
    monkeypatch.setenv("HYDRA_TEST_NO_DAEMONS", "1")
    be = Backend()
    assert_shape(run(make_ctx(be)), "gateway.no_daemons")
    assert be.calls == []
    assert [e[0] for e in events] == ["gateway.call.refuse"]


def test_catalog_refused_short_circuits(live, events, monkeypatch):
    spy = []
    monkeypatch.setattr(boundary, "check_tool_rbac", lambda *a, **k: spy.append("rbac"))
    monkeypatch.setattr(boundary, "venom_gate", lambda **k: spy.append("venom"))
    be = Backend()
    assert_shape(run(make_ctx(be), tool="nope"), "gateway.catalog_refused")
    out = asyncio.run(gr.governed_call("other", TOOL, {}, make_ctx(be)))
    assert out["error"]["code"] == "gateway.catalog_refused"
    assert spy == [] and be.calls == []
    assert [e[0] for e in events] == ["gateway.call.refuse"] * 2


def test_rbac_deny(live, events):
    be = Backend()
    assert_shape(run(deny_ctx(be)), "gateway.rbac_denied")
    assert be.calls == []
    assert [e[0] for e in events] == ["gateway.call.deny"]


def test_rbac_skipped_without_squad_id(live, events):
    be = Backend()
    pack = SimpleNamespace(entrypoint="mcp", tools=())
    run(make_ctx(be, squad_id=None, packs={"sq": pack}))
    assert len(be.calls) == 1


def test_rbac_allows_declared_tool(live, events):
    pack = SimpleNamespace(entrypoint="mcp", tools=(f"{SERVER}.{TOOL}",))
    be = Backend()
    run(make_ctx(be, squad_id="sq", packs={"sq": pack}, handoffs=[]))
    assert len(be.calls) == 1


def test_venom_refused(live, events, venom_registered):
    be = Backend()
    assert_shape(run(make_ctx(be), args=VENOM_ARGS), "gateway.venom_refused")
    assert be.calls == []
    assert [e[0] for e in events] == ["gateway.call.refuse"]


def test_order(live, events, monkeypatch):
    trail = []
    monkeypatch.setattr(boundary, "check_tool_rbac",
                        lambda *a, **k: trail.append("check_tool_rbac"))
    monkeypatch.setattr(boundary, "venom_gate",
                        lambda **k: trail.append("venom_gate"))
    run(make_ctx(Backend(trail=trail)))
    assert trail == ["check_tool_rbac", "venom_gate", "backend"]


def test_rbac_called_non_strict(live, events, monkeypatch):
    seen = {}
    monkeypatch.setattr(boundary, "check_tool_rbac",
                        lambda *a, **k: seen.update(k))
    run(make_ctx(Backend()))
    assert seen["strict"] is False


@pytest.mark.parametrize("which", ["check_tool_rbac", "venom_gate"])
def test_pre_backend_exception(live, events, monkeypatch, which):
    exc = ValueError(which)

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(boundary, which, boom)
    be = Backend()
    with pytest.raises(ValueError) as ei:
        run(make_ctx(be))
    assert ei.value is exc
    assert be.calls == []
    assert [e[0] for e in events] == ["gateway.call.error"]


@pytest.mark.parametrize("name", [
    "allow", "failed", "raised", "cancelled",
    "catalog", "deny", "venom", "nodaemons",
])
def test_at_most_one_event(monkeypatch, events, name):
    monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    tool, args, exc_t = TOOL, {}, None
    be = Backend()
    ctx = make_ctx(be)
    if name == "allow":
        expect = "gateway.call.allow"
    elif name == "failed":
        be.result, expect = {"ok": False}, "gateway.call.error"
    elif name == "raised":
        be.exc, exc_t, expect = RuntimeError("r"), RuntimeError, "gateway.call.error"
    elif name == "cancelled":
        be.exc, exc_t = asyncio.CancelledError(), asyncio.CancelledError
        expect = "gateway.call.error"
    elif name == "catalog":
        tool, expect = "nope", "gateway.call.refuse"
    elif name == "deny":
        ctx, expect = deny_ctx(be), "gateway.call.deny"
    elif name == "venom":
        monkeypatch.setattr(venom, "_REGISTRY", {})
        venom.register_venom(VENOM_NAME, owner_squad="t", refusal_patterns=["charge card"])
        args, expect = VENOM_ARGS, "gateway.call.refuse"
    else:
        monkeypatch.setenv("HYDRA_TEST_NO_DAEMONS", "1")
        expect = "gateway.call.refuse"
    if exc_t:
        with pytest.raises(exc_t):
            run(ctx, args=args, tool=tool)
    else:
        run(ctx, args=args, tool=tool)
    assert len(events) == 1
    assert events[0][0] == expect


def test_emit_failure_is_fail_soft(live, monkeypatch):
    attempts = []

    def bad_emit(*a, **k):
        attempts.append(1)
        raise OSError("disk")

    monkeypatch.setattr(telemetry, "emit", bad_emit)
    assert run(make_ctx(Backend())) == {"ok": True, "result": 1}
    assert len(attempts) == 1

    attempts.clear()
    exc = RuntimeError("orig")
    with pytest.raises(RuntimeError) as ei:
        run(make_ctx(Backend(exc=exc)))
    assert ei.value is exc
    assert len(attempts) == 1

    attempts.clear()
    assert_shape(run(make_ctx(Backend()), tool="nope"), "gateway.catalog_refused")
    assert len(attempts) == 1


def test_emit_cancelled_error_is_swallowed_once(live, monkeypatch):
    attempts = []

    def cancelling_emit(*a, **k):
        attempts.append(1)
        raise asyncio.CancelledError()

    monkeypatch.setattr(telemetry, "emit", cancelling_emit)

    # (i) success path: result unchanged, exactly one attempt
    res = {"ok": True, "result": 1}
    assert run(make_ctx(Backend(result=res))) is res
    assert len(attempts) == 1

    # (ii) refusal path: refusal payload unchanged, exactly one attempt
    attempts.clear()
    assert_shape(run(make_ctx(Backend()), tool="nope"), "gateway.catalog_refused")
    assert len(attempts) == 1

    # (iii) backend exception: original exception re-raised, one attempt
    attempts.clear()
    exc = RuntimeError("orig")
    with pytest.raises(RuntimeError) as ei:
        run(make_ctx(Backend(exc=exc)))
    assert ei.value is exc
    assert len(attempts) == 1


def test_all_codes_share_shape():
    for code in (gr.CATALOG_REFUSED, gr.RBAC_DENIED, gr.VENOM_REFUSED, gr.NO_DAEMONS):
        assert_shape(gr.refusal(code, SERVER, TOOL, "r"), code)

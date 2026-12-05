"""Hermetic tests for BrokerDispatcher and attended dispatcher selection (W3.5 s1).

No gateway and no socket: ``gateway_broker.request`` and ``read_candidates``
are monkeypatched.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hydra_core import boundary, cli, gateway_broker
from hydra_core.broker_dispatcher import BrokerDispatchError, BrokerDispatcher
from hydra_core.dispatcher import MCPStdioDispatcher
from hydra_core.gateway_broker import BrokerOutcome, Candidate
from hydra_core.host_bridge import PPLedgerError, _raise_on_error_payload

HYDRA_ROOT = Path(__file__).resolve().parents[1]
START_STAGE = {"stage_id": "s", "attempt_id": "a", "status": "started"}


def _cand(problem: str | None = None) -> Candidate:
    return Candidate(path=Path("endpoint.json"), mtime_ns=1, endpoint=None,
                     problem=problem)


class FakeRequest:
    def __init__(self, outcome: BrokerOutcome) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []

    async def __call__(self, op, payload, environ, *, connect_timeout=1.0,
                       call_timeout):
        self.calls.append((op, payload, {"call_timeout": call_timeout}))
        return self.outcome


class StdioRecorder:
    def __init__(self, result: Any = None) -> None:
        self.result = {"status": "stdio-ok"} if result is None else result
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, server, tool, args, *, squad_id=None):
        self.calls.append((server, tool, args, squad_id))
        return self.result


@pytest.fixture
def disp() -> BrokerDispatcher:
    return BrokerDispatcher(HYDRA_ROOT)


def _setup(monkeypatch, disp, outcome: BrokerOutcome):
    req = FakeRequest(outcome)
    monkeypatch.setattr(gateway_broker, "request", req)
    stdio = StdioRecorder()
    monkeypatch.setattr(disp._stdio, "call_mcp", stdio)
    return req, stdio


# ---- selection -------------------------------------------------------------

def _select(monkeypatch, cands=None, env=None, patch=True):
    monkeypatch.delenv("HYDRA_ATTENDED_BROKER", raising=False)
    if env is not None:
        monkeypatch.setenv("HYDRA_ATTENDED_BROKER", env)
    if patch:
        monkeypatch.setattr(gateway_broker, "read_candidates",
                            lambda environ: cands)
    return cli._attended_live_dispatcher(HYDRA_ROOT)


def test_select_broker_when_candidate_usable(monkeypatch) -> None:
    assert isinstance(_select(monkeypatch, [_cand()]), BrokerDispatcher)


def test_select_stdio_when_no_candidates(monkeypatch) -> None:
    d = _select(monkeypatch, [])
    assert type(d) is MCPStdioDispatcher


def test_select_stdio_when_broker_disabled_by_env(monkeypatch) -> None:
    d = _select(monkeypatch, [_cand()], env="0")
    assert type(d) is MCPStdioDispatcher


def test_select_stdio_when_only_candidate_insecure(monkeypatch) -> None:
    d = _select(monkeypatch, [_cand("insecure")])
    assert type(d) is MCPStdioDispatcher


def test_select_stdio_under_hermetic_home(monkeypatch) -> None:
    d = _select(monkeypatch, patch=False)
    assert type(d) is MCPStdioDispatcher


def test_select_stdio_when_read_candidates_raises(monkeypatch) -> None:
    def boom(environ):
        raise OSError("no")

    monkeypatch.setattr(gateway_broker, "read_candidates", boom)
    monkeypatch.delenv("HYDRA_ATTENDED_BROKER", raising=False)
    d = cli._attended_live_dispatcher(HYDRA_ROOT)
    assert type(d) is MCPStdioDispatcher


def test_select_broker_with_mixed_candidates(monkeypatch) -> None:
    d = _select(monkeypatch, [_cand("insecure"), _cand()])
    assert isinstance(d, BrokerDispatcher)


def test_live_execution_and_packs_forwarded(monkeypatch) -> None:
    d = _select(monkeypatch, [_cand()])
    assert BrokerDispatcher.live_execution is True
    assert d._stdio._squad_packs is d._squad_packs
    assert d._squad_packs  # discover_squads populated it


# ---- outcome: ok -----------------------------------------------------------

def test_ok_decodes_json_and_passes_bridge_check(monkeypatch, disp) -> None:
    req, stdio = _setup(monkeypatch, disp,
                        BrokerOutcome("ok", response=json.dumps(START_STAGE)))
    out = disp.call_mcp("pp_harness", "start_stage", {"x": 1})
    assert out == START_STAGE
    assert _raise_on_error_payload(out, "start_stage") is out
    assert stdio.calls == []


def test_ok_error_payload_raises_in_bridge(monkeypatch, disp) -> None:
    body = {"ok": False, "error": {"code": "gateway.rbac_denied", "detail": "x"}}
    _setup(monkeypatch, disp, BrokerOutcome("ok", response=json.dumps(body)))
    out = disp.call_mcp("pp_harness", "start_stage", {})
    assert out == body
    with pytest.raises(PPLedgerError):
        _raise_on_error_payload(out, "start_stage")


def test_ok_non_json_text_returned_as_str(monkeypatch, disp) -> None:
    _setup(monkeypatch, disp, BrokerOutcome("ok", response="plain text"))
    assert disp.call_mcp("pp_harness", "start_stage", {}) == "plain text"


def test_ok_non_str_response_unchanged(monkeypatch, disp) -> None:
    _setup(monkeypatch, disp, BrokerOutcome("ok", response=START_STAGE))
    assert disp.call_mcp("pp_harness", "start_stage", {}) is START_STAGE


def test_request_receives_call_op_and_exact_payload(monkeypatch, disp) -> None:
    req, _ = _setup(monkeypatch, disp,
                    BrokerOutcome("ok", response=json.dumps(START_STAGE)))
    args = {"a": [1, 2]}
    disp.call_mcp("pp_harness", "start_stage", args)
    assert len(req.calls) == 1
    op, payload, _kw = req.calls[0]
    assert op == "call"
    assert payload == {"server": "pp_harness", "tool": "start_stage",
                       "args": args}


# ---- outcome: absent / indeterminate / auth_failed -------------------------

def test_absent_falls_back_to_stdio_once(monkeypatch, disp, caplog) -> None:
    req, stdio = _setup(monkeypatch, disp, BrokerOutcome("absent", reason="r"))
    with caplog.at_level(logging.WARNING):
        out = disp.call_mcp("pp_harness", "start_stage", {"k": 1},
                            squad_id=None)
    assert out == {"status": "stdio-ok"}
    assert stdio.calls == [("pp_harness", "start_stage", {"k": 1}, None)]
    recs = [r for r in caplog.records
            if getattr(r, "event", None) == "dispatch.broker_fallback"]
    assert len(recs) == 1
    assert recs[0].server == "pp_harness" and recs[0].tool == "start_stage"


def test_indeterminate_raises_without_fallback_or_retry(monkeypatch, disp) -> None:
    req, stdio = _setup(monkeypatch, disp,
                        BrokerOutcome("indeterminate", reason="call_timeout"))
    with pytest.raises(BrokerDispatchError) as ei:
        disp.call_mcp("pp_harness", "start_stage", {})
    assert ei.value.kind == "indeterminate"
    assert isinstance(ei.value.payload, dict)
    assert len(stdio.calls) == 0
    assert len(req.calls) == 1


def test_auth_failed_raises_without_fallback(monkeypatch, disp) -> None:
    req, stdio = _setup(monkeypatch, disp,
                        BrokerOutcome("auth_failed", reason="key_insecure"))
    with pytest.raises(BrokerDispatchError) as ei:
        disp.call_mcp("pp_harness", "start_stage", {})
    assert ei.value.kind == "auth_failed"
    assert len(stdio.calls) == 0
    assert len(req.calls) == 1


# ---- pre-check -------------------------------------------------------------

def test_rbac_precheck_rejects_without_request(monkeypatch, disp) -> None:
    packs = {"eng": SimpleNamespace(entrypoint="mcp", tools=())}
    disp.set_squad_packs(packs)
    req, stdio = _setup(monkeypatch, disp, BrokerOutcome("ok", response="{}"))
    out = disp.call_mcp("pp_harness", "start_stage", {}, squad_id="eng")
    ref = MCPStdioDispatcher(HYDRA_ROOT)
    ref.set_squad_packs(packs)
    expected = ref.call_mcp("pp_harness", "start_stage", {}, squad_id="eng")
    assert out == expected
    assert expected["status"] == "rejected"
    assert req.calls == []
    assert stdio.calls == []


def test_venom_precheck_rejects_without_request(monkeypatch, disp) -> None:
    block = {"status": "rejected", "error": "venom"}
    monkeypatch.setattr(boundary, "venom_gate", lambda **kw: block)
    req, _ = _setup(monkeypatch, disp, BrokerOutcome("ok", response="{}"))
    assert disp.call_mcp("pp_harness", "start_stage", {}) == block
    assert req.calls == []


# ---- timeout ---------------------------------------------------------------

@pytest.mark.parametrize("server,tool", [
    ("pp_harness", "start_stage"), ("pp_harness", "finalize_stage"),
    ("pp_codex", "critique"), ("eights", "memory.search"),
])
def test_call_timeout_covers_tool_timeout(monkeypatch, disp, server, tool) -> None:
    req, _ = _setup(monkeypatch, disp, BrokerOutcome("ok", response="{}"))
    disp.call_mcp(server, tool, {})
    want = MCPStdioDispatcher(HYDRA_ROOT)._resolve_tool_timeout(server, tool)
    assert req.calls[0][2]["call_timeout"] >= want


# ---- event loop ------------------------------------------------------------

def test_call_from_running_loop(monkeypatch, disp) -> None:
    _setup(monkeypatch, disp,
           BrokerOutcome("ok", response=json.dumps(START_STAGE)))

    async def main():
        return disp.call_mcp("pp_harness", "start_stage", {})

    assert asyncio.run(main()) == START_STAGE


@pytest.mark.parametrize("failure", ["raises", "indeterminate"])
def test_running_loop_propagates_error(monkeypatch, disp, failure) -> None:
    if failure == "raises":
        async def boom(*a, **k):
            raise ConnectionResetError("fake broker failure")
        monkeypatch.setattr(gateway_broker, "request", boom)
        expected: type[BaseException] = ConnectionResetError
    else:
        _setup(monkeypatch, disp, BrokerOutcome("indeterminate"))
        expected = BrokerDispatchError

    async def main():
        return disp.call_mcp("pp_harness", "start_stage", {})

    with pytest.raises(expected):
        asyncio.run(asyncio.wait_for(main(), timeout=30))


# ---- close_pooled_sessions -------------------------------------------------

def test_close_pooled_sessions_delegates_only_after_fallback(monkeypatch, disp) -> None:
    closed: list[float] = []
    monkeypatch.setattr(disp._stdio, "close_pooled_sessions",
                        lambda *, timeout_s=1.5: closed.append(timeout_s))
    disp.close_pooled_sessions(timeout_s=0.5)
    assert closed == []
    _setup(monkeypatch, disp, BrokerOutcome("absent"))
    disp.call_mcp("pp_harness", "start_stage", {})
    disp.close_pooled_sessions(timeout_s=0.5)
    assert closed == [0.5]

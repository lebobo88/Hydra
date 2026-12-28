"""Hydra#103 (W5.3): attended finalize runs the per-squad judge, and every
graph drive tail goes through `cli.drive_tail`.

Hermetic: the E2-30 stub dispatcher, a tmp checkpoint DB and an injected stub
critique client. No MCP transport, no network, no model call.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from typing import Any

import pytest

from hydra_core import cli
from hydra_core.state import HydraState

import test_attended_finalize_e2_30 as e2_30
from test_attended_finalize_e2_30 import (
    HYDRA_ROOT,
    _finalize,
    _seed_workflow,
    _StubDispatcher,
)

# Bound by assignment: a by-name fixture import trips ruff F811 on every test.
hermetic = e2_30.hermetic


class _StubCritic:
    def __init__(self, outcome: str = "pass") -> None:
        self.outcome = outcome

    def critique(self, *, vendor, artifact_text, rubric_md) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "critique_md": "Deterministic stub critique for Hydra#103. " * 4,
            "score_json": {"quality": 4},
        }


class _SpyDispatcher(_StubDispatcher):
    def __init__(self) -> None:
        self.mcp_servers: list[str] = []
        self.prompts = 0
        self.skills = 0

    def call_mcp(self, server, tool, args, *, squad_id=None):
        self.mcp_servers.append(server)
        return super().call_mcp(server, tool, args, squad_id=squad_id)

    def emit_claude_prompt(self, prompt, agent=None):
        self.prompts += 1
        return super().emit_claude_prompt(prompt, agent)

    def invoke_claude_skill(self, skill, args):
        self.skills += 1
        return super().invoke_claude_skill(skill, args)


def _inject_critic(monkeypatch, outcome: str = "pass") -> None:
    monkeypatch.setattr(cli, "_finalize_critique_client",
                        lambda _d: _StubCritic(outcome))


def _open(wf: str):
    from hydra_core.supervisor import build_supervisor
    sup = build_supervisor(project_root=HYDRA_ROOT, dispatcher=_StubDispatcher())
    return sup, {"configurable": {"thread_id": wf}}


def _state(wf: str) -> HydraState:
    sup, config = _open(wf)
    return HydraState.model_validate(sup.get_state(config).values)


def _record(state: HydraState, origin: str) -> dict:
    return next(e for e in state.envelopes
                if e.get("type") == "DECISION_RECORD"
                and e.get("origin_squad") == origin)


def _spy_drive_tail(monkeypatch, **override) -> list[dict]:
    """Wrap the real drive_tail, recording the caller, kwargs, the `next`
    observed on entry (i.e. right after the caller's own checkpoint write),
    every `next` an invoke left behind, and the result."""
    real = cli.drive_tail
    calls: list[dict] = []

    def spy(sup, config, **kwargs):
        call = {
            "caller": sys._getframe(1).f_code.co_name,
            "kwargs": dict(kwargs),
            "entry_next": tuple(sup.get_state(config).next),
            "seen_next": [],
        }
        calls.append(call)
        real_invoke = sup.invoke

        def invoke(*a, **kw):
            out = real_invoke(*a, **kw)
            call["seen_next"].append(tuple(sup.get_state(config).next))
            return out

        sup.invoke = invoke
        try:
            call["result"] = real(sup, config, **{**kwargs, **override})
        finally:
            sup.invoke = real_invoke
        return call["result"]

    monkeypatch.setattr(cli, "drive_tail", spy)
    return calls


def _resume_approve(wf: str) -> tuple[int, dict]:
    args = argparse.Namespace(
        project=str(HYDRA_ROOT), workflow_id=wf, action="approve", option=None,
        live=False, verbose=False, operator=None, gate_only=False,
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli._cmd_resume(args)
    out = buf.getvalue()
    return rc, json.loads(out[out.index("{"):])


def test_attended_finalize_records_per_squad_verdict(hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()

    rc, payload = _finalize(wf)

    assert rc == 0, payload
    assert payload["status"] == "finalized", payload
    state = _state(wf)
    executive = _record(state, "executive")
    synthesis = _record(state, "hydra")
    targets = [str(v.get("target_envelope_id")) for v in state.verdicts]
    assert str(executive["id"]) in targets, targets
    assert str(synthesis["id"]) in targets, targets


def test_finalize_write_parks_at_judge_per_squad(hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch)
    calls = _spy_drive_tail(monkeypatch)
    wf, _tasks = _seed_workflow()

    _finalize(wf)

    assert calls[0]["entry_next"] == ("judge_per_squad",)
    sequence = [calls[0]["entry_next"], *calls[0]["seen_next"]]
    print("finalize next sequence:", sequence)
    assert all("await_host" not in step for step in sequence), sequence
    trace = cli.trace_path(HYDRA_ROOT, wf).read_text(encoding="utf-8")
    assert "await_host" not in trace


def test_finalize_write_when_dispatch_ended_at_await_host(hermetic, monkeypatch) -> None:
    """The real attended shape: every task deferred, graph at END."""
    _inject_critic(monkeypatch)
    calls = _spy_drive_tail(monkeypatch)
    wf, _tasks = _seed_workflow()
    sup, config = _open(wf)
    sup.update_state(config, {"phase": "executing"}, as_node="postcheck")
    assert not sup.get_state(config).next

    _rc, payload = _finalize(wf)

    assert calls[0]["entry_next"] == ("judge_per_squad",)
    assert payload["status"] == "finalized", payload


def _gate() -> dict:
    return {"reason": "policy_breach", "gate_node": "judge_synthesis",
            "summary": "seeded gate", "options": ["approve_override", "reject"]}


@pytest.mark.parametrize("parked_at", ["synthesis", "judge_synthesis"])
def test_drive_tail_stops_at_pending_synthesis_gate(hermetic, parked_at) -> None:
    wf, _tasks = _seed_workflow()
    sup, config = _open(wf)
    if parked_at == "judge_synthesis":
        sup.invoke(None, config=config)
    writer = "synthesis" if parked_at == "judge_synthesis" else "judge_per_squad"
    sup.update_state(config, {"pending_hitl": _gate()}, as_node=writer)
    before = sup.get_state(config)
    assert before.next == (parked_at,)
    records_before = [e for e in before.values["envelopes"]
                      if e.get("origin_squad") == "hydra"
                      and e.get("type") == "DECISION_RECORD"]
    history_before = list(before.values.get("hitl_history") or [])
    invokes: list[int] = []
    sup.invoke = lambda *_a, **_kw: invokes.append(1)

    result = cli.drive_tail(sup, config)

    assert result == {"stopped": "pending_hitl", "pending_hitl": _gate(),
                      "next": [parked_at]}
    assert invokes == []
    after = sup.get_state(config).values
    assert after["pending_hitl"] == _gate()
    assert list(after.get("hitl_history") or []) == history_before
    if parked_at == "synthesis":
        assert records_before == []
    assert [e for e in after["envelopes"]
            if e.get("origin_squad") == "hydra"
            and e.get("type") == "DECISION_RECORD"] == records_before


class _FakeSup:
    """Scripted snapshots: each invoke advances to the next one."""

    def __init__(self, *snaps) -> None:
        self.snaps = list(snaps)
        self.invokes = 0

    def get_state(self, _config):
        values, nxt = self.snaps[min(self.invokes, len(self.snaps) - 1)]
        return argparse.Namespace(values=values, next=nxt)

    def invoke(self, *_a, **_kw):
        self.invokes += 1


@pytest.mark.parametrize("last, expected", [
    (({"pending_hitl": {"reason": "x"}}, ("postcheck",)), "pending_hitl"),
    (({}, ()), "end"),
    (({}, ("plan_gate",)), "target"),
    (({}, ("synthesis",)), "bound"),
])
def test_drive_tail_classifies_state_after_final_invoke(last, expected) -> None:
    sup = _FakeSup(({}, ("judge_per_squad",)), last)

    result = cli.drive_tail(sup, {}, max_iterations=1, target_next=("plan_gate",))

    assert result["stopped"] == expected
    assert sup.invokes == 1


@pytest.mark.parametrize("outcome, reason", [
    ("fail", "policy_breach"),
    ("revise", "policy_breach"),
])
def test_finalize_returns_gate_on_pending_hitl(
        hermetic, monkeypatch, outcome, reason) -> None:
    _inject_critic(monkeypatch, outcome)
    spy = _SpyDispatcher()
    monkeypatch.setattr(cli, "_attended_live_dispatcher", lambda *_a, **_kw: spy)
    wf, _tasks = _seed_workflow()

    rc, payload = _finalize(wf)

    assert rc == 0, payload
    assert payload["ok"] is False
    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["reason"] == reason
    assert payload["pending_hitl"]["gate_node"] == "judge_per_squad"
    state = _state(wf)
    assert state.attended_finalized_record_id is None
    assert state.phase == "surfaced"
    assert any(v.get("outcome") == outcome for v in state.verdicts)
    assert not [e for e in state.envelopes
                if e.get("type") == "DECISION_RECORD"
                and e.get("origin_squad") == "hydra"]
    assert spy.prompts == 0 and spy.skills == 0
    assert set(spy.mcp_servers) <= {"eights"}, spy.mcp_servers

    # A second finalize must neither wipe the open gate nor re-judge.
    _rc2, second = _finalize(wf)
    assert second["status"] == "pending_hitl", second
    assert second["pending_hitl"] == payload["pending_hitl"]
    assert len(_state(wf).verdicts) == len(state.verdicts)


def test_finalize_holds_back_a_judge_synthesis_gate(hermetic, monkeypatch) -> None:
    """The synthesis judge's gate leaves the graph at END (postcheck ran), but
    the record is not finalized while that gate is open."""
    from uuid import uuid4

    _inject_critic(monkeypatch, "fail")
    wf = str(uuid4())
    sup, config = _open(wf)
    state = HydraState(workflow_id=wf, root_goal="no squad results",
                       phase="synthesis")
    sup.update_state(config, state.model_dump(mode="json"), as_node="judge_per_squad")

    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["gate_node"] == "judge_synthesis"
    assert payload["next"] == []
    assert _state(wf).attended_finalized_record_id is None
    _rc2, second = _finalize(wf)
    assert second["status"] == "pending_hitl", second
    assert second["pending_hitl"] == payload["pending_hitl"]


def test_attended_revise_gate_approves_through_to_finalized(hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch, "revise")
    wf, _tasks = _seed_workflow()
    _rc, payload = _finalize(wf)
    assert payload["status"] == "pending_hitl", payload
    verdicts = len(_state(wf).verdicts)
    _inject_critic(monkeypatch, "pass")

    args = argparse.Namespace(
        project=str(HYDRA_ROOT), workflow_id=wf, action="approve",
        option="approve_override", live=False, verbose=False, operator=None,
        gate_only=False,
    )
    with contextlib.redirect_stdout(io.StringIO()):
        assert cli._cmd_resume(args) == 0
    _rc2, second = _finalize(wf)

    assert second["status"] == "finalized", second
    state = _state(wf)
    assert len(state.verdicts) > verdicts  # judge_synthesis ran
    # The override does not re-judge the attended envelope.
    executive = str(_record(state, "executive")["id"])
    rubrics = [v.get("rubric_id") for v in state.verdicts
               if str(v.get("target_envelope_id")) == executive]
    assert len(rubrics) == len(set(rubrics)), rubrics
    assert len([e for e in state.envelopes
                if e.get("type") == "DECISION_RECORD"
                and e.get("origin_squad") == "hydra"]) == 1


@pytest.mark.parametrize("how", ["zero_iterations", "stuck_invoke"])
def test_finalize_tail_incomplete_on_bound(hermetic, monkeypatch, how) -> None:
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()
    with monkeypatch.context() as m:
        if how == "zero_iterations":
            _spy_drive_tail(m, max_iterations=0)
        else:
            real = cli.drive_tail

            def stuck(sup, config, **kw):
                sup.invoke = lambda *_a, **_kw: None
                return real(sup, config, **kw)

            m.setattr(cli, "drive_tail", stuck)
        rc, payload = _finalize(wf)

    assert rc == 1, payload
    assert payload["ok"] is False
    assert payload["status"] == "tail_incomplete"
    assert payload["stopped"] == "bound"
    assert payload["next"] == ["judge_per_squad"]
    state = _state(wf)
    assert state.attended_finalized_record_id is None
    assert state.phase != "done"

    _rc2, second = _finalize(wf)
    assert second["status"] == "finalized", second
    assert len([e for e in _state(wf).envelopes
                if e.get("origin_squad") == "executive"]) == 1


def test_finalize_retry_after_synthesis_does_not_resynthesize(
        hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()
    with monkeypatch.context() as m:
        _spy_drive_tail(m, max_iterations=2)
        _rc, payload = _finalize(wf)
    assert payload["status"] == "tail_incomplete", payload
    assert payload["next"] == ["judge_synthesis"]

    _rc2, second = _finalize(wf)

    assert second["status"] == "finalized", second
    assert len([e for e in _state(wf).envelopes
                if e.get("type") == "DECISION_RECORD"
                and e.get("origin_squad") == "hydra"]) == 1


def test_drive_tail_used_at_all_three_sites(hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch)
    calls = _spy_drive_tail(monkeypatch)

    wf, _tasks = _seed_workflow()
    _finalize(wf)

    wf_b, _ = _seed_workflow()
    sup, config = _open(wf_b)
    parked = cli._reenter_graph_after_dispatch(sup, config, {"phase": "synthesis"})
    assert isinstance(parked, list)

    wf_c, _ = _seed_workflow()
    _rc, body = _resume_approve(wf_c)
    assert body["continued_bare_interrupt"] is True

    by_caller = {c["caller"]: c for c in calls}
    assert set(by_caller) == {
        "_cmd_finalize", "_reenter_graph_after_dispatch", "_cmd_resume_locked",
    }, list(by_caller)
    assert by_caller["_cmd_resume_locked"]["kwargs"] == {"max_iterations": 1}


def test_resume_bare_interrupt_advances_single_step(hermetic) -> None:
    """Holds on the pre-change code too: one approve parks at the very next
    interrupt and never runs past it."""
    wf, _tasks = _seed_workflow()
    sup, config = _open(wf)
    assert sup.get_state(config).next == ("synthesis",)

    rc, body = _resume_approve(wf)

    assert rc == 0, body
    assert body["interrupted_before"] == ["synthesis"]
    sup, config = _open(wf)
    snap = sup.get_state(config)
    assert snap.next == ("judge_synthesis",)
    assert body["phase"] == snap.values["phase"]
    assert body["pending_hitl"] == snap.values.get("pending_hitl")


def test_finalize_already_finalized_no_double_judge(hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()
    _finalize(wf)
    verdicts = len(_state(wf).verdicts)

    _rc, second = _finalize(wf)

    assert second["status"] == "already_finalized"
    assert len(_state(wf).verdicts) == verdicts


def test_finalize_without_squad_results_unchanged(hermetic, monkeypatch) -> None:
    from uuid import uuid4

    _inject_critic(monkeypatch)
    wf = str(uuid4())
    sup, config = _open(wf)
    state = HydraState(workflow_id=wf, root_goal="no squad results",
                       phase="synthesis")
    sup.update_state(config, state.model_dump(mode="json"), as_node="judge_per_squad")

    rc, payload = _finalize(wf)

    assert rc == 0, payload
    assert payload["status"] == "finalized"
    assert payload["phase"] == "done"
    assert payload["decision_record_id"]
    final = _state(wf)
    record = _record(final, "hydra")
    # Only judge_synthesis verdicts: node_judge_per_squad added none.
    assert {str(v.get("target_envelope_id")) for v in final.verdicts} == {str(record["id"])}


# -- operator override of a judge gate ---------------------------------------

def _resume_cli(monkeypatch, wf: str, *extra: str) -> None:
    """The real resume path: `hydra resume <wf> ... --gate-only` through argv."""
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", "ab" * 32)
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "operator@example.com")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["--project", str(HYDRA_ROOT), "resume", wf, *extra])
    assert rc == 0, buf.getvalue()


def _records(state: HydraState) -> list[dict]:
    return [e for e in state.envelopes
            if e.get("type") == "DECISION_RECORD"
            and e.get("origin_squad") == "hydra"]


@pytest.mark.parametrize("approve", [
    ("--action", "approve", "--option", "approve_override", "--gate-only"),
    ("--action", "approve", "--gate-only"),  # what /hydra:approve sends
])
def test_approved_fail_gate_does_not_reopen_and_finalize_completes(
        hermetic, monkeypatch, approve) -> None:
    _inject_critic(monkeypatch, "fail")
    wf, _tasks = _seed_workflow()
    _rc, payload = _finalize(wf)
    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["gate_node"] == "judge_per_squad"
    # Later judge passes (the synthesis judge) are clean.
    _inject_critic(monkeypatch, "pass")

    seen: list[list[str]] = []
    # One gate per failing envelope; each is approved once and never returns.
    for _ in range(len(_tasks) + 1):
        if payload["status"] != "pending_hitl":
            break
        covered = payload["pending_hitl"]["verdict_ids"]
        assert covered and covered not in seen, (covered, seen)
        seen.append(covered)
        _resume_cli(monkeypatch, wf, *approve)
        _rc, payload = _finalize(wf)

    assert payload["status"] == "finalized", payload
    state = _state(wf)
    assert state.attended_finalized_record_id == payload["decision_record_id"]
    assert state.pending_hitl is None
    assert len(_records(state)) == 1


class _PerSquadCritic(_StubCritic):
    def __init__(self, outcomes: dict[str, str]) -> None:
        super().__init__()
        self.outcomes = outcomes

    def critique(self, **kw) -> dict[str, Any]:
        outcome = next(
            (o for squad, o in self.outcomes.items()
             if f"Attended {squad} task" in kw["artifact_text"]), "pass")
        return {**super().critique(**kw), "outcome": outcome}


def test_revise_on_another_result_survives_an_approved_fail_gate(
        hermetic, monkeypatch) -> None:
    critic = _PerSquadCritic({"executive": "fail", "garland": "revise"})
    monkeypatch.setattr(cli, "_finalize_critique_client", lambda _d: critic)
    wf, _tasks = _seed_workflow()
    _rc, payload = _finalize(wf)
    assert "FAIL" in payload["pending_hitl"]["summary"], payload
    _inject_critic(monkeypatch, "pass")

    _resume_cli(monkeypatch, wf, "--action", "approve", "--gate-only")
    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    assert "REVISE" in payload["pending_hitl"]["summary"], payload
    _resume_cli(monkeypatch, wf, "--action", "approve", "--gate-only")
    _rc, payload = _finalize(wf)
    assert payload["status"] == "finalized", payload


def test_rejected_fail_gate_never_finalizes(hermetic, monkeypatch) -> None:
    _inject_critic(monkeypatch, "fail")
    wf, _tasks = _seed_workflow()
    _rc, payload = _finalize(wf)
    assert payload["status"] == "pending_hitl", payload
    _inject_critic(monkeypatch, "pass")

    _resume_cli(monkeypatch, wf, "--action", "reject", "--gate-only")
    _rc, payload = _finalize(wf)

    assert payload["ok"] is False
    assert payload["status"] == "workflow_terminal", payload
    state = _state(wf)
    assert state.attended_finalized_record_id is None
    assert _records(state) == []


# -- skeleton provenance ------------------------------------------------------

def test_substantive_revise_after_a_skeleton_revise_gates(
        hermetic, monkeypatch) -> None:
    """Both verdicts are already on the checkpoint; only the first is one the
    engine recorded as its own skeleton."""
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()
    envelopes, _artifacts = cli._materialize_attended_results(_state(wf))
    executive = next(e for e in envelopes if e["origin_squad"] == "executive")
    skeleton = _claimed_skeleton_verdict(wf, executive["id"])
    substantive = _claimed_skeleton_verdict(wf, executive["id"])
    sup, config = _open(wf)
    sup.update_state(config, {
        "envelopes": envelopes, "verdicts": [skeleton, substantive],
        "skeleton_verdict_ids": [skeleton["id"]],
    }, as_node="judge_per_squad")

    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["verdict_ids"] == [substantive["id"]]


class _SpoofingCritic(_StubCritic):
    def critique(self, **kw) -> dict[str, Any]:
        return {**super().critique(**kw), "engine_skeleton": True,
                "score_json": {"quality": 4, "_skeleton": True}}


def test_spoofed_skeleton_from_a_critique_client_still_gates(
        hermetic, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_finalize_critique_client",
                        lambda _d: _SpoofingCritic("revise"))
    wf, _tasks = _seed_workflow()

    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["gate_node"] == "judge_per_squad"
    state = _state(wf)
    executive = str(_record(state, "executive")["id"])
    assert not [v for v in state.verdicts
                if str(v.get("target_envelope_id")) == executive
                and str(v["id"]) in state.skeleton_verdict_ids]


def test_engine_skeleton_revise_alone_opens_no_gate(
        hermetic, monkeypatch) -> None:
    from hydra_core.judge.dispatcher import NoOpCritiqueClient

    monkeypatch.setattr(cli, "_finalize_critique_client",
                        lambda _d: NoOpCritiqueClient(fixed_outcome="revise"))
    wf, _tasks = _seed_workflow()

    _rc, payload = _finalize(wf)

    assert payload["status"] == "finalized", payload
    state = _state(wf)
    executive = str(_record(state, "executive")["id"])
    mine = [str(v["id"]) for v in state.verdicts
            if str(v.get("target_envelope_id")) == executive]
    assert mine and set(mine) <= set(state.skeleton_verdict_ids)


def _claimed_skeleton_verdict(wf: str, envelope_id: str, **over) -> dict:
    """A critique-shaped payload that claims to be an engine skeleton."""
    from hydra_core.judge.schemas import JudgeVerdict

    raw = {
        "workflow_id": wf, "origin_squad": "hydra-judge",
        "target_envelope_id": envelope_id, "outcome": "revise",
        "rubric_id": "constitution-alignment@1", "judge_vendor": "codex",
        "critique_md": "Substantive: the change is incomplete.",
        "score_json": {"_skeleton": True}, "engine_skeleton": True, **over,
    }
    model = JudgeVerdict.model_validate(raw)
    assert "engine_skeleton" not in model.model_dump()
    return model.model_dump(mode="json")


@pytest.mark.parametrize("how", ["validated_model", "raw_dict"])
def test_verdict_read_from_state_cannot_claim_to_be_a_skeleton(
        hermetic, monkeypatch, how) -> None:
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()
    envelopes, _artifacts = cli._materialize_attended_results(_state(wf))
    executive = next(e for e in envelopes if e["origin_squad"] == "executive")
    verdict = _claimed_skeleton_verdict(wf, executive["id"])
    if how == "raw_dict":
        verdict["engine_skeleton"] = True
    sup, config = _open(wf)
    sup.update_state(config, {"envelopes": envelopes, "verdicts": [verdict]},
                     as_node="judge_per_squad")

    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["verdict_ids"] == [verdict["id"]]


# -- gates filed before `verdict_ids` existed ----------------------------------

def _legacy_fail_gate(monkeypatch) -> tuple[str, dict]:
    """A per-squad fail gate as the earlier engine filed it: no `verdict_ids`."""
    critic = _PerSquadCritic({"executive": "fail"})
    monkeypatch.setattr(cli, "_finalize_critique_client", lambda _d: critic)
    wf, _tasks = _seed_workflow()
    _rc, payload = _finalize(wf)
    assert payload["status"] == "pending_hitl", payload
    legacy = dict(payload["pending_hitl"])
    del legacy["verdict_ids"]
    assert legacy["summary"].startswith(
        "Per-squad judge FAIL on rubric constitution-alignment@1. Critique: ")
    sup, config = _open(wf)
    sup.update_state(config, {"pending_hitl": legacy})
    _inject_critic(monkeypatch, "pass")
    return wf, legacy


@pytest.mark.parametrize("option", [(), ("--option", "approve_override")])
def test_legacy_fail_gate_approval_does_not_reopen(
        hermetic, monkeypatch, option) -> None:
    wf, _legacy = _legacy_fail_gate(monkeypatch)

    _resume_cli(monkeypatch, wf, "--action", "approve", *option, "--gate-only")
    _rc, payload = _finalize(wf)

    assert payload["status"] == "finalized", payload
    state = _state(wf)
    assert "verdict_ids" not in state.hitl_history[-1]
    assert len(_records(state)) == 1


def test_legacy_approval_does_not_cover_a_later_fail(
        hermetic, monkeypatch) -> None:
    wf, legacy = _legacy_fail_gate(monkeypatch)
    _resume_cli(monkeypatch, wf, "--action", "approve", "--gate-only")
    state = _state(wf)
    later = _claimed_skeleton_verdict(
        wf, str(_record(state, "executive")["id"]), outcome="fail")
    sup, config = _open(wf)
    sup.update_state(config, {"verdicts": [later]})

    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["verdict_ids"] == [later["id"]]
    assert payload["pending_hitl"]["id"] != legacy["id"]


def test_legacy_coverage_excludes_verdicts_made_after_the_gate() -> None:
    from hydra_core.supervisor import _overridden_verdict_ids

    entry = {
        "reason": "policy_breach", "gate_node": "judge_per_squad",
        "resolution": "approve", "option": None,
        "summary": "Per-squad judge FAIL on rubric r@1. Critique: x",
        "created_at": "2026-01-01T12:00:00Z",
    }

    def fail(vid: str, at: str, rubric: str = "r@1") -> dict:
        return {"id": vid, "outcome": "fail", "rubric_id": rubric,
                "created_at": at}

    later = fail("later", "2026-01-01T12:00:01Z")
    assert _overridden_verdict_ids([entry], [later]) == set()
    shown = fail("shown", "2026-01-01T11:59:59Z")
    other = fail("other", "2026-01-01T11:00:00Z", rubric="q@1")
    second = fail("second", "2026-01-01T11:59:59Z")
    assert _overridden_verdict_ids([entry], [other, shown, second, later]) == {"shown"}
    synthesis = {**entry, "gate_node": "judge_synthesis",
                 "summary": "Judge verdict FAIL on rubric r@1. Critique: x"}
    assert _overridden_verdict_ids([synthesis], [shown, second, later]) == {"second"}
    assert _overridden_verdict_ids([{**entry, "verdict_ids": []}], [shown]) == set()


# -- missing or unreadable fields cover nothing --------------------------------

def _entry(**over) -> dict:
    return {
        "reason": "policy_breach", "gate_node": "judge_per_squad",
        "resolution": "approve", "option": None,
        "summary": "Per-squad judge FAIL on rubric r@1. Critique: x",
        "created_at": "2026-01-01T12:00:00Z",
        "resolved_at": "2026-01-02T00:00:00Z", **over,
    }


def _fail(vid: object = "v", at: object = "2026-01-01T11:00:00Z") -> dict:
    return {"id": vid, "outcome": "fail", "rubric_id": "r@1", "created_at": at}


def _covered(entry: dict, *verdicts: dict) -> set[str]:
    from hydra_core.supervisor import _overridden_verdict_ids

    return _overridden_verdict_ids([entry], list(verdicts))


_ABSENT = object()


@pytest.mark.parametrize("created_at", [
    _ABSENT, "", None, "not-a-time", "2026-01-01T12:00:00",
], ids=["missing", "empty", "null", "unparseable", "naive"])
def test_legacy_gate_without_a_filing_time_covers_nothing(created_at) -> None:
    entry = _entry(created_at=created_at)
    if created_at is _ABSENT:
        del entry["created_at"]
    unseen = _fail("unseen-later-failure", "2026-01-01T18:00:00Z")

    assert _covered(entry, unseen) == set()


@pytest.mark.parametrize("summary", [
    "Per-squad judge REVISE on 1 attended result(s). Critique: the earlier "
    "Per-squad judge FAIL on rubric r@1. was not addressed",
    "Judge verdict FAIL on rubric r@1. Critique: x",  # the other gate's words
], ids=["quoted-in-critique", "other-gate"])
def test_legacy_coverage_reads_only_the_gates_own_opening(summary) -> None:
    assert _covered(_entry(summary=summary), _fail()) == set()


@pytest.mark.parametrize("at", ["", "2026-01-01T11:00:00"], ids=["empty", "naive"])
def test_legacy_coverage_never_skips_past_a_failure_of_unknown_age(at) -> None:
    assert _covered(_entry(), _fail("shown", at), _fail("not-shown")) == set()


@pytest.mark.parametrize("vid", [None, "", "None"])
def test_legacy_coverage_of_an_id_less_verdict_is_empty(vid) -> None:
    assert _covered(_entry(), _fail(vid), _fail("not-shown")) == set()


@pytest.mark.parametrize("listed", [[None, "None", ""], "abc", 7],
                         ids=["id-less", "string", "number"])
def test_unusable_verdict_ids_cover_nothing(listed) -> None:
    assert _covered(_entry(verdict_ids=listed), _fail()) == set()


@pytest.mark.parametrize("option", [
    _ABSENT, "", "Reject", "acknowledge", "accept_partial",
], ids=["missing", "empty", "Reject", "acknowledge", "accept_partial"])
def test_only_a_recorded_override_option_overrides(option) -> None:
    entry = _entry(option=option, verdict_ids=["v"])
    if option is _ABSENT:
        del entry["option"]

    assert _covered(entry, _fail()) == set()


@pytest.mark.parametrize("over", [
    {"reason": "over_budget"}, {"reason": None},
    {"gate_node": "postcheck"}, {"gate_node": None},
    {"resolution": "reject"}, {"resolution": None},
    {"option": "abort"},
])
def test_non_judge_resolutions_override_nothing(over) -> None:
    assert _covered(_entry(verdict_ids=["v"], **over), _fail()) == set()


@pytest.mark.parametrize("rubric", [
    "constitution-alignment@1",  # the rubric the gate's shown verdict failed
    "financial-hardcoding@1",    # the shown verdict is gone: only the later one
], ids=["shown-still-in-state", "only-the-later-one"])
@pytest.mark.parametrize("created_at", [_ABSENT, ""], ids=["missing", "empty"])
def test_legacy_gate_without_filing_time_keeps_the_later_fail_gating(
        hermetic, monkeypatch, rubric, created_at) -> None:
    """Real resume CLI: a failure recorded after the gate was filed, but before
    it was approved, must still be in front of the operator."""
    wf, legacy = _legacy_fail_gate(monkeypatch)
    target = str(_record(_state(wf), "executive")["id"])
    legacy["summary"] = legacy["summary"].replace(
        "constitution-alignment@1", rubric)
    if created_at is _ABSENT:
        del legacy["created_at"]
    else:
        legacy["created_at"] = created_at
    later = _claimed_skeleton_verdict(
        wf, target, outcome="fail", rubric_id=rubric)
    sup, config = _open(wf)
    sup.update_state(config, {"pending_hitl": legacy, "verdicts": [later]})

    _resume_cli(monkeypatch, wf, "--action", "approve", "--gate-only")
    _rc, payload = _finalize(wf)

    assert payload["status"] == "pending_hitl", payload
    state = _state(wf)
    fails = {str(v["id"]) for v in state.verdicts
             if v.get("outcome") == "fail"
             and str(v.get("target_envelope_id")) == target}
    assert later["id"] in fails
    # The approval covered nothing, so every failure is in front of them again.
    assert set(payload["pending_hitl"]["verdict_ids"]) == fails
    assert state.attended_finalized_record_id is None


def _finalize_with_verdicts(monkeypatch, *overrides: dict, **state) -> dict:
    """Finalize with verdicts already in state on the executive result. A None
    override removes that key, as a damaged checkpoint would."""
    _inject_critic(monkeypatch)
    wf, _tasks = _seed_workflow()
    envelopes, _artifacts = cli._materialize_attended_results(_state(wf))
    executive = next(e for e in envelopes if e["origin_squad"] == "executive")
    verdicts = []
    for over in overrides:
        verdict = _claimed_skeleton_verdict(wf, executive["id"])
        verdict.update(over)
        verdicts.append({k: v for k, v in verdict.items() if v is not None})
    sup, config = _open(wf)
    sup.update_state(
        config, {"envelopes": envelopes, "verdicts": verdicts, **state},
        as_node="judge_per_squad")
    _rc, payload = _finalize(wf)
    return payload


def test_fail_with_no_rubric_gates(hermetic, monkeypatch) -> None:
    payload = _finalize_with_verdicts(
        monkeypatch, {"outcome": "fail", "rubric_id": None})

    assert payload["status"] == "pending_hitl", payload
    assert len(payload["pending_hitl"]["verdict_ids"]) == 1


def test_gate_never_records_an_id_less_verdict(hermetic, monkeypatch) -> None:
    payload = _finalize_with_verdicts(
        monkeypatch, {"outcome": "fail", "id": None})

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["verdict_ids"] == []


def test_gate_with_no_target_covers_nothing(hermetic, monkeypatch) -> None:
    over = {"outcome": "fail", "target_envelope_id": None}
    payload = _finalize_with_verdicts(monkeypatch, over, over)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["verdict_ids"] == []


def test_id_less_skeleton_record_does_not_hide_an_id_less_revise(
        hermetic, monkeypatch) -> None:
    payload = _finalize_with_verdicts(
        monkeypatch, {"id": None}, skeleton_verdict_ids=["None"])

    assert payload["status"] == "pending_hitl", payload
    assert "REVISE" in payload["pending_hitl"]["summary"], payload


# -- rubrics the severity check cannot classify --------------------------------

_UNCLASSIFIABLE = [
    "   ", 7, ["x"], "unknown@1", " constitution-alignment@1", "",
]
_UNCLASSIFIABLE_IDS = [
    "blank", "number", "list", "unregistered", "unstripped", "empty"]


@pytest.mark.parametrize("rubric", _UNCLASSIFIABLE, ids=_UNCLASSIFIABLE_IDS)
def test_stored_fail_with_unclassifiable_rubric_gates(
        hermetic, monkeypatch, rubric) -> None:
    payload = _finalize_with_verdicts(
        monkeypatch, {"outcome": "fail", "rubric_id": rubric})

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["gate_node"] == "judge_per_squad"
    assert len(payload["pending_hitl"]["verdict_ids"]) == 1
    assert payload["pending_hitl"]["options"] == ["approve_override", "reject"]


def test_stored_fail_on_a_registered_low_severity_rubric_does_not_gate(
        hermetic, monkeypatch) -> None:
    payload = _finalize_with_verdicts(
        monkeypatch, {"outcome": "fail", "rubric_id": "brand-consistency@1"})

    assert payload["status"] == "finalized", payload


def _damage_fresh_verdicts(monkeypatch, origin: str, **damage) -> None:
    """Damage the verdicts the judge node gets back for one origin's results."""
    from hydra_core import supervisor

    real = supervisor.dispatch_judge_with_fallback

    def damaged(**kw):
        verdict, attempts = real(**kw)
        if kw["envelope"].get("origin_squad") == origin:
            verdict = verdict.model_copy(update=damage)
        return verdict, attempts

    monkeypatch.setattr(supervisor, "dispatch_judge_with_fallback", damaged)


def _fresh_gate(monkeypatch, gate: str, **damage) -> tuple[str, dict]:
    """Finalize into a fail gate at `gate` built from damaged fresh verdicts."""
    from uuid import uuid4

    if gate == "judge_per_squad":
        critic = _PerSquadCritic({"executive": "fail"})
        monkeypatch.setattr(cli, "_finalize_critique_client", lambda _d: critic)
        _damage_fresh_verdicts(monkeypatch, "executive", **damage)
        wf, _tasks = _seed_workflow()
    else:
        _inject_critic(monkeypatch, "fail")
        _damage_fresh_verdicts(monkeypatch, "hydra", **damage)
        wf = str(uuid4())
        sup, config = _open(wf)
        sup.update_state(config, HydraState(
            workflow_id=wf, root_goal="no squad results",
            phase="synthesis").model_dump(mode="json"), as_node="judge_per_squad")
    _rc, payload = _finalize(wf)
    return wf, payload


_GATES = ["judge_per_squad", "judge_synthesis"]


@pytest.mark.parametrize("gate", _GATES)
@pytest.mark.parametrize("rubric", [["x"], "unknown@1"],
                         ids=["list", "unregistered"])
def test_fresh_fail_with_unclassifiable_rubric_gates(
        hermetic, monkeypatch, gate, rubric) -> None:
    _wf, payload = _fresh_gate(monkeypatch, gate, rubric_id=rubric)

    assert payload["status"] == "pending_hitl", payload
    assert payload["pending_hitl"]["gate_node"] == gate
    assert payload["pending_hitl"]["options"] == ["approve_override", "reject"]


# -- a gate that covers nothing can only be rejected ---------------------------

def _uncoverable_gate(monkeypatch, kind: str) -> tuple[str, dict]:
    if kind == "judge_synthesis":
        return _fresh_gate(monkeypatch, kind, id=None)
    outcome = "fail" if kind == "per_squad_fail" else "revise"
    payload = _finalize_with_verdicts(
        monkeypatch, {"outcome": outcome, "id": None})
    return str(payload["pending_hitl"]["workflow_id"]), payload


@pytest.mark.parametrize(
    "kind", ["per_squad_fail", "attended_revise", "judge_synthesis"])
def test_uncoverable_gate_offers_only_reject_and_rejecting_ends_the_run(
        hermetic, monkeypatch, kind) -> None:
    wf, payload = _uncoverable_gate(monkeypatch, kind)

    assert payload["status"] == "pending_hitl", payload
    gate = payload["pending_hitl"]
    assert gate["verdict_ids"] == []
    assert gate["options"] == ["reject"]
    assert gate["default_option"] == "reject"
    assert "cannot be overridden" in gate["summary"]
    assert "re-run" in gate["summary"]

    _resume_cli(monkeypatch, wf, "--action", "reject", "--gate-only")
    for _ in range(2):  # no loop: the same terminal answer every time
        _rc, payload = _finalize(wf)
        assert payload["status"] == "workflow_terminal", payload
    state = _state(wf)
    assert state.phase == "surfaced"
    assert state.pending_hitl is None
    assert state.attended_finalized_record_id is None

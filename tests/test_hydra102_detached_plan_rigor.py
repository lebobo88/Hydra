"""Hydra#102: a detached, non-trivial run with no approved plan parks on a
`plan_required` HITL instead of being forced to trivial rigor and executed."""
from __future__ import annotations

import json
import re
import shlex
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hydra_core import cli
from hydra_core.schemas import HITLRequest, validate_envelope
from hydra_core.squad_node import SquadResult
from hydra_core.state import HydraState, TaskState

pytest.importorskip("langgraph")

from hydra_core.supervisor import (  # noqa: E402
    build_supervisor,
    close_supervisor,
    materialise_plan_steps,
)

HYDRA_ROOT = Path(__file__).resolve().parents[1]

GOAL = (
    "Refactor the billing pipeline for full correctness and rollback safety "
    "across every service " * 2
).strip()


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HYDRA_CHECKPOINT_DB", str(tmp_path / "checkpoints.db"))
    root = tmp_path / "proj"
    for slug in ("engineering", "planning"):
        shutil.copytree(HYDRA_ROOT / "squads" / slug, root / "squads" / slug)
    shutil.copy(HYDRA_ROOT / "CONSTITUTION.md", root / "CONSTITUTION.md")
    return root


class _RecordingDispatcher:
    """Offline stand-in for MCPStdioDispatcher. Records every call."""

    live_execution = False
    allow_offline_mcp_dispatch = True

    def __init__(self, *_a, calls: list | None = None, **_k):
        self.calls = calls if calls is not None else []

    def call_mcp(self, server, tool, args, *, squad_id=None):
        self.calls.append((server, tool))
        return {"status": "done", "result": {}}

    def spawn_subprocess(self, *a, **_k):
        self.calls.append(("subprocess", a))
        return {"status": "done"}

    def emit_claude_prompt(self, prompt, agent=None):
        self.calls.append(("prompt", agent))
        return {"status": "host_pickup_required"}

    def invoke_claude_skill(self, skill, args):
        self.calls.append(("skill", skill))
        return {"status": "host_pickup_required"}

    def set_squad_packs(self, packs):
        pass


def _squad_calls(calls: list) -> list:
    """Everything except TheEights bookkeeping (attest / hitl / audit)."""
    return [c for c in calls if c[0] != "eights"]


@pytest.fixture
def executed(monkeypatch) -> list:
    """Records every squad task that reaches execution."""
    seen: list = []

    def _fake_execute(state, pack, payload, dispatcher):
        seen.append((pack.slug, payload.objective))
        return SquadResult(envelopes=[], artifacts=[], status="done")

    monkeypatch.setattr("hydra_core.supervisor.execute_squad", _fake_execute)
    return seen


@pytest.fixture
def fleet_calls(monkeypatch) -> list:
    seen: list = []

    def _fake_fleet(*a, **k):
        seen.append((a, k))
        return [], []

    monkeypatch.setattr("hydra_core.supervisor.dispatch_fleet", _fake_fleet)
    return seen


def _state(**kw) -> HydraState:
    kw.setdefault("root_goal", GOAL)
    kw.setdefault("selected_squads", ["engineering"])
    kw.setdefault("target_repo_id", "hydra")
    return HydraState(**kw)


def _run(project: Path, state: HydraState, **build_kw):
    """Drive a fresh workflow on the compiled graph; return (values, next)."""
    build_kw.setdefault("execution_mode", "detached")
    calls: list = []
    sup = build_supervisor(project_root=project,
                           dispatcher=_RecordingDispatcher(calls=calls), **build_kw)
    config = {"configurable": {"thread_id": str(state.workflow_id)}}
    try:
        sup.invoke(state, config=config)
        snap = sup.get_state(config)
        return HydraState.model_validate(snap.values), tuple(snap.next or ()), calls
    finally:
        close_supervisor(sup)


def _assert_parked(final: HydraState) -> None:
    assert final.phase == "surfaced"
    assert final.pending_hitl["reason"] == "plan_required"
    assert final.pending_hitl["gate_node"] == "planner"
    assert final.pending_hitl["options"] == ["abort"]
    assert not [t for t in final.tasks if t.owner_squad == "planning"]
    assert final.plan_status != "authoring"


def test_detached_run_live_nontrivial_without_plan_surfaces_plan_required_and_dispatches_nothing(
    project, monkeypatch, capsys, executed, fleet_calls,
):
    calls: list = []
    monkeypatch.setattr("hydra_core.detached_policy.decide_detached",
                        lambda **_kw: SimpleNamespace(allowed=True))
    monkeypatch.setattr("hydra_core.dispatcher.MCPStdioDispatcher",
                        lambda *a, **k: _RecordingDispatcher(calls=calls))
    monkeypatch.setattr("hydra_core.judge.MCPCritiqueClient",
                        lambda **_k: None)

    wf = str(uuid4())
    rc = cli.main(["--project", str(project), "run", GOAL, "--live",
                   "--squad", "engineering", "--repo", "hydra",
                   "--budget", "50", "--workflow-id", wf])

    assert rc == 0
    out = capsys.readouterr().out
    body = json.loads(out[out.index("{"):])
    assert body["phase"] == "surfaced", body
    assert body["pending_hitl"]["reason"] == "plan_required"
    assert body["pending_hitl"]["plan_rigor"] != "trivial"
    assert body["pending_hitl"]["plan_rigor_source"] != "forced_trivial_no_host"
    assert not [t for t in body["tasks"] if t["squad"] == "planning"]
    assert executed == []
    assert fleet_calls == []
    assert _squad_calls(calls) == []


def test_detached_resume_live_with_approved_plan_proceeds(project, executed):
    """Attended planning to an approved plan, then a detached resume."""
    _wf, config = _plan_attended_to_plan_gate(project)

    executed.clear()
    detached = build_supervisor(project_root=project,
                                dispatcher=_RecordingDispatcher(),
                                execution_mode="detached")
    try:
        gated = HydraState.model_validate(detached.get_state(config).values)
        resolved = {"gate_node": "plan_gate", "resolution": "approve",
                    "option": None, "plan_revision": gated.plan_revision}
        patch = materialise_plan_steps(gated, approved_resolution=True)
        patch.update({"pending_hitl": None, "hitl_history": [resolved]})
        detached.update_state(config, patch)
        detached.invoke(None, config=config)
        final = HydraState.model_validate(detached.get_state(config).values)
    finally:
        close_supervisor(detached)

    assert final.plan_status == "approved"
    assert executed == [("engineering", "planned step alpha")]
    assert (final.pending_hitl or {}).get("reason") != "plan_required"


def _plan_attended_to_plan_gate(project: Path):
    """Plan GOAL attended and ingest a PLAN; return (workflow_id, config)."""
    from hydra_core.ingest import dispatch_ingested_envelopes

    state = _state()
    wf = state.workflow_id
    config = {"configurable": {"thread_id": str(wf)}}
    attended = build_supervisor(project_root=project,
                                dispatcher=cli._NullDispatcher())
    try:
        attended.invoke(state, config=config)
        parked = HydraState.model_validate(attended.get_state(config).values)
        assert parked.plan_status == "authoring"
        plan = {
            "id": str(uuid4()), "type": "PLAN", "origin_squad": "planning",
            "target_squad": "hydra", "workflow_id": str(wf),
            "rigor": "standard", "goal_restatement": "ship", "summary": "ship",
            "plan_revision": 1,
            "steps": [{"step_id": "a", "target_squad": "engineering",
                       "envelope_type": "DEV_TASK",
                       "description": "planned step alpha", "depends_on": []}],
        }
        project_dispatcher = type("_D", (), {"project_root": project})()
        outcome = dispatch_ingested_envelopes(
            parked, [plan], packs=_packs(project), dispatcher=project_dispatcher)
        assert outcome.plan_patch, [vars(i) for i in outcome.items]
        cli._reenter_graph_after_dispatch(attended, config, outcome.plan_patch)
        assert tuple(attended.get_state(config).next) == ("plan_gate",)
    finally:
        close_supervisor(attended)
    return wf, config


def _checkpoint(project: Path, config: dict):
    sup = build_supervisor(project_root=project, dispatcher=cli._NullDispatcher())
    try:
        snap = sup.get_state(config)
        return HydraState.model_validate(snap.values), tuple(snap.next or ())
    finally:
        close_supervisor(sup)


def _cli_body(capsys, project: Path, argv: list) -> dict:
    capsys.readouterr()
    assert cli.main(["--project", str(project), *argv]) == 0
    out = capsys.readouterr().out
    return json.loads(out[out.index("{"):])


@pytest.fixture
def live_cli(monkeypatch) -> list:
    """Detached CLI runs are allowed and talk to the recording dispatcher."""
    calls: list = []
    monkeypatch.setenv("HYDRA_ALLOW_DETACHED", "1")
    monkeypatch.delenv("HYDRA_OPERATOR_ID", raising=False)
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)
    monkeypatch.setattr("hydra_core.dispatcher.MCPStdioDispatcher",
                        lambda *a, **k: _RecordingDispatcher(calls=calls))
    monkeypatch.setattr("hydra_core.judge.MCPCritiqueClient",
                        lambda **_k: None)
    return calls


def _park_abort_and_plan(project: Path, capsys, executed: list):
    """Everything before execution: park detached, abort, plan attended.

    Returns (advertised command as argv, planned workflow id, config).
    """
    parked_wf = str(uuid4())
    body = _cli_body(capsys, project, [
        "run", GOAL, "--live", "--squad", "engineering", "--repo", "hydra",
        "--budget", "50", "--workflow-id", parked_wf])
    assert body["pending_hitl"]["reason"] == "plan_required"
    next_action = body["pending_hitl"]["next_action"]

    body = _cli_body(capsys, project,
                     ["resume", parked_wf, "--action", "reject"])
    assert body["gate_node"] == "planner"
    assert body["phase"] == "surfaced"

    wf, config = _plan_attended_to_plan_gate(project)
    gated, nxt = _checkpoint(project, config)
    assert nxt == ("plan_gate",)
    assert gated.pending_hitl["reason"] == "plan_approval"
    executed.clear()

    commands = re.findall(r"`(hydra [^`]+)`", next_action)
    assert len(commands) == 1, next_action
    argv = shlex.split(commands[0].replace("<planned_wf>", str(wf)))[1:]
    return argv, str(wf), config


def test_advertised_unpark_sequence_executes_the_approved_plan(
    project, capsys, executed, live_cli,
):
    argv, wf, config = _park_abort_and_plan(project, capsys, executed)

    _cli_body(capsys, project, argv)

    final, _nxt = _checkpoint(project, config)
    assert final.plan_status == "approved"
    assert executed == [("engineering", "planned step alpha")]
    assert argv == ["resume", wf, "--action", "approve", "--live"]


@pytest.mark.parametrize("later_action", ["approve", "force-dispatch"])
def test_attended_approval_first_leaves_detached_resume_nothing_to_run(
    project, capsys, monkeypatch, executed, live_cli, later_action,
):
    """Why next_action says not to approve attended first."""
    _argv, wf, config = _park_abort_and_plan(project, capsys, executed)
    # An attended (gate-only) approval needs a known operator identity.
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "test-operator")
    monkeypatch.setenv("HYDRA_OPERATOR_KEY", "test-key-material")

    body = _cli_body(capsys, project,
                     ["resume", wf, "--action", "approve", "--gate-only"])
    assert body["graph_reentered"] is False
    approved, nxt = _checkpoint(project, config)
    assert approved.plan_status == "approved"
    assert nxt == ()

    body = _cli_body(capsys, project,
                     ["resume", wf, "--action", later_action, "--live"])
    assert body["resumed"] is False
    assert body["reason"] == "no_pending_gate"
    assert executed == []


def _packs(project: Path):
    from hydra_core.squad_loader import discover_squads
    return discover_squads(project)


def test_detached_planner_honours_approved_plan_status(project):
    sup = build_supervisor(project_root=project, dispatcher=_RecordingDispatcher(),
                           execution_mode="detached", force_pure_python=True)
    planner = dict(sup.steps)["planner"]
    for status in ("approved", "bypassed"):
        patch = planner(_state(plan_status=status, plan_rigor_override="standard"))
        assert patch.get("pending_hitl") is None, status
        assert patch["phase"] != "surfaced", status


def test_detached_fleet_nontrivial_surfaces_before_dispatch_fleet(
    project, executed, fleet_calls,
):
    state = _state(target_repo_id=None,
                   target_repo_ids=["agentsmith", "theeights"],
                   plan_rigor_override="standard")
    final, nxt, calls = _run(project, state)

    # Precondition: intake really pre-seeded the two fleet tasks.
    assert len([t for t in final.tasks if t.owner_squad == "engineering"]) == 2
    _assert_parked(final)
    assert nxt == ()
    assert fleet_calls == []
    assert executed == []
    assert _squad_calls(calls) == []


def test_detached_trivial_rigor_unchanged(project, executed):
    final, _nxt, _calls = _run(project, _state(plan_rigor_override="trivial"))
    assert (final.pending_hitl or {}).get("reason") != "plan_required"
    assert final.plan_rigor == "trivial"
    assert final.plan_rigor_source == "operator_flag"
    assert [s for s, _ in executed] == ["engineering"]


def test_no_checkpoint_still_forces_trivial(project, monkeypatch, executed):
    final, _nxt, _calls = _run(project, _state(plan_rigor_override="standard"),
                               force_trivial_plan_rigor=True)
    assert final.plan_rigor_source == "forced_trivial_no_host"
    assert (final.pending_hitl or {}).get("reason") != "plan_required"

    # HYDRA_PLAN_PHASE=0 never raises the gate either.
    monkeypatch.setenv("HYDRA_PLAN_PHASE", "0")
    final, _nxt, _calls = _run(project, _state(plan_rigor_override="standard"))
    assert (final.pending_hitl or {}).get("reason") != "plan_required"


def test_attended_nontrivial_still_seeds_planning(project, executed):
    final, _nxt, _calls = _run(project, _state(plan_rigor_override="standard"),
                               execution_mode="attended")
    assert len([t for t in final.tasks if t.owner_squad == "planning"]) == 1
    assert final.plan_status == "authoring"
    assert (final.pending_hitl or {}).get("reason") != "plan_required"


def test_plan_required_hitl_validates_and_next_action_present(project, executed):
    req = HITLRequest(workflow_id=uuid4(), origin_squad="hydra",
                      reason="plan_required", summary="s", options=["abort"])
    dumped = req.model_dump(mode="json")
    validate_envelope(dumped)
    with pytest.raises(Exception):
        validate_envelope({**dumped, "reason": "plan_required_typo"})

    # A downgrade recorded on the same pass is not lost by the early return.
    final, _nxt, _calls = _run(project, _state(plan_rigor_override="standard",
                                               risk_tolerance="high"))
    _assert_parked(final)
    hitl = final.pending_hitl
    for needle in ("--reject", "/hydra:run", "plan_gate", "do not approve",
                   "`hydra resume <planned_wf> --action approve --live`",
                   "HYDRA_ALLOW_DETACHED=1"):
        assert needle in hitl["next_action"], needle
    assert str(final.workflow_id) in hitl["next_action"]
    assert GOAL in hitl["summary"]
    assert [h.get("event") for h in final.hitl_history] == [
        "plan_rigor_override_downgrade"]


def test_resume_reject_closes_plan_required_park(project, executed, capsys):
    state = _state(plan_rigor_override="standard")
    final, _nxt, _calls = _run(project, state)
    _assert_parked(final)
    wf = str(state.workflow_id)

    assert cli.main(["--project", str(project), "resume", wf,
                     "--action", "reject"]) == 0
    out = capsys.readouterr().out
    body = json.loads(out[out.index("{"):])
    assert body["gate_node"] == "planner"
    assert body["phase"] == "surfaced"
    assert body["graph_reentered"] is False

    config = {"configurable": {"thread_id": wf}}
    sup = build_supervisor(project_root=project, dispatcher=cli._NullDispatcher())
    try:
        snap = sup.get_state(config)
        after = HydraState.model_validate(snap.values)
    finally:
        close_supervisor(sup)
    assert tuple(snap.next or ()) == ()
    assert after.pending_hitl is None
    assert after.phase == "surfaced"
    assert after.plan_status == "none"
    assert after.terminal_resolution["gate_node"] == "planner"
    assert executed == []


def test_workflow_launch_argv_reaches_the_guard(tmp_path, monkeypatch):
    """`hydra.workflow.launch` detaches `run --live` without `--no-checkpoint`,
    so it gets no forced trivial rigor."""
    from mcp_servers.hydra_control import server

    monkeypatch.setenv("HYDRA_ALLOW_DETACHED", "1")
    monkeypatch.setattr(server, "_HYDRA_ROOT", tmp_path)
    captured: list = []

    class _FakePopen:
        pid = 1

        def __init__(self, cmd, **_k):
            captured.extend(cmd)

    monkeypatch.setattr(server.subprocess, "Popen", _FakePopen)
    server._launch_run("g", squad=None, budget=None, workflow_id="wf-102")

    assert captured[:4] == [sys.executable, "-m", "hydra_core.cli", "run"]
    assert "--live" in captured
    assert "--no-checkpoint" not in captured

"""Hydra#114 step 1: plumb ``expects_no_changes`` end to end.

The flag is carried PlanStep/DevTask -> TaskState -> attended cursor. Finalize
behaviour is NOT keyed on it yet; these tests pin only the plumbing.
"""
from __future__ import annotations

import argparse
from uuid import uuid4

from hydra_core import host_bridge
from hydra_core.schemas import DevTask, PlanStep
from hydra_core.state import HydraState, TaskState
from hydra_core.supervisor import materialise_plan_steps

from tests.test_host_bridge import FakeDispatcher
from tests.test_p5b_plan_lifecycle import _minimal_plan_dict


def test_planstep_and_devtask_default_expects_no_changes_false():
    step = PlanStep(step_id="a", target_squad="engineering",
                    envelope_type="DEV_TASK", description="d")
    assert step.expects_no_changes is False, "HY114-PLUMB-SCHEMA: PlanStep default"
    dev = DevTask(workflow_id=uuid4(), origin_squad="x", owner="backend",
                  repo="r", branch="b", instructions="i")
    assert dev.expects_no_changes is False, "HY114-PLUMB-SCHEMA: DevTask default"

    step_d = step.model_dump(mode="json")
    step_d["expects_no_changes"] = True
    assert PlanStep.model_validate(step_d).expects_no_changes is True, \
        "HY114-PLUMB-SCHEMA: PlanStep round-trip"
    # True round trip: a PlanStep that ALREADY carries True is dumped and
    # validated again, and the flag must still be True.
    flagged = PlanStep(step_id="a", target_squad="engineering",
                       envelope_type="DEV_TASK", description="d",
                       expects_no_changes=True)
    again = PlanStep.model_validate(flagged.model_dump(mode="json"))
    assert again.expects_no_changes is True, \
        "HY114-PLUMB-SCHEMA: PlanStep dump/validate round-trip keeps True"
    dev_d = dev.model_dump(mode="json")
    dev_d["expects_no_changes"] = True
    assert DevTask.model_validate(dev_d).expects_no_changes is True, \
        "HY114-PLUMB-SCHEMA: DevTask round-trip"


def test_materialised_step_task_carries_expects_no_changes():
    wf = uuid4()
    plan = _minimal_plan_dict(wf, steps=[
        {"step_id": "a", "target_squad": "engineering", "envelope_type": "DEV_TASK",
         "description": "audit only", "depends_on": [], "expects_no_changes": True},
        {"step_id": "b", "target_squad": "engineering", "envelope_type": "DEV_TASK",
         "description": "real change", "depends_on": []},
    ])
    state = HydraState(
        root_goal="x", workflow_id=wf, plan_status="judged", plan_revision=1,
        plan_ref=plan, pending_hitl=None,
        hitl_history=[{"gate_node": "plan_gate", "resolution": "approve",
                       "option": None, "plan_revision": 1}],
    )
    tasks = {t.plan_step_id: t for t in materialise_plan_steps(state)["tasks"]}
    assert tasks["a"].expects_no_changes is True, "HY114-PLUMB-MATERIALISE: flagged step"
    assert tasks["b"].expects_no_changes is False, "HY114-PLUMB-MATERIALISE: sibling step"
    # A True flag must survive a dump/validate round trip (it is hidden only while False).
    again = TaskState.model_validate(tasks["a"].model_dump(mode="json"))
    assert again.expects_no_changes is True, "HY114-PLUMB-MATERIALISE: dump round trip"


def test_begin_stage_persists_expects_no_changes_on_cursor(tmp_path):
    def _cursor(**kw):
        res = host_bridge.begin_stage(
            FakeDispatcher(), workflow_id="wf-1", run_id="run-1",
            project_path=str(tmp_path), request_text="do it",
            project_root=str(tmp_path), **kw)
        return host_bridge.load_cursor(res["cursor_path"])

    assert _cursor(expects_no_changes=True)["expects_no_changes"] is True, \
        "HY114-PLUMB-CURSOR: flag True"
    assert _cursor()["expects_no_changes"] is False, "HY114-PLUMB-CURSOR: default"


def test_forwarded_devtask_carries_expects_no_changes(monkeypatch, tmp_path):
    """rlm-gaming emits a DEV_TASK with expects_no_changes=true; the supervisor's
    forwarded-DEV_TASK path must carry it onto the synthesised engineering task."""
    from hydra_core.supervisor import _PurePythonRunner, build_supervisor
    from tests import test_rlm_gaming_delegation as rg

    monkeypatch.setattr("hydra_core.squad_node.harvest_pp_run_artifacts",
                        lambda **_k: None)
    monkeypatch.setattr("hydra_core.supervisor.discover_squads",
                        lambda _root=None: dict(rg._FIXTURE_PACKS))
    rg._hermetic_repo(monkeypatch, tmp_path)

    class _Disp(rg._SkillToEngDispatcher):
        def invoke_claude_skill(self, skill, args):
            return {"status": "done", "summary": "designed",
                    "emitted_envelopes": [rg._dev_task_dict(expects_no_changes=True)]}

    runner = build_supervisor(project_root=rg.HYDRA_ROOT, dispatcher=_Disp(),
                              force_pure_python=True, force_trivial_plan_rigor=True)
    assert isinstance(runner, _PurePythonRunner)
    final = runner.invoke(
        HydraState(root_goal="Build fog of war", selected_squads=["rlm-gaming"]),
        stop_before="judge_per_squad")
    eng = [t for t in final.tasks if t.owner_squad == "engineering"]
    assert eng, "no forwarded engineering task synthesised"
    assert any(t.expects_no_changes is True for t in eng), "HY114-PLUMB-FORWARD"


def test_cli_passes_expects_no_changes_to_begin_stage(tmp_path, monkeypatch, capsys):
    from hydra_core import cli

    task = TaskState(owner_squad="engineering", description="audit only",
                     target_repo_id="hydra", expects_no_changes=True)
    state_val = HydraState(root_goal="audit only", tasks=[task])
    wf_id = str(state_val.workflow_id)

    agents_dir = tmp_path / "plugins" / "hydra" / "agents"
    agents_dir.mkdir(parents=True)
    for name in ["engineer.md", "judge-cross-vendor.md", "judge-same-vendor.md"]:
        (agents_dir / name).write_text("# stub\n")

    class _RecDisp:
        def call_mcp(self, server, tool, args, *, squad_id=None):
            if tool == "start_run":
                return {"status": "done", "result": {"run_id": "run-114"}}
            return {"status": "done", "result": {}}

        def set_squad_packs(self, packs):
            pass

    class _FakeSnap:
        values = state_val.model_dump(mode="json")

    class _FakeSup:
        def get_state(self, config):
            return _FakeSnap()

        def update_state(self, config, values):
            pass

    seen: list[dict] = []

    def _capture(*args, **kwargs):
        seen.append(kwargs)
        return {
            "status": "awaiting_host", "cursor_path": str(tmp_path / "c.json"),
            "state": "await_generate", "workflow_id": wf_id, "run_id": "run-114",
            "stage_id": "s1", "task_id": str(task.task_id),
            "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0,
            "host_action": {"call_key": "generate-0", "agent_type": "engineer",
                            "cwd": str(tmp_path), "prompt": "REQUEST: audit only"},
        }

    monkeypatch.setattr("hydra_core.cli._attended_live_dispatcher",
                        lambda *a, **k: _RecDisp())
    monkeypatch.setattr("hydra_core.supervisor.build_supervisor",
                        lambda **k: _FakeSup())
    monkeypatch.setattr("hydra_core.host_bridge.begin_stage", _capture)
    monkeypatch.setattr("hydra_core.squad_node._maybe_write_claude_shim",
                        lambda *a, **k: None)

    rc = cli._cmd_attended_step(argparse.Namespace(
        project=str(tmp_path), workflow_id=wf_id, verbose=False))
    capsys.readouterr()
    assert rc == 0
    assert seen, "begin_stage was not called"
    assert seen[0].get("expects_no_changes") is True, f"HY114-PLUMB-CLI: {seen[0]}"


# =========================================================================== #
# Hydra#114 step 2: _finalize three-way branch + the real done-id handoff.
# =========================================================================== #
import subprocess
from pathlib import Path

import pytest

from hydra_core import cli
from hydra_core.state import task_eligible_for_dispatch

from tests.test_host_bridge import _init_repo


def _hydra_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _judge_key() -> str:
    return "judge-run-114-stage-1-att-1-0"


def _g(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=False)


@pytest.fixture(autouse=True)
def _sync_smoke_pass(monkeypatch, tmp_path):
    monkeypatch.setenv("HYDRA_ATTENDED_SMOKE_MODE", "sync")
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wt-root"))
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("pass", "fake smoke pass"))


@pytest.fixture()
def traces(monkeypatch):
    seen: list[tuple[str, dict]] = []
    orig = host_bridge._trace

    def _rec(cursor, kind, payload):
        seen.append((kind, dict(payload)))
        return orig(cursor, kind, payload)

    monkeypatch.setattr(host_bridge, "_trace", _rec)
    return seen


def _open(tmp_path, *, expects_no_changes=True, disp=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    disp = disp or FakeDispatcher()
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-114", run_id="run-114",
        project_path=str(repo), request_text="audit only",
        project_root=str(repo), isolate=True,
        expects_no_changes=expects_no_changes)
    return repo, disp, res


def _to_judge(disp, res):
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "nothing to change"})
    assert res["state"] == "await_judge", res
    return res


def _judge(disp, res, outcome="pass"):
    return host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key=_judge_key(),
        result={"outcome": outcome, "judge_producer": "codex",
                "critique_md": "c"})


def _state_ab():
    a = TaskState(owner_squad="engineering", description="audit only",
                  expects_no_changes=True)
    b = TaskState(owner_squad="engineering", description="uses the audit",
                  depends_on=[str(a.task_id)])
    return HydraState(root_goal="x", tasks=[a, b]), a, b


def _next_state(state, res, a):
    done = cli._append_attended_done_id(
        list(state.attended_done_task_ids), res, a.task_id, heads_ok=True)
    completed = list(state.attended_completed_task_ids)
    if res.get("status") in ("complete", "surfaced", "aborted"):
        completed.append(str(a.task_id))
    return state.model_copy(update={
        "attended_done_task_ids": done, "attended_completed_task_ids": completed})


def test_expected_empty_stage_completes_and_unblocks_dependent(tmp_path, traces):
    repo, disp, res = _open(tmp_path)
    wt = res["host_action"]["cwd"]
    cursor_path = res["cursor_path"]
    res = _judge(disp, _to_judge(disp, res))
    assert res["status"] == "complete" and res["final_status"] == "complete", \
        f"HY114-A-COMPLETE: {res}"
    assert res["merge"]["merged"] is False, "HY114-A-REASON"
    assert res["merge"]["reason"] == "no_changes_expected", f"HY114-A-REASON: {res['merge']}"
    fr = [a for (_s, t, a, _q) in disp.calls if t == "finalize_run"]
    assert fr and fr[-1]["status"] == "complete", f"HY114-A-RUN-CLOSED: {fr}"
    cursor = host_bridge.load_cursor(cursor_path)
    assert cursor["teardown"] == {"worktree_removed": True, "branch_deleted": True,
                                  "error": None}, f"HY114-A-TEARDOWN: {cursor['teardown']}"
    assert not Path(wt).exists(), "HY114-A-TEARDOWN: worktree still on disk"
    assert _g(["branch", "--list", cursor["branch"]], repo).stdout.strip() == "", \
        "HY114-A-TEARDOWN: branch still listed"

    # The REAL handoff: no hand-filled done list.
    state, a, b = _state_ab()
    nxt = _next_state(state, res, a)
    assert task_eligible_for_dispatch(nxt, b) is True \
        and cli._next_engineering_task(nxt).task_id == b.task_id, \
        f"HY114-B-DISPATCHABLE: done={nxt.attended_done_task_ids}"


@pytest.mark.parametrize("how", ["error", "raise"])
def test_expected_empty_teardown_failure_keeps_stage_complete(
        tmp_path, monkeypatch, traces, how):
    def _fail(repo_root, branch):
        if how == "raise":
            raise RuntimeError("simulated branch -d crash")
        return {"deleted": False, "error": "simulated branch -d failure"}

    monkeypatch.setattr(host_bridge, "_remove_attended_branch", _fail)
    repo, disp, res = _open(tmp_path)
    cursor_path = res["cursor_path"]
    res = _judge(disp, _to_judge(disp, res))
    cursor = host_bridge.load_cursor(cursor_path)
    td = cursor["teardown"]
    assert res["status"] == "complete" and td["branch_deleted"] is False \
        and td["error"] and any(k == "attended.teardown_incomplete" for k, _p in traces), \
        f"HY114-TEARDOWN-FAIL: res={res.get('status')} td={td} traces={[k for k, _ in traces]}"


def test_expected_empty_smoke_fail_does_not_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("fail", "injected smoke failure"))
    repo, disp, res = _open(tmp_path)
    res = _judge(disp, _to_judge(disp, res))
    state, a, b = _state_ab()
    nxt = _next_state(state, res, a)
    assert res["final_status"] != "complete" \
        and str(a.task_id) not in cli._append_attended_done_id(
            [], res, a.task_id, heads_ok=True) \
        and task_eligible_for_dispatch(nxt, b) is False, \
        f"HY114-SMOKE-FAIL: {res.get('status')} {res.get('final_status')}"


@pytest.mark.parametrize("outcome", ["revise", "fail"])
def test_expected_empty_judge_not_pass_does_not_complete(tmp_path, outcome):
    repo, disp, res = _open(tmp_path)
    res = _judge(disp, _to_judge(disp, res), outcome)
    state, a, b = _state_ab()
    nxt = _next_state(state, res, a)
    assert res["status"] != "complete" \
        and str(a.task_id) not in cli._append_attended_done_id(
            [], res, a.task_id, heads_ok=True) \
        and task_eligible_for_dispatch(nxt, b) is False, \
        f"HY114-JUDGE-NOT-PASS: {outcome} -> {res.get('status')}"


def test_expected_empty_stage_with_changes_surfaces_unmerged(tmp_path):
    repo, disp, res = _open(tmp_path)
    wt = res["host_action"]["cwd"]
    head_before = _g(["rev-parse", "HEAD"], repo).stdout.strip()
    Path(wt, "surprise.py").write_text("print('x')\n", encoding="utf-8")
    res = _judge(disp, _to_judge(disp, res))
    assert res["status"] == "surfaced" and res["merge"]["merged"] is False \
        and res["merge"]["reason"] == "unexpected_changes" \
        and not (repo / "surprise.py").exists() \
        and _g(["rev-parse", "HEAD"], repo).stdout.strip() == head_before, \
        f"HY114-UNEXPECTED: {res.get('status')} {res.get('merge')}"


def test_unflagged_empty_diff_surfaces_empty_diff(tmp_path):
    repo, disp, res = _open(tmp_path, expects_no_changes=False)
    cursor_path = res["cursor_path"]
    res = _judge(disp, _to_judge(disp, res))
    cursor = host_bridge.load_cursor(cursor_path)
    text = f"{res.get('error')} {cursor.get('error')}"
    assert res["status"] == "surfaced" and res["merge"]["reason"] == "empty_diff" \
        and "merge-back failed" not in text, \
        f"HY114-EMPTY-DIFF: {res.get('status')} {res.get('merge')} {text}"


def test_reconcile_path_marks_expected_empty_done(tmp_path, monkeypatch):
    """The production reconcile function (not just the helper) records A as
    done after a real expected-empty finalize, so B becomes dispatchable."""
    from hydra_core.supervisor import _PurePythonRunner, build_supervisor

    monkeypatch.setenv("HYDRA_CHECKPOINT_DB", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("HYDRA_EIGHTS_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv("HYDRA_EIGHTS_DEAD_LETTER", str(tmp_path / "dead"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    disp = FakeDispatcher()
    monkeypatch.setattr(cli, "_attended_live_dispatcher", lambda *a, **k: disp)
    state, a, b = _state_ab()
    res = host_bridge.begin_stage(
        disp, workflow_id=str(state.workflow_id), run_id="run-114",
        project_path=str(repo), request_text="audit only",
        project_root=str(_hydra_root()), task_id=str(a.task_id),
        isolate=True, expects_no_changes=True)
    cursor_path = res["cursor_path"]
    state = state.model_copy(update={
        "selected_squads": ["engineering"],
        "open_pp_runs": [{"run_id": "run-114", "project_path": str(repo)}]})
    sup = build_supervisor(project_root=_hydra_root(), dispatcher=disp)
    assert not isinstance(sup, _PurePythonRunner), "langgraph required"
    config = {"configurable": {"thread_id": str(state.workflow_id)}}
    sup.update_state(config, state.model_dump(mode="json"), as_node="judge_per_squad")

    res = _judge(disp, _to_judge(disp, res))
    assert res["status"] == "complete", res
    res, errs = cli._reconcile_attended_terminal_checkpoint(
        _hydra_root(), str(state.workflow_id), "run-114", _judge_key(), disp,
        cursor_path, res)
    after = HydraState.model_validate(sup.get_state(config).values)
    assert not errs and str(a.task_id) in after.attended_done_task_ids \
        and task_eligible_for_dispatch(after, b) is True \
        and cli._next_engineering_task(after).task_id == b.task_id, \
        f"HY114-RECONCILE: errs={errs} done={after.attended_done_task_ids}"


def test_expected_empty_byproducts_only_completes(tmp_path):
    """Ignored byproducts (host_bridge._BYPRODUCT_PATTERNS) are not changes."""
    repo, disp, res = _open(tmp_path)
    wt = Path(res["host_action"]["cwd"])
    (wt / ".harness").mkdir(exist_ok=True)
    (wt / ".harness" / "report.txt").write_text("byproduct\n", encoding="utf-8")
    (wt / "build.log").write_text("log\n", encoding="utf-8")
    res = _judge(disp, _to_judge(disp, res))
    assert res["status"] == "complete" and res["merge"]["merged"] is False \
        and res["merge"]["reason"] == "no_changes_expected", \
        f"HY114-BYPRODUCT: {res.get('status')} {res.get('merge')}"


def _read_text(rel: str) -> str:
    return (_hydra_root() / rel).read_text(encoding="utf-8")


def test_plan_docs_require_expects_no_changes_on_verification_steps():
    skill = _read_text("plugins/hydra/skills/plan/SKILL.md")
    cov = _read_text("covenant/plan-author.cov")
    agent = _read_text("plugins/hydra/agents/plan-author.md")
    assert "expects_no_changes" in skill, "HY114-DOC-SKILL: field missing from SKILL.md"
    assert "no_changes_expected" in skill and "empty_diff" in skill, \
        "HY114-DOC-SKILL: finalize outcomes missing from SKILL.md"
    assert "expects_no_changes" in cov, "HY114-DOC-COV: rule missing from plan-author.cov"
    assert "expects_no_changes" in agent, \
        "HY114-DOC-AGENT: generated plan-author.md not regenerated"

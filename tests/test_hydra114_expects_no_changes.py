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

"""Hydra#230 (A)+(B): target_branch/base_sha schema validation + propagation."""
from __future__ import annotations

import argparse
from uuid import uuid4

import pytest
from pydantic import ValidationError

from hydra_core.schemas import DevTask, PlanStep
from hydra_core.state import HydraState, TaskState
from hydra_core.supervisor import materialise_plan_steps

from tests.test_p5b_plan_lifecycle import _minimal_plan_dict

short_hex = "abcdef1"
full_hex = "0123456789abcdef" * 2 + "01234567"


def _step(**kw):
    return PlanStep(step_id="a", target_squad="engineering",
                    envelope_type="DEV_TASK", description="d", **kw)


def _dev(**kw):
    return DevTask(workflow_id=uuid4(), origin_squad="x", owner="backend",
                   repo="r", branch="b", instructions="i", **kw)


@pytest.mark.parametrize("make", [_step, _dev])
@pytest.mark.parametrize("bad", ["abc12", "zzzzzzz", "a" * 41])
def test_base_sha_rejects_malformed(make, bad):
    with pytest.raises(ValidationError):
        make(base_sha=bad)


@pytest.mark.parametrize("make", [_step, _dev])
def test_base_sha_accepts_valid_and_defaults_none(make):
    assert make().target_branch is None and make().base_sha is None
    assert len(full_hex) == 40
    assert make(base_sha=short_hex).base_sha == short_hex
    assert make(base_sha=full_hex, target_branch="main").base_sha == full_hex


def test_planstep_dump_hides_none_pin_and_roundtrips_set():
    assert "target_branch" not in _step().model_dump(mode="json")
    assert "base_sha" not in _step().model_dump(mode="json")
    s = _step(target_branch="main", base_sha=short_hex)
    again = PlanStep.model_validate(s.model_dump(mode="json"))
    assert (again.target_branch, again.base_sha) == ("main", short_hex)


def test_taskstate_dump_hides_none_pin():
    t = TaskState(owner_squad="engineering", description="d")
    d = t.model_dump(mode="json")
    assert "target_branch" not in d and "base_sha" not in d
    t2 = TaskState(owner_squad="engineering", description="d",
                   target_branch="main", base_sha=short_hex)
    again = TaskState.model_validate(t2.model_dump(mode="json"))
    assert (again.target_branch, again.base_sha) == ("main", short_hex)


def test_materialise_copies_pin_onto_taskstate():
    wf = uuid4()
    plan = _minimal_plan_dict(wf, steps=[
        {"step_id": "a", "target_squad": "engineering", "envelope_type": "DEV_TASK",
         "description": "pinned", "depends_on": [],
         "target_branch": "release", "base_sha": short_hex},
        {"step_id": "b", "target_squad": "engineering", "envelope_type": "DEV_TASK",
         "description": "unpinned", "depends_on": []},
    ])
    state = HydraState(
        root_goal="x", workflow_id=wf, plan_status="judged", plan_revision=1,
        plan_ref=plan, pending_hitl=None,
        hitl_history=[{"gate_node": "plan_gate", "resolution": "approve",
                       "option": None, "plan_revision": 1}],
    )
    tasks = {t.plan_step_id: t for t in materialise_plan_steps(state)["tasks"]}
    assert (tasks["a"].target_branch, tasks["a"].base_sha) == ("release", short_hex)
    assert (tasks["b"].target_branch, tasks["b"].base_sha) == (None, None)


def test_forwarded_devtask_copies_pin(monkeypatch, tmp_path):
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
                    "emitted_envelopes": [rg._dev_task_dict(
                        target_branch="release", base_sha=short_hex)]}

    runner = build_supervisor(project_root=rg.HYDRA_ROOT, dispatcher=_Disp(),
                              force_pure_python=True, force_trivial_plan_rigor=True)
    assert isinstance(runner, _PurePythonRunner)
    final = runner.invoke(
        HydraState(root_goal="Build fog of war", selected_squads=["rlm-gaming"]),
        stop_before="judge_per_squad")
    eng = [t for t in final.tasks if t.owner_squad == "engineering"]
    assert eng, "no forwarded engineering task synthesised"
    assert any((t.target_branch, t.base_sha) == ("release", short_hex) for t in eng)


def test_cli_step_passes_pin_to_begin_stage(tmp_path, monkeypatch, capsys):
    from hydra_core import cli

    task = TaskState(owner_squad="engineering", description="pinned",
                     target_repo_id="hydra", target_branch="release",
                     base_sha=short_hex)
    state_val = HydraState(root_goal="pinned", tasks=[task])
    wf_id = str(state_val.workflow_id)

    agents_dir = tmp_path / "plugins" / "hydra" / "agents"
    agents_dir.mkdir(parents=True)
    for name in ["engineer.md", "judge-cross-vendor.md", "judge-same-vendor.md"]:
        (agents_dir / name).write_text("# stub\n")

    class _RecDisp:
        def call_mcp(self, server, tool, args, *, squad_id=None):
            if tool == "start_run":
                return {"status": "done", "result": {"run_id": "run-230"}}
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
            "state": "await_generate", "workflow_id": wf_id, "run_id": "run-230",
            "stage_id": "s1", "task_id": str(task.task_id),
            "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0,
            "host_action": {"call_key": "generate-0", "agent_type": "engineer",
                            "cwd": str(tmp_path), "prompt": "REQUEST: pinned"},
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
    assert seen[0].get("target_branch") == "release", seen[0]
    assert seen[0].get("base_sha") == short_hex, seen[0]


# ---- retry: DevTask dump hiding + TaskState validation ----

def test_devtask_dump_hides_pins_while_none_and_roundtrips_when_set():
    d = _dev().model_dump(mode="json")
    assert "target_branch" not in d and "base_sha" not in d
    d2 = _dev(target_branch="main", base_sha=short_hex).model_dump(mode="json")
    assert d2["target_branch"] == "main" and d2["base_sha"] == short_hex
    back = DevTask.model_validate(d2)
    assert (back.target_branch, back.base_sha) == ("main", short_hex)


@pytest.mark.parametrize("bad", ["not-a-sha", "abc12", "a" * 41])
def test_taskstate_rejects_malformed_base_sha(bad):
    with pytest.raises(ValidationError):
        TaskState(owner_squad="engineering", description="d", base_sha=bad)


@pytest.mark.parametrize("good", [short_hex, full_hex, None])
def test_taskstate_accepts_valid_base_sha(good):
    t = TaskState(owner_squad="engineering", description="d", base_sha=good)
    assert t.base_sha == good


def test_cli_step_wrong_base_returns_1_and_persists_open_pp_runs(
        tmp_path, monkeypatch, capsys):
    from hydra_core import cli

    task = TaskState(owner_squad="engineering", description="pinned",
                     target_repo_id="hydra", target_branch="release",
                     base_sha=short_hex)
    state_val = HydraState(root_goal="pinned", tasks=[task])
    wf_id = str(state_val.workflow_id)
    agents_dir = tmp_path / "plugins" / "hydra" / "agents"
    agents_dir.mkdir(parents=True)
    for name in ["engineer.md", "judge-cross-vendor.md", "judge-same-vendor.md"]:
        (agents_dir / name).write_text("# stub\n")

    class _RecDisp:
        def call_mcp(self, server, tool, args, *, squad_id=None):
            if tool == "start_run":
                return {"status": "done", "result": {"run_id": "run-230"}}
            return {"status": "done", "result": {}}

        def set_squad_packs(self, packs):
            pass

    class _FakeSnap:
        values = state_val.model_dump(mode="json")

    updates: list[dict] = []

    class _FakeSup:
        def get_state(self, config):
            return _FakeSnap()

        def update_state(self, config, values):
            updates.append(values)

    refusal = {"status": "wrong_base", "state": "wrong_base",
               "reason": "wrong_branch",
               "expected": {"branch": "release", "base_sha": short_hex},
               "actual": {"branch": "other", "head_sha": "f" * 40}}
    monkeypatch.setattr("hydra_core.cli._attended_live_dispatcher",
                        lambda *a, **k: _RecDisp())
    monkeypatch.setattr("hydra_core.supervisor.build_supervisor",
                        lambda **k: _FakeSup())
    monkeypatch.setattr("hydra_core.host_bridge.begin_stage",
                        lambda *a, **k: dict(refusal))
    monkeypatch.setattr("hydra_core.squad_node._maybe_write_claude_shim",
                        lambda *a, **k: None)

    rc = cli._cmd_attended_step(argparse.Namespace(
        project=str(tmp_path), workflow_id=wf_id, verbose=False))
    out = capsys.readouterr().out
    assert rc == 1
    assert '"ok": false' in out and "wrong_branch" in out
    assert updates and "open_pp_runs" in updates[-1]
    assert updates[-1]["open_pp_runs"], "the open pp run must stay recorded"

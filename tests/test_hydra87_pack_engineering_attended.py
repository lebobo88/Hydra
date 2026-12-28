"""Hydra#87: engineering emitted by a pack on the attended submit path is
QUEUED for the attended step loop (``status="queued_attended"``) instead of
being driven headlessly inside the submit.

Real SQLite checkpoint (isolated), real attended step/submit commands, a
recording fake dispatcher. No daemon, network or CLI.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
from uuid import uuid4

import pytest

from hydra_core import cli
from hydra_core import ingest as ingest_mod
from hydra_core.governance import enforce_governance
from hydra_core.squad_loader import _coerce_pack
from hydra_core.state import HydraState, TaskState
from hydra_core.supervisor import (
    _all_tasks_deferred_to_host,
    _plan_authoring_parked,
    _PurePythonRunner,
    build_supervisor,
)

from tests.test_hydra70_async_smoke import FakeDispatcher, _init_repo

HYDRA_ROOT = Path(__file__).resolve().parents[1]
_EMAIL = "leak.me@evil.example"
_TYPES = ["DEV_TASK", "PRD", "ARCH_RFC"]


class _SkillPack:
    class _Agent:
        slug = "boardroom"
        authority = "gatekeeper"

    slug = "executive"
    name = "Executive"
    entrypoint = "agent-impersonation"
    agents = [_Agent()]
    gates: list = []


_ENG_PACK = _coerce_pack("engineering", {
    "name": "Engineering (fixture)",
    "entrypoint": "mcp",
    "accepts": ["PRD", "ARCH_RFC", "DEV_TASK", "HANDOFF"],
    "emits": ["DECISION_RECORD"],
    "invoke": {"mode": "pp_run", "project_path": "${project_root}"},
})
_PACKS = {"executive": _SkillPack(), "engineering": _ENG_PACK}


class _Recorder(FakeDispatcher):
    live_execution = True

    def call_mcp(self, server, tool, args, squad_id=None):
        if tool == "start_run":
            self.calls.append((server, tool, dict(args), squad_id))
            return {"status": "done", "result": {"run_id": str(uuid4())}}
        return super().call_mcp(server, tool, args, squad_id=squad_id)

    def set_squad_packs(self, packs):
        pass

    def names(self) -> list[tuple[str, str]]:
        return [(s, t) for s, t, _a, _q in self.calls]


def _envelope(etype: str, workflow_id, *, text: str) -> dict:
    d: dict = {
        "id": str(uuid4()),
        "type": etype,
        "workflow_id": str(workflow_id),
        "origin_squad": "executive",
        "target_squad": "engineering",
    }
    if etype == "DEV_TASK":
        d.update(owner="backend", repo="hydra", branch="main", instructions=text,
                 target_repo_id="hydra", pp_team="feature-team",
                 pp_profile="web", target_repo_subpath="sub",
                 expects_no_changes=True)
    elif etype == "PRD":
        d.update(source_goal_id=str(uuid4()), summary=text,
                 acceptance_criteria=[f"mail {_EMAIL} is masked"])
    else:
        d.update(risk_assessment=text, rollout_plan="ship behind a flag")
    return d


@pytest.fixture()
def hermetic(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CHECKPOINT_DB", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wt-root"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    (repo / "sub").mkdir()
    monkeypatch.setattr("hydra_core.repo_registry.resolve_repo_project_path",
                        lambda *a, **k: repo)
    monkeypatch.setattr("hydra_core.squad_loader.discover_squads",
                        lambda *a, **k: dict(_PACKS))
    monkeypatch.setattr("hydra_core.squad_node.harvest_pp_run_artifacts",
                        lambda **_k: None)
    return tmp_path


def _call(fn, **kw) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(argparse.Namespace(project=str(HYDRA_ROOT), verbose=False, **kw))
    out = buf.getvalue()
    assert rc == 0, out
    return json.loads(out)


def _seed(monkeypatch):
    """A workflow with one executive task whose squad cursor is open."""
    disp = _Recorder()
    monkeypatch.setattr(cli, "_attended_live_dispatcher", lambda *a, **k: disp)
    task = TaskState(owner_squad="executive", description="frame the decision")
    state = HydraState(root_goal="frame and build", tasks=[task],
                       selected_squads=["executive", "engineering"])
    sup = build_supervisor(project_root=HYDRA_ROOT, dispatcher=disp)
    assert not isinstance(sup, _PurePythonRunner), "langgraph required"
    config = {"configurable": {"thread_id": str(state.workflow_id)}}
    sup.update_state(config, state.model_dump(mode="json"), as_node="judge_per_squad")
    wf = str(state.workflow_id)
    opened = _call(cli._cmd_attended_step, workflow_id=wf)
    assert opened["state"] == "await_squad_agent", opened

    def snapshot() -> HydraState:
        return HydraState.model_validate(sup.get_state(config).values)

    return disp, wf, opened, snapshot


def _submit(tmp_path, wf, opened, envelopes) -> dict:
    result = tmp_path / f"result-{uuid4().hex}.json"
    result.write_text(json.dumps({"text": "decided", "cost_usd": 0.01,
                                  "emitted_envelopes": envelopes}),
                      encoding="utf-8")
    return _call(cli._cmd_attended_submit, workflow_id=wf, run_id=opened["run_id"],
                 call_key=opened["host_action"]["call_key"], result=str(result))


def _spy_execute_squad(monkeypatch) -> list:
    calls: list = []
    real = ingest_mod.execute_squad

    def _spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(ingest_mod, "execute_squad", _spy)
    return calls


@pytest.mark.parametrize("etype", _TYPES)
def test_attended_submit_queues_engineering_and_step_drives_it(
        hermetic, monkeypatch, etype):
    """AC1 + AC2 + AC4: one queued task with the envelope's fields, redacted;
    nothing executes during submit; the next step opens the engineer."""
    disp, wf, opened, snapshot = _seed(monkeypatch)
    executed = _spy_execute_squad(monkeypatch)
    env = _envelope(etype, wf, text=f"build the thing and notify {_EMAIL}")
    spent_before = snapshot().budget.spent_usd

    before = len(disp.calls)
    body = _submit(hermetic, wf, opened, [env])
    during_submit = disp.names()[before:]

    assert ("pp_harness", "start_run") not in during_submit, during_submit
    assert executed == []
    assert [i["status"] for i in body["ingest"]] == ["queued_attended"], body

    state = snapshot()
    eng = [t for t in state.tasks if t.owner_squad == "engineering"]
    assert len(eng) == 1, state.tasks
    task = eng[0]
    assert task.status == "queued_attended"
    assert task.envelope_type == etype
    assert str(task.envelope_id) == env["id"]
    assert task.target_repo_id == env.get("target_repo_id")
    assert task.pp_team == env.get("pp_team")
    assert task.pp_profile == env.get("pp_profile")
    assert task.target_repo_subpath == env.get("target_repo_subpath")
    assert task.expects_no_changes is env.get("expects_no_changes", False)
    assert str(task.task_id) in cli._attended_pending_task_ids(state)
    # Only the squad agent's own cost was charged; queueing is free.
    assert state.budget.spent_usd == pytest.approx(spent_before + 0.01)

    # AC4
    assert _EMAIL not in task.description and "[REDACTED]" in task.description
    assert _EMAIL not in " ".join(task.acceptance_criteria or [])
    stored = [e for e in state.envelopes if str(e.get("id")) == env["id"]]
    assert len(stored) == 1
    assert stored[0]["_ingested"] and stored[0]["_forwarded"]
    assert stored[0]["_task_id"] == str(task.task_id)
    for fld in ("instructions", "summary", "risk_assessment"):
        assert _EMAIL not in str(stored[0].get(fld, ""))

    # Without a repo on the envelope (PRD/ARCH_RFC) the workflow target wins.
    if task.target_repo_id is None:
        monkeypatch.setattr(cli, "_resolve_task_project_path",
                            lambda *a, **k: str(hermetic / "repo"))
    before = len(disp.calls)
    step = _call(cli._cmd_attended_step, workflow_id=wf)
    assert step["host_action"]["agent_type"] == "hydra:engineer", step
    starts = [a for s, t, a, _q in disp.calls[before:] if t == "start_run"]
    assert len(starts) == 1
    assert starts[0]["hydra_envelope_type"] == etype
    assert starts[0]["hydra_envelope_id"] == env["id"]
    assert _EMAIL not in starts[0]["request_text"]
    if etype == "ARCH_RFC":
        assert "ship behind a flag" in starts[0]["request_text"]


@pytest.mark.parametrize("etype", _TYPES)
def test_detached_dispatch_still_executes(monkeypatch, tmp_path, etype):
    """AC3: with attended=False the same envelope reaches execute_squad, so the
    AC2 detector is able to fail."""
    executed = _spy_execute_squad(monkeypatch)
    monkeypatch.setattr("hydra_core.squad_node.harvest_pp_run_artifacts",
                        lambda **_k: None)
    monkeypatch.setattr("hydra_core.repo_registry.resolve_repo_project_path",
                        lambda *a, **k: tmp_path)
    disp = _Recorder()
    state = HydraState(root_goal="x", target_repo_id="hydra")
    outcome = ingest_mod.dispatch_ingested_envelopes(
        state, [_envelope(etype, state.workflow_id, text="build it")],
        packs=_PACKS, dispatcher=disp, attended=False)

    assert len(executed) == 1
    assert ("pp_harness", "start_run") in disp.names()
    assert outcome.items[0].status != "queued_attended"


def test_resubmit_is_skipped_duplicate(hermetic, monkeypatch):
    """AC5: the claim is kept, so the same envelope id cannot queue twice.

    A resubmit of a fully reconciled submit returns the cached result without
    re-running ingest. Ingest runs again only on the repair path (the
    reconciled marker never landed); there the kept claim must answer."""
    disp, wf, opened, snapshot = _seed(monkeypatch)
    env = _envelope("DEV_TASK", wf, text="build it")

    def _engineering() -> int:
        return len([t for t in snapshot().tasks if t.owner_squad == "engineering"])

    _submit(hermetic, wf, opened, [env])
    cached = _submit(hermetic, wf, opened, [env])
    assert "ingest" not in cached, cached
    assert _engineering() == 1

    sup = build_supervisor(project_root=HYDRA_ROOT, dispatcher=disp)
    markers = snapshot().attended_checkpoint_reconciled
    sup.update_state({"configurable": {"thread_id": wf}},
                     {"attended_checkpoint_reconciled": {k: False for k in markers}})
    again = _submit(hermetic, wf, opened, [env])

    assert [i["status"] for i in again["ingest"]] == ["skipped_duplicate"], again
    assert _engineering() == 1
    assert env["id"] in ingest_mod.load_ingested_ids(HYDRA_ROOT, wf)


def test_queued_item_keeps_its_claim():
    item = ingest_mod.IngestItemResult(
        envelope_id="x", envelope_type="DEV_TASK", target="engineering",
        status="queued_attended")
    assert not cli._ingest_item_should_release_claim(item)


@pytest.mark.parametrize("etype", _TYPES)
def test_plan_barrier_wins_over_the_attended_queue(etype):
    state = HydraState(root_goal="x", plan_status="authoring")
    outcome = ingest_mod.dispatch_ingested_envelopes(
        state, [_envelope(etype, state.workflow_id, text="build it")],
        packs=_PACKS, dispatcher=_Recorder(), attended=True)

    assert [i.status for i in outcome.items] == ["deferred_to_host"]
    assert "plan_barrier_active" in outcome.items[0].detail
    assert outcome.new_tasks == [] and outcome.new_envelopes == []


def test_creative_brief_still_deferred_to_host_when_attended():
    """AC7."""
    garland = _coerce_pack("garland", {"name": "G", "entrypoint": "claude-skill",
                                       "accepts": ["CREATIVE_BRIEF"], "emits": []})
    state = HydraState(root_goal="x")
    brief = {
        "id": str(uuid4()), "type": "CREATIVE_BRIEF",
        "workflow_id": str(state.workflow_id), "origin_squad": "executive",
        "target_squad": "garland", "campaign_id": str(uuid4()),
        "objective": "launch", "target_audience": "devs",
    }
    outcome = ingest_mod.dispatch_ingested_envelopes(
        state, [brief], packs={**_PACKS, "garland": garland},
        dispatcher=_Recorder(), attended=True)

    assert [i.status for i in outcome.items] == ["deferred_to_host"], outcome.items
    assert outcome.new_tasks == []


# --- AC4: every text leaf, not only the top-level fields -----------------------

def _poisoned(etype: str, workflow_id) -> dict:
    """An envelope with the email in every text-bearing list or nested field."""
    env = _envelope(etype, workflow_id, text=f"build it, notify {_EMAIL}")
    leak = f"contact {_EMAIL}"
    env["do_not_touch"] = [leak]
    env["external_id"] = leak
    env["context_refs"] = [{"tier": "episodic", "key": "k1", "summary": leak}]
    env["constraints"] = {"industries": [leak]}
    if etype == "PRD":
        env.update(
            user_personas=[leak], dependencies=[leak],
            acceptance_criteria=[leak], non_functional_requirements=[leak],
            user_stories=[{"id": leak, "as_a": leak, "i_want": leak,
                           "so_that": leak}])
    elif etype == "ARCH_RFC":
        env.update(
            requires_approvals=[leak],
            proposed_changes=[{"component": leak, "change_type": "modify",
                               "details": leak}])
    else:
        env.update(test_plan=[leak], files_touched=[leak],
                   acceptance_criteria=[leak])
    return env


@pytest.mark.parametrize("etype", _TYPES)
def test_no_pii_in_stored_envelope_task_or_engineer_request(
        hermetic, monkeypatch, etype):
    disp, wf, opened, snapshot = _seed(monkeypatch)
    env = _poisoned(etype, wf)
    body = _submit(hermetic, wf, opened, [env])
    assert [i["status"] for i in body["ingest"]] == ["queued_attended"], body

    state = snapshot()
    (task,) = [t for t in state.tasks if t.owner_squad == "engineering"]
    (stored,) = [e for e in state.envelopes if str(e.get("id")) == env["id"]]
    assert _EMAIL not in json.dumps(stored)
    assert _EMAIL not in json.dumps(task.model_dump(mode="json"))
    assert "[REDACTED]" in json.dumps(stored)
    assert stored["id"] == env["id"]
    if etype == "PRD":
        # A nested key that shares its name with a top-level structural one.
        assert stored["user_stories"][0]["id"] == "contact [REDACTED]"

    if task.target_repo_id is None:
        monkeypatch.setattr(cli, "_resolve_task_project_path",
                            lambda *a, **k: str(hermetic / "repo"))
    before = len(disp.calls)
    step = _call(cli._cmd_attended_step, workflow_id=wf)
    assert step["host_action"]["agent_type"] == "hydra:engineer", step
    (start,) = [a for _s, t, a, _q in disp.calls[before:] if t == "start_run"]
    assert _EMAIL not in json.dumps(start)
    assert _EMAIL not in json.dumps(step)


def test_leaf_redaction_exemptions_are_positional():
    """No schema allows most of these shapes today, so the helper is driven
    directly: an exempt name protects only its top-level or MemoryRef slot."""
    leak = f"contact {_EMAIL}"
    nested = {
        **{key: leak for key in ingest_mod._ATTENDED_KEEP_KEYS},
        **{key: leak for key in ingest_mod._ATTENDED_KEEP_REF_KEYS},
        "_tag": leak,
        "context_refs": [{"key": leak, "tier": leak, "cells": [leak]}],
    }
    out = ingest_mod._redact_string_leaves({
        "id": leak,
        "_task_id": leak,
        "context_refs": [{"key": leak, "tier": leak, "cells": [leak],
                          "summary": leak, "id": leak, "_tag": leak,
                          "extra": {"key": leak}}],
        "payload": [nested, {"owner": nested, "type": [leak], "id": [nested]}],
    })

    assert out["id"] == leak and out["_task_id"] == leak
    ref = out["context_refs"][0]
    assert (ref.pop("key"), ref.pop("tier"), ref.pop("cells")) == (
        leak, leak, [leak])
    assert _EMAIL not in json.dumps(ref)
    assert _EMAIL not in json.dumps(out["payload"])


@pytest.mark.parametrize("etype", _TYPES)
def test_structural_fields_survive_leaf_redaction(etype):
    """Each value here matches a redaction pattern on purpose, so a key that
    fell off the keep-list would change."""
    state = HydraState(root_goal="x")
    env = _envelope(etype, state.workflow_id, text="build it")
    env["context_refs"] = [{"tier": "episodic", "key": "run@host.example"}]
    if etype == "DEV_TASK":
        env.update(repo="git@github.com", branch="feature/5551234567",
                   target_branch="release/5551234567",
                   base_sha="1234567890123456", target_repo_id="hydra",
                   pp_team="team@pp.example")
    outcome = ingest_mod.dispatch_ingested_envelopes(
        state, [env], packs=_PACKS, dispatcher=_Recorder(), attended=True)

    assert [i.status for i in outcome.items] == ["queued_attended"], outcome.items
    (stored,), (task,) = outcome.new_envelopes, outcome.new_tasks
    for key in ("id", "workflow_id", "target_repo_id", "target_branch",
                "base_sha", "repo", "branch", "pp_team"):
        if key in env:
            assert stored[key] == env[key], key
    assert stored["context_refs"][0]["key"] == "run@host.example"
    assert task.base_sha == env.get("base_sha")
    assert task.target_branch == env.get("target_branch")
    assert task.pp_team == env.get("pp_team")


def test_invalid_after_redaction_is_failed_not_queued(monkeypatch):
    monkeypatch.setattr(ingest_mod, "_redact_string_leaves",
                        lambda d: {k: v for k, v in d.items() if k != "owner"})
    state = HydraState(root_goal="x")
    outcome = ingest_mod.dispatch_ingested_envelopes(
        state, [_envelope("DEV_TASK", state.workflow_id, text="build it")],
        packs=_PACKS, dispatcher=_Recorder(), attended=True)

    (item,) = outcome.items
    assert item.status == "failed" and item.errors, item
    assert "redaction/validation failed" in item.detail
    assert cli._ingest_item_should_release_claim(item)
    assert outcome.new_tasks == [] and outcome.new_envelopes == []


# --- TaskState.status readers changed for the new literal ---------------------

def _queued() -> TaskState:
    return TaskState(owner_squad="engineering", description="d",
                     status="queued_attended")


def test_governance_surfaces_an_undriven_queued_task():
    task = _queued()
    verdict = enforce_governance(HydraState(root_goal="x", tasks=[task]), _PACKS)
    assert verdict.surfaced and "deferred to host" in verdict.reason, verdict


def test_governance_passes_a_queued_task_the_host_completed():
    task = _queued()
    state = HydraState(root_goal="x", tasks=[task],
                       attended_done_task_ids=[str(task.task_id)])
    verdict = enforce_governance(state, _PACKS)
    assert not verdict.surfaced, verdict


def test_dispatch_pass_parks_on_queued_tasks():
    state = HydraState(root_goal="x", tasks=[
        _queued(),
        TaskState(owner_squad="executive", description="d",
                  status="deferred_to_host"),
    ])
    assert _all_tasks_deferred_to_host(state, _PACKS)


def test_plan_parking_counts_queued_tasks_as_held():
    state = HydraState(root_goal="x", plan_status="authoring", tasks=[_queued()])
    assert _plan_authoring_parked(state)

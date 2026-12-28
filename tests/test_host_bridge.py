"""Tests for the attended (host-bridged) engineering driver.

The driver re-sequences the pair-programmer stage protocol as an explicit,
resumable step-state-machine: begin_stage pauses for the visible `engineer`
subagent, the host submits its result, the driver records the attempt and pauses
for the judge subagent, the host submits the verdict, and the driver finalizes.

These tests pin: (1) the pause/resume round-trip + host_action shape, (2) pp
ledger calls happen exactly once and under squad_id="engineering" (RBAC), (3)
judge routing follows gate_eligible_judges, (4) a duplicate/stale submit never
re-applies (exactly-once), and (5) the complete vs surfaced finalize.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hydra_core import host_bridge


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=False)


def _init_repo(path):
    _git(["init"], path)
    _git(["config", "user.email", "t@t.test"], path)
    _git(["config", "user.name", "Test"], path)
    _git(["config", "commit.gpgsign", "false"], path)
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git(["add", "-A"], path)
    _git(["commit", "-m", "base", "--no-verify"], path)


class FakeDispatcher:
    """Records every call_mcp invocation and returns canned pp envelopes."""

    def __init__(self, *, required_cross_vendor=True, can_pass=True,
                 finalize_status="complete", downgraded=False):
        self.calls: list[tuple[str, str, dict, str | None]] = []
        self._required_cross = required_cross_vendor
        self._can_pass = can_pass
        self._finalize_status = finalize_status
        self._downgraded = downgraded

    def call_mcp(self, server, tool, args, squad_id=None):
        self.calls.append((server, tool, dict(args), squad_id))
        if tool == "start_stage":
            return {"status": "done", "result": {"stage_id": "stage-1"}}
        if tool == "record_attempt":
            return {"status": "done", "result": {"attempt_id": "att-1"}}
        if tool == "gate_eligible_judges":
            return {"status": "done", "result": {
                "required_cross_vendor": self._required_cross,
                "rubric_id": "rfc-2119-normative"}}
        if tool == "get_stage_finalize_readiness":
            return {"status": "done", "result": {"can_pass": self._can_pass}}
        if tool == "finalize_run":
            return {"status": "done", "result": {
                "effective_status": self._finalize_status,
                "downgraded": self._downgraded}}
        # archive_artifact / record_verdict / record_smoke_status / finalize_stage
        return {"status": "done", "result": {}}

    def count(self, tool: str) -> int:
        return sum(1 for _s, t, _a, _q in self.calls if t == tool)

    def tools(self) -> list[str]:
        return [t for _s, t, _a, _q in self.calls]


@pytest.fixture(autouse=True)
def _smoke_passes(monkeypatch):
    """Force a passing smoke so the happy path can finalize 'complete' without a
    real build/test command in the temp dir.

    Hydra#70: this module's tests were written against the SYNCHRONOUS
    finalize-inline-in-submit behaviour (monkeypatching ``_run_smoke``
    directly and asserting an immediate terminal cursor). The default mode
    is now async (a detached, tracked job — see ``hydra_core.smoke_job``);
    forcing ``HYDRA_ATTENDED_SMOKE_MODE=sync`` here keeps this whole test
    module's synchronous assertions valid. The async job path itself is
    covered by ``tests/test_hydra70_async_smoke.py``.
    """
    monkeypatch.setenv("HYDRA_ATTENDED_SMOKE_MODE", "sync")
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("pass", "fake smoke pass"))


def _begin(disp, tmp_path, gate_type=None):
    return host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(tmp_path), request_text="implement the thing",
        project_root=str(tmp_path), gate_type=gate_type)


def test_begin_pauses_for_engineer(tmp_path):
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_generate"
    assert res["host_action"]["agent_type"] == "hydra:engineer"
    assert res["host_action"]["call_key"] == "generate-0"
    assert res["host_action"]["cwd"] == str(tmp_path)
    # start_stage ran under the engineering RBAC scope; nothing else yet.
    assert disp.count("start_stage") == 1
    assert ("pp_harness", "start_stage", {"run_id": "run-1", "kind": "code",
            "gate_type": "code"}, "engineering") in disp.calls
    assert disp.count("record_attempt") == 0


def test_generate_then_judge_then_finalize_complete(tmp_path):
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]

    # Submit the engineer result → driver records the attempt and pauses for the
    # cross-vendor judge.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "tokens_in": 100, "tokens_out": 50, "model": "claude-opus-4-8"})
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_judge"
    assert res["host_action"]["agent_type"] == "hydra:judge-cross-vendor"
    assert res["host_action"]["call_key"] == "judge-run-1-stage-1-att-1-0"
    assert disp.count("record_attempt") == 1
    assert disp.count("gate_eligible_judges") == 1

    # Submit the judge verdict → driver records verdict, runs smoke, finalizes.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex", "cost_usd": 0.05})
    assert res["status"] == "complete"
    assert res["final_status"] == "complete"
    assert disp.count("record_verdict") == 1
    assert disp.count("record_smoke_status") == 1
    assert disp.count("finalize_stage") == 1
    assert disp.count("finalize_run") == 1
    # Cost accrued across generate + judge for the caller to charge on HydraState.
    assert res["cost_usd"] == pytest.approx(0.15)
    # Every pp call ran under the engineering RBAC scope.
    assert all(q == "engineering" for _s, _t, _a, q in disp.calls)


def test_submit_host_result_fractional_string_tokens_do_not_crash_mcp_path(tmp_path):
    """Cross-vendor judge finding (follow-up round, HIGH): `submit_host_result`
    is reachable directly from the MCP tool surface (`hydra.workflow.
    submit_host_result`) WITHOUT going through `cli.py`'s `_cmd_attended_
    submit` preflight at all -- every raw `int(result.get("tokens_in") or
    0)` cast in `_apply_generate`/`_apply_judge`/`_apply_squad_result` used
    to raise on a fractional STRING token count (`int("1.5")` -- Python's
    `int()` does not parse decimal strings). Routed through
    `coerce_untrusted_count`, this now truncates instead of raising, on the
    MCP path with no CLI involved at all."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "tokens_in": "1.5", "tokens_out": "2.9",
                "model": "claude-opus-4-8"})
    assert res["status"] == "awaiting_host"  # did not raise/crash
    assert res["state"] == "await_judge"


def test_submit_host_result_negative_tokens_do_not_reduce_pricing(tmp_path, monkeypatch):
    """Cross-vendor judge finding (follow-up round, HIGH): a negative token
    count must never REDUCE a stage's priced cost. Missing `cost_usd` but
    present tokens+model routes through `pricing.price_call`; a negative
    `tokens_out` must be clamped to 0 (`coerce_untrusted_count`), not
    subtract from the estimate."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py",
                "tokens_in": 1_000_000, "tokens_out": -1_000_000,
                "model": "claude-sonnet-5"})
    assert res["status"] == "awaiting_host"  # did not raise/crash
    # A negative tokens_out clamped to 0 must price >= the input-only cost,
    # never LESS (a raw negative value would have subtracted).
    from hydra_core import pricing
    input_only = pricing.price_call("claude-sonnet-5", 1_000_000, 0)
    assert res["cost_usd"] >= input_only


def test_record_attempt_notes_only_allowed_keys(tmp_path):
    """Regression: the pp daemon's record_attempt rejects unrecognized `notes`
    keys (zod strict). The attended driver must send only the allowed shape —
    `{candidate_index}` — never a custom marker like `attended`. (A live smoke
    caught this: an `attended` key made record_attempt fail → no attempt_id →
    no verdict/smoke → surfaced.)"""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py"})
    notes = [a.get("notes") for _s, t, a, _q in disp.calls if t == "record_attempt"]
    assert notes, "expected a record_attempt call"
    for n in notes:
        assert set(n.keys()) <= {"candidate_index"}, (
            f"record_attempt notes must not carry unrecognized keys: {n}")


def test_same_vendor_judge_routing(tmp_path):
    """When gate_eligible_judges does NOT require cross-vendor, the host is told
    to spawn the same-vendor judge."""
    disp = FakeDispatcher(required_cross_vendor=False)
    res = _begin(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py"})
    assert res["host_action"]["agent_type"] == "hydra:judge-same-vendor"


def test_duplicate_submit_is_exactly_once(tmp_path):
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete"
    finalize_runs = disp.count("finalize_run")

    # A retried judge submit after the run is terminal must NOT re-finalize.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res2["status"] == "complete"
    assert disp.count("finalize_run") == finalize_runs  # no extra call
    assert disp.count("record_verdict") == 1


def test_stale_call_key_is_ignored(tmp_path):
    """A submit whose call_key doesn't match the awaited action is ignored — it
    never re-applies, so the pp ledger isn't double-written."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    # Awaiting generate-0, but submit judge-0 (wrong) → ignored.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-0", result={"outcome": "pass"})
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_generate"
    assert "ignored" in res
    assert disp.count("record_attempt") == 0


def test_generate_failure_surfaces_without_judge(tmp_path):
    """An empty generate (no text, no file changes) is a generate failure: the
    driver records a failed attempt and finalizes surfaced WITHOUT a judge."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": ""})  # no output, tmp_path is not a git repo → no changes
    assert res["status"] == "surfaced"
    assert res["final_status"] == "surfaced"
    assert disp.count("gate_eligible_judges") == 0
    assert disp.count("record_verdict") == 0
    assert disp.count("finalize_run") == 1


def test_finalize_downgrade_is_honoured(tmp_path):
    """A pp finalize_run downgrade (downgraded=True) is never laundered into
    complete."""
    disp = FakeDispatcher(finalize_status="surfaced", downgraded=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "surfaced"
    assert res["final_status"] == "surfaced"


def test_worktree_isolation_and_merge_back(tmp_path):
    """In a git repo, the engineer is isolated into a `.harness/worktrees/`
    worktree (hook-allowed) and a passing finalize merges the change back into
    the repo. The worktree is removed afterward."""
    _init_repo(tmp_path)
    disp = FakeDispatcher()
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-wt", run_id="run-wt",
        project_path=str(tmp_path), request_text="add a feature file",
        project_root=str(tmp_path), isolate=True)
    action = res["host_action"]
    assert action["isolated_worktree"] is True
    wt = action["cwd"]
    assert "worktrees" in wt.replace("\\", "/")
    assert wt != str(tmp_path)

    # Simulate the engineer writing a NEW file inside the worktree.
    from pathlib import Path
    Path(wt, "feature.py").write_text("print('hello')\n", encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "added feature.py"})
    assert res["state"] == "await_judge"

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-wt-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete"
    assert res["merge"]["merged"] is True
    # The change landed in the repo working tree...
    assert (tmp_path / "feature.py").exists()
    # ...and the worktree was cleaned up.
    assert not Path(wt).exists()


def test_workflow_terminal_passing_judge_refuses_merge_preserves_branch(tmp_path):
    """Hydra#69 round 6 remaining-gap cross-vendor finding: a stale
    engineering cursor opened BEFORE the workflow went terminal reaches
    ``await_judge`` and gets a PASSING verdict submitted AFTER the workflow
    became terminal (aborted/rejected at some other gate). The caller (cli.py
    ``_cmd_attended_submit``) detects this from the checkpoint and passes
    ``workflow_terminal=True`` into ``submit_host_result`` -- merging the
    candidate worktree into the repo now would CONTINUE a terminal workflow,
    so it must be refused even though the verdict itself passed. The pp
    ledger bookkeeping (record_verdict/finalize_stage/finalize_run) still
    runs exactly once (real spend already happened), and the branch is
    preserved (committed, never merged) for the operator to pick up by hand."""
    _init_repo(tmp_path)
    disp = FakeDispatcher()
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-term", run_id="run-term",
        project_path=str(tmp_path), request_text="add a feature file",
        project_root=str(tmp_path), isolate=True)
    wt = res["host_action"]["cwd"]

    from pathlib import Path
    Path(wt, "feature.py").write_text("print('hello')\n", encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "added feature.py"})
    assert res["state"] == "await_judge"

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-term-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex", "cost_usd": 0.05},
        workflow_terminal=True)

    # Never merged, never dispatched-as-complete -- the workflow was already
    # terminal, so this call must refuse to land code.
    assert res["merge"]["merged"] is False
    assert res["merge"]["error"] == "workflow_terminal"
    assert res["status"] != "complete"
    assert not (tmp_path / "feature.py").exists(), (
        "the candidate change must never land in the repo once the workflow "
        "is terminal"
    )
    # The worktree checkout is cleaned up (ordinary cleanup, not a merge),
    # but the branch itself is preserved for manual pickup.
    assert not Path(wt).exists()
    assert res.get("preserved_branch"), (
        "a workflow-terminal refusal must still preserve the branch, never "
        "silently discard the engineer's committed work"
    )
    # The pp-ledger bookkeeping for the ALREADY-INCURRED attempt/verdict
    # still ran -- exactly once, not skipped and not doubled.
    assert disp.count("record_verdict") == 1
    assert disp.count("finalize_stage") == 1
    assert disp.count("finalize_run") == 1
    # Cost accrued across generate + judge is still reported for the caller
    # to charge on HydraState exactly once.
    assert res["cost_usd"] == pytest.approx(0.05)


def test_merge_worktree_back_excludes_byproduct_dirs(tmp_path):
    """_merge_worktree_back must not stage .hydra/, .harness/, or *.log
    byproducts left inside the worktree (e.g. by a nested tool run with
    cwd=worktree) — only the engineer's actual code changes should land on
    merge. Regression for the iolaus.log / trace.jsonl merge-conflict class of
    bug where a byproduct written into the worktree's own copy of a
    project-scratch directory collided with the same file at the repo root."""
    _init_repo(tmp_path)
    disp = FakeDispatcher()
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-bp", run_id="run-bp",
        project_path=str(tmp_path), request_text="add a feature file",
        project_root=str(tmp_path), isolate=True)
    wt = res["host_action"]["cwd"]

    from pathlib import Path
    # The engineer's real, mergeable change.
    Path(wt, "feature.py").write_text("print('hi')\n", encoding="utf-8")
    # Byproducts that must NOT be merged back.
    (Path(wt) / ".hydra").mkdir(parents=True, exist_ok=True)
    (Path(wt) / ".hydra" / "trace.jsonl").write_text("{}\n", encoding="utf-8")
    (Path(wt) / ".harness").mkdir(parents=True, exist_ok=True)
    (Path(wt) / ".harness" / "scratch.json").write_text("{}\n", encoding="utf-8")
    (Path(wt) / "run.log").write_text("log line\n", encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "added feature.py"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-bp-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete"
    assert res["merge"]["merged"] is True
    # The real change landed...
    assert (tmp_path / "feature.py").exists()
    # ...but none of the byproducts did.
    assert not (tmp_path / ".hydra" / "trace.jsonl").exists()
    assert not (tmp_path / ".harness" / "scratch.json").exists()
    assert not (tmp_path / "run.log").exists()


def test_worktree_discarded_on_surface(tmp_path):
    """When the stage surfaces (judge revise × Reflexion x1), the worktree is
    discarded and the repo is left untouched.

    GAP-f: the first revise now triggers Reflexion x1 (back to await_generate
    for generate-1). The worktree must persist through generate-1 and only be
    discarded once the stage actually finalizes surfaced after the second revise.
    """
    _init_repo(tmp_path)
    disp = FakeDispatcher()
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-wt2", run_id="run-wt2",
        project_path=str(tmp_path), request_text="add a file",
        project_root=str(tmp_path), isolate=True)
    wt = res["host_action"]["cwd"]
    from pathlib import Path
    Path(wt, "feature.py").write_text("x\n", encoding="utf-8")
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "added feature.py"})
    # First revise → GAP-f Reflexion x1 transition (back to await_generate).
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-wt2-stage-1-att-1-0",
        result={"outcome": "revise", "judge_producer": "codex"})
    assert res["state"] == "await_generate", "GAP-f: first revise should trigger Reflexion"
    assert Path(wt).exists(), "worktree must survive through Reflexion"
    # Reflexion generate-1 and second revise → finalize surfaced.
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-1",
        result={"text": "revision attempt"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-wt2-stage-1-att-1-1",
        result={"outcome": "revise", "judge_producer": "codex"})
    assert res["status"] == "surfaced"
    # Nothing merged; repo working tree clean of the change.
    assert not (tmp_path / "feature.py").exists()
    assert not Path(wt).exists()


def test_abort_releases_lock(tmp_path):
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    res = host_bridge.abort_stage(disp, cursor_file=res["cursor_path"],
                                  reason="operator_cancel")
    assert res["status"] == "aborted"
    # finalize_run(aborted) was issued to release the pp lock.
    aborts = [a for _s, t, a, _q in disp.calls
              if t == "finalize_run" and a.get("status") == "aborted"]
    assert len(aborts) == 1


def test_begin_stage_writes_and_finalize_clears_stage_active_sentinel(tmp_path):
    """begin_stage must WRITE .harness/stage-active — the sentinel the
    PreToolUse write-enforcement hooks (hydra-block-direct-write.ps1 etc.)
    check for their HYDRA_PP_STAGE_ACTIVE=1 bypass. Before this fix nothing
    ever wrote it: it was dead code the hooks referenced but no producer ever
    created, which is why the stale attended-* worktree-directory check was
    load-bearing. A passing finalize must clear it again so a later, unrelated
    session doesn't inherit a stale bypass."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    sentinel = tmp_path / ".harness" / "stage-active"
    assert sentinel.exists(), "begin_stage must write the stage-active sentinel"
    assert sentinel.is_file()

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete"
    assert not sentinel.exists(), "a terminal finalize must clear the sentinel"


def test_abort_stage_clears_stage_active_sentinel(tmp_path):
    """abort_stage must clear the sentinel too, not just a clean finalize."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    sentinel = tmp_path / ".harness" / "stage-active"
    assert sentinel.exists()
    host_bridge.abort_stage(disp, cursor_file=res["cursor_path"],
                            reason="operator_cancel")
    assert not sentinel.exists(), "abort_stage must clear the sentinel"


# --------------------------------------------------------------------------- #
# Non-engineering squad attended path (claude-skill / agent-impersonation)     #
# --------------------------------------------------------------------------- #
# These squads produce documents, not engine code, so the attended cursor is a
# lightweight one-hop machine: begin_squad_stage pauses for the pack lead agent,
# submit drives straight to `complete`. No pp ledger calls, no worktree.

def test_squad_stage_pauses_for_pack_lead(tmp_path):
    disp = FakeDispatcher()
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-1", task_id="task-7", squad_slug="marketing-strategy",
        entrypoint="claude-skill", lead_agent="brand-strategist",
        pack_cwd=str(tmp_path), request_text="draft the brand brief",
        project_root=str(tmp_path))
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_squad_agent"
    assert res["task_id"] == "task-7"
    # run_id mirrors task_id so `submit-host-result --run-id <task_id>` resolves
    # the cursor for non-engineering tasks.
    assert res["run_id"] == "task-7"
    assert res["host_action"]["agent_type"] == "brand-strategist"
    assert res["host_action"]["cwd"] == str(tmp_path)
    assert res["host_action"]["call_key"] == "squad-task-7-0"
    # The squad path never touches the engineering pp ledger.
    assert disp.calls == []


def test_squad_stage_submit_completes_and_accrues_spend(tmp_path):
    disp = FakeDispatcher()
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-1", task_id="task-7", squad_slug="marketing-strategy",
        entrypoint="claude-skill", lead_agent="brand-strategist",
        pack_cwd=str(tmp_path), request_text="draft the brand brief",
        project_root=str(tmp_path))
    cfile = res["cursor_path"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="squad-task-7-0",
        result={"text": "# Brand Brief\n...", "cost_usd": 0.08,
                "tokens_in": 200, "tokens_out": 400})
    assert res["status"] == "complete"
    assert res["final_status"] == "complete"
    # task_id flows back so the CLI charges budget and marks the task complete.
    assert res["task_id"] == "task-7"
    assert res["cost_usd"] == pytest.approx(0.08)
    assert res["tokens_in"] == 200
    assert res["tokens_out"] == 400
    # Still no pp calls — no double-judging, no engineering-scope RBAC use.
    assert disp.calls == []


def test_squad_stage_duplicate_submit_is_exactly_once(tmp_path):
    """A retried submit on a terminal squad cursor returns the terminal result
    without re-accruing spend."""
    disp = FakeDispatcher()
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-1", task_id="task-9", squad_slug="executive",
        entrypoint="agent-impersonation", lead_agent="ceo",
        pack_cwd=str(tmp_path), request_text="frame the decision",
        project_root=str(tmp_path))
    cfile = res["cursor_path"]
    r1 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="squad-task-9-0",
        result={"text": "minutes", "cost_usd": 0.05})
    assert r1["status"] == "complete"
    assert r1["cost_usd"] == pytest.approx(0.05)
    # Duplicate submit (same call_key, already terminal) → no re-charge.
    r2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="squad-task-9-0",
        result={"text": "minutes", "cost_usd": 0.05})
    assert r2["status"] == "complete"
    assert r2["cost_usd"] == pytest.approx(0.05)


def _trace_events(root, wf):
    f = Path(root) / ".hydra" / wf / "trace.jsonl"
    assert f.exists(), f"missing trace file {f}"
    return [json.loads(line)["kind"] for line in
            f.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_squad_cursor_trace_goes_to_project_root_not_pack(tmp_path):
    project = tmp_path / "hydra_project"
    pack = tmp_path / "pack"
    project.mkdir()
    pack.mkdir()
    before = sorted(pack.rglob("*"))
    disp = FakeDispatcher()
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-trace", task_id="task-tr", squad_slug="marketing-strategy",
        entrypoint="claude-skill", lead_agent="brand-strategist",
        pack_cwd=str(pack), request_text="draft the brand brief",
        project_root=str(project))
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="squad-task-tr-0",
        result={"text": "brief", "cost_usd": 0.01})
    kinds = _trace_events(project, "wf-trace")
    assert "attended.squad_stage_started" in kinds
    assert "attended.squad_result_applied" in kinds
    assert not (pack / ".hydra").exists()
    assert sorted(pack.rglob("*")) == before
    # The subagent still runs in the pack directory.
    begin = host_bridge.begin_squad_stage(
        workflow_id="wf-trace2", task_id="task-tr2", squad_slug="marketing-strategy",
        entrypoint="claude-skill", lead_agent="brand-strategist",
        pack_cwd=str(pack), request_text="x", project_root=str(project))
    assert begin["host_action"]["cwd"] == str(pack)


def test_squad_cursor_without_project_root_falls_back_to_project_path(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    cursor = {"kind": "squad", "workflow_id": "wf-legacy", "run_id": "r",
              "project_path": str(a)}
    host_bridge._trace(cursor, "attended.legacy", {})
    assert _trace_events(a, "wf-legacy") == ["attended.legacy"]


def test_engineering_cursor_trace_root_unchanged(tmp_path):
    a = tmp_path / "A"
    b = tmp_path / "B"
    a.mkdir()
    b.mkdir()
    cursor = {"workflow_id": "wf-eng", "run_id": "r",
              "project_path": str(a), "project_root": str(b)}
    host_bridge._trace(cursor, "attended.eng_event", {})
    assert _trace_events(a, "wf-eng") == ["attended.eng_event"]
    assert not (b / ".hydra").exists()


# --------------------------------------------------------------------------- #
# Fix-1b: idempotency markers (verdict_recorded_for / smoke_result_for)       #
# --------------------------------------------------------------------------- #

def test_verdict_idempotency_skips_record_verdict_on_retry(tmp_path, monkeypatch):
    """If verdict_recorded_for is set on the cursor for the current call_key, a
    retried submit with the same call_key must NOT call record_verdict again.

    Scenario: submit timeout kills mid-_run_smoke after record_verdict succeeded
    but before the outer save_cursor.  The cursor still has state=await_judge with
    the verdict_recorded_for marker persisted by the mid-function save.  A retry
    with call_key='judge-0' must honour the marker and skip record_verdict.
    """
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]

    # Advance to await_judge state.
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})
    assert disp.count("record_attempt") == 1

    # Simulate a mid-function save: set verdict_recorded_for on the cursor manually
    # (as if the first judge submit wrote it before timing out).
    cursor = host_bridge.load_cursor(cfile)
    cursor["verdict_recorded_for"] = "judge-run-1-stage-1-att-1-0"
    host_bridge.save_cursor(cfile, cursor)

    verdict_calls_before = disp.count("record_verdict")

    # Retry judge submit — must NOT re-invoke record_verdict.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex", "cost_usd": 0.05})
    assert res2["status"] == "complete"
    assert disp.count("record_verdict") == verdict_calls_before, (
        "record_verdict must not be called again when verdict_recorded_for matches"
    )
    # The stage must still finalize correctly.
    assert disp.count("finalize_run") == 1


# --------------------------------------------------------------------------- #
# LV-8: judge call_key / record_verdict idempotency_token collision           #
# --------------------------------------------------------------------------- #
# The judge_call_key built at generate-apply time (f"judge-{gen_idx}" pre-fix)
# round-trips verbatim as pp's record_verdict idempotency_token. pp's lookup
# (findVerdictByIdempotencyToken) is keyed GLOBALLY across every run/stage in
# the one shared daemon DB, so an unscoped "judge-0" from one stage's first
# verdict call collides with every other stage's first verdict call. This
# FakeDispatcher variant reproduces that global, cross-instance collision
# surface for real (a module-level dict shared across dispatcher instances,
# exactly like pp's single sqlite table is shared across every attended
# stage), so it fails the moment two independently-run stages share a token.

_GLOBAL_VERDICT_LEDGER: dict[str, dict] = {}


class _FakeDispatcherGlobalVerdictLedger(FakeDispatcher):
    """record_verdict backed by a ledger SHARED across every instance of this
    class -- mirrors pp's single machine-wide verdicts table + unique index on
    idempotency_token, unscoped by run/stage/attempt."""

    def call_mcp(self, server, tool, args, squad_id=None):
        if tool == "record_verdict":
            self.calls.append((server, tool, dict(args), squad_id))
            token = args.get("idempotency_token")
            if token and token in _GLOBAL_VERDICT_LEDGER:
                # Idempotency short-circuit: pp returns the ORIGINAL row's
                # verdict_id, exactly as findVerdictByIdempotencyToken does.
                return {"status": "done", "result": _GLOBAL_VERDICT_LEDGER[token]}
            verdict_id = f"verdict_{len(_GLOBAL_VERDICT_LEDGER) + 1}"
            row = {"verdict_id": verdict_id, "cross_vendor": True,
                   "attempt_id": args.get("attempt_id")}
            if token:
                _GLOBAL_VERDICT_LEDGER[token] = row
            return {"status": "done", "result": row}
        return super().call_mcp(server, tool, args, squad_id=squad_id)


def test_lv8_distinct_stages_do_not_collide_on_shared_verdict_ledger(tmp_path, tmp_path_factory):
    """Two DIFFERENT stages (different run_id) each recording their FIRST judge
    verdict (gen_idx=0) against a globally-shared idempotency ledger must each
    persist their OWN verdict row -- not silently short-circuit into the other
    stage's row via a token collision.

    Pre-fix, judge_call_key was the bare f"judge-{gen_idx}" ("judge-0" for
    both), so stage B's record_verdict call would hit the ledger entry stage A
    already wrote and receive stage A's verdict_id back as if it were its own
    -- exactly the incident this fix addresses. This test fails against the
    pre-fix f"judge-{gen_idx}" call_key and passes against the scoped
    f"judge-{run_id}-{stage_id}-{gen_idx}" key.
    """
    _GLOBAL_VERDICT_LEDGER.clear()
    tmp_a = tmp_path_factory.mktemp("stage-a")
    tmp_b = tmp_path_factory.mktemp("stage-b")

    disp_a = _FakeDispatcherGlobalVerdictLedger(required_cross_vendor=True)
    disp_b = _FakeDispatcherGlobalVerdictLedger(required_cross_vendor=True)

    res_a = host_bridge.begin_stage(
        disp_a, workflow_id="wf-lv8a", run_id="run-lv8a",
        project_path=str(tmp_a), request_text="implement thing A",
        project_root=str(tmp_a))
    res_b = host_bridge.begin_stage(
        disp_b, workflow_id="wf-lv8b", run_id="run-lv8b",
        project_path=str(tmp_b), request_text="implement thing B",
        project_root=str(tmp_b))

    res_a = host_bridge.submit_host_result(
        disp_a, cursor_file=res_a["cursor_path"], call_key="generate-0",
        result={"text": "edited a.py"})
    res_b = host_bridge.submit_host_result(
        disp_b, cursor_file=res_b["cursor_path"], call_key="generate-0",
        result={"text": "edited b.py"})

    key_a = res_a["host_action"]["call_key"]
    key_b = res_b["host_action"]["call_key"]
    assert key_a != key_b, (
        "LV-8: two distinct stages' first-judge call_key/idempotency_token "
        f"must not collide; got {key_a!r} == {key_b!r}"
    )

    res_a = host_bridge.submit_host_result(
        disp_a, cursor_file=res_a["cursor_path"], call_key=key_a,
        result={"outcome": "pass", "judge_producer": "codex"})
    res_b = host_bridge.submit_host_result(
        disp_b, cursor_file=res_b["cursor_path"], call_key=key_b,
        result={"outcome": "pass", "judge_producer": "codex"})

    assert res_a["status"] == "complete"
    assert res_b["status"] == "complete"

    # Each stage's record_verdict call must have actually reached the ledger
    # (not silently short-circuited into the OTHER stage's pre-existing row) --
    # the ledger must hold two distinct entries, one per token.
    assert len(_GLOBAL_VERDICT_LEDGER) == 2, (
        "LV-8: both stages' first verdict must persist its own ledger row "
        f"(pre-fix, they'd collide into one); ledger={_GLOBAL_VERDICT_LEDGER!r}"
    )
    assert key_a in _GLOBAL_VERDICT_LEDGER
    assert key_b in _GLOBAL_VERDICT_LEDGER
    assert _GLOBAL_VERDICT_LEDGER[key_a] is not _GLOBAL_VERDICT_LEDGER[key_b]
    _GLOBAL_VERDICT_LEDGER.clear()


def test_lv8_retry_same_call_key_stays_idempotent(tmp_path):
    """The retry-safety property MUST survive the scoping fix: a genuine retry
    of the SAME judge call on the SAME attempt (same run_id/stage_id/gen_idx)
    still carries the SAME idempotency_token, so pp's short-circuit still
    dedupes it -- no duplicate ledger row, no double finalize."""
    _GLOBAL_VERDICT_LEDGER.clear()
    disp = _FakeDispatcherGlobalVerdictLedger(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})
    key = res["host_action"]["call_key"]

    res1 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=key,
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res1["status"] == "complete"

    # A second submit_host_result with the SAME call_key on an already-terminal
    # cursor is the exactly-once short-circuit path (never re-applies) --
    # confirm no second record_verdict call happens and no duplicate ledger
    # row is created for the token.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=key,
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res2["status"] == "complete"
    assert disp.count("record_verdict") == 1, (
        "a retried submit on a terminal cursor must not re-invoke record_verdict"
    )
    assert len(_GLOBAL_VERDICT_LEDGER) == 1
    _GLOBAL_VERDICT_LEDGER.clear()


# --------------------------------------------------------------------------- #
# Phase 7b: hydra_context_block injection into engineer prompt                 #
# --------------------------------------------------------------------------- #

def test_begin_stage_hydra_context_block_prepended(tmp_path):
    """When hydra_context_block is supplied, the engineer prompt STARTS with
    that block (followed by a blank line) — the request body comes after."""
    disp = FakeDispatcher()
    block = "## Hydra context\nworkflow_id: wf-1"
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(tmp_path), request_text="implement the thing",
        project_root=str(tmp_path),
        hydra_context_block=block)
    prompt = res["host_action"]["prompt"]
    assert prompt.startswith(block), (
        f"prompt must start with hydra_context_block; got: {prompt[:120]!r}"
    )
    # The context block must be followed by a blank separator line.
    assert f"{block}\n\n" in prompt, (
        "hydra_context_block must be separated from the engineer body by a blank line"
    )
    # The original request body is still present.
    assert "implement the thing" in prompt


def test_begin_stage_without_hydra_context_block_prompt_unchanged(tmp_path):
    """Without hydra_context_block (default None), the prompt must NOT contain
    any Hydra context header — identical to the pre-7b behavior."""
    disp = FakeDispatcher()
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(tmp_path), request_text="implement the thing",
        project_root=str(tmp_path))
    prompt = res["host_action"]["prompt"]
    assert "## Hydra context" not in prompt, (
        "prompt must not contain a Hydra context header when hydra_context_block is absent"
    )


def test_reflexion_retry_prompt_contains_block_exactly_once(tmp_path):
    """7b fix: the Reflexion generate-1 retry prompt must contain the
    hydra_context_block heading exactly once AND the critique augmentation.

    Drive: begin_stage(hydra_context_block=block) → submit generate-0 →
    submit judge-0 revise (same-vendor ok, required_cross=False) →
    assert the pending_action prompt for generate-1 contains the block
    exactly once and contains the critique text.
    """
    HEADING = "## Hydra context"
    block = f"{HEADING}\nworkflow_id: wf-1"
    CRITIQUE = "critique: the thing needs fixing"
    # required_cross_vendor=False so a same-vendor revise is a genuine code
    # defect (not an infra downgrade) and Reflexion fires cleanly.
    disp = FakeDispatcher(required_cross_vendor=False)
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(tmp_path), request_text="implement the thing",
        project_root=str(tmp_path),
        hydra_context_block=block)
    cfile = res["cursor_path"]

    # Submit generate result.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.05,
                "tokens_in": 50, "tokens_out": 25,
                "model": "claude-sonnet-4-6"})
    assert res["state"] == "await_judge"

    # Submit revise verdict → Reflexion fires, cursor back to await_generate.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "revise", "critique_md": CRITIQUE,
                "judge_producer": "claude", "cost_usd": 0.02})
    assert res["state"] == "await_generate", (
        "Reflexion must transition cursor back to await_generate"
    )
    assert res["host_action"]["call_key"] == "generate-1"

    prompt = res["host_action"]["prompt"]

    # Block must appear exactly once — not zero (dropped), not two (duplicated).
    count = prompt.count(HEADING)
    assert count == 1, (
        f"hydra_context_block heading must appear exactly once in the generate-1 "
        f"retry prompt; found {count} time(s). prompt[:400]={prompt[:400]!r}"
    )
    # Block must precede the critique (same structure as generate-0).
    block_pos = prompt.index(HEADING)
    critique_pos = prompt.index(CRITIQUE)
    assert block_pos < critique_pos, (
        "hydra_context_block must precede the critique in the retry prompt"
    )
    # Critique augmentation must be present.
    assert CRITIQUE in prompt, (
        f"critique must be embedded in the retry prompt; "
        f"prompt[:400]={prompt[:400]!r}"
    )


def test_smoke_idempotency_skips_run_smoke_on_retry(tmp_path, monkeypatch):
    """If smoke_result_for is set on the cursor for the current call_key, a retried
    submit with the same call_key must NOT call _run_smoke again and must reuse
    the persisted status.

    Scenario: submit timeout kills between record_smoke_status and the outer
    save_cursor.  smoke_result_for is persisted; a retry finds it and skips smoke.
    """
    # Track whether _run_smoke is invoked.
    smoke_calls: list[tuple[str, str]] = []

    def _fake_smoke_pass(*_a, **_k) -> tuple[str, str]:
        smoke_calls.append(("called", ""))
        return ("pass", "fake smoke pass")

    monkeypatch.setattr(host_bridge, "_run_smoke", _fake_smoke_pass)

    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]

    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})

    # Simulate that smoke already ran and its result was persisted.
    cursor = host_bridge.load_cursor(cfile)
    cursor["verdict_recorded_for"] = "judge-run-1-stage-1-att-1-0"
    cursor["smoke_result_for"] = {
        "call_key": "judge-run-1-stage-1-att-1-0",
        "status": "pass",
        "reason": "pre-persisted smoke pass",
    }
    host_bridge.save_cursor(cfile, cursor)
    smoke_calls.clear()  # reset; the fixture-level monkeypatch already suppresses real smoke

    # Retry judge submit — _run_smoke must not be invoked.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "LGTM",
                "judge_producer": "codex", "cost_usd": 0.03})
    assert res2["status"] == "complete"
    assert smoke_calls == [], (
        "_run_smoke must not be invoked when smoke_result_for matches the call_key"
    )
    assert disp.count("finalize_run") == 1


def test_reflexion_clears_idempotency_markers(tmp_path, monkeypatch):
    """After a Reflexion×1 transition (revise on gen_idx=0), the idempotency
    markers must be cleared so the next judge cycle (judge-1) records its own
    verdict independently.
    """
    # Monkeypatch _run_smoke at module level (the autouse fixture already does
    # this, but we want to confirm markers are gone after Reflexion regardless).
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]

    # Advance to await_judge.
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})

    # Simulate verdict_recorded_for being set before the first revise verdict.
    cursor = host_bridge.load_cursor(cfile)
    cursor["verdict_recorded_for"] = "judge-run-1-stage-1-att-1-0"
    host_bridge.save_cursor(cfile, cursor)

    # Submit revise verdict → Reflexion fires, cursor transitions to await_generate.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "revise", "critique_md": "needs work",
                "judge_producer": "codex", "cost_usd": 0.02})
    assert res2["state"] == "await_generate", "Reflexion must transition to await_generate"

    # After the transition, markers must be cleared so judge-1 can record freshly.
    cursor_after = host_bridge.load_cursor(cfile)
    assert "verdict_recorded_for" not in cursor_after, (
        "verdict_recorded_for must be cleared after Reflexion transition"
    )
    assert "smoke_result_for" not in cursor_after, (
        "smoke_result_for must be cleared after Reflexion transition"
    )


# --------------------------------------------------------------------------- #
# LV-1: error-payload detection                                               #
# --------------------------------------------------------------------------- #
# MCPStdioDispatcher.call_mcp returns error DICTS instead of raising, so the
# existing try/except downgrade paths would silently pass through failures.
# _raise_on_error_payload converts those dicts into RuntimeError so the
# existing except clauses fire for payload-level errors too.


class _FakeDispatcherVerdictRejected(FakeDispatcher):
    """Variant where record_verdict returns a rejection payload (no raise)."""

    def call_mcp(self, server: str, tool: str, args: dict,
                 squad_id: str | None = None) -> dict:
        if tool == "record_verdict":
            # Record locally only for the intercepted tool, then return rejection.
            # (super() must NOT be called here — it would append a second time.)
            self.calls.append((server, tool, dict(args), squad_id))
            return {"status": "rejected", "error": "vendor pinning"}
        # For all other tools, delegate to base (which records the call once).
        return super().call_mcp(server, tool, args, squad_id=squad_id)


class _FakeDispatcherAttemptRejected(FakeDispatcher):
    """Variant where the success-path record_attempt returns a rejection payload."""

    def call_mcp(self, server: str, tool: str, args: dict,
                 squad_id: str | None = None) -> dict:
        if tool == "record_attempt" and args.get("status") == "ok":
            # Record locally only for the intercepted case, then return rejection.
            # (super() must NOT be called here — it would append a second time.)
            self.calls.append((server, tool, dict(args), squad_id))
            return {"status": "rejected", "error": "attempt rejected by ledger"}
        # For all other tools (and non-ok record_attempt), delegate to base.
        return super().call_mcp(server, tool, args, squad_id=squad_id)


def test_record_verdict_error_payload_surfaces_stage(tmp_path):
    """LV-1: a record_verdict that returns an error dict (no raise) must
    trigger the existing F26+M8 downgrade — the stage surfaces rather than
    completing.  Without _raise_on_error_payload the error dict was silently
    swallowed and the stage incorrectly finalized 'complete'."""
    disp = _FakeDispatcherVerdictRejected(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "tokens_in": 100, "tokens_out": 50, "model": "claude-opus-4"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex", "cost_usd": 0.05})
    assert res.get("final_status") != "complete", (
        "record_verdict error payload must surface the stage, not complete it"
    )
    assert res.get("status") in ("surfaced", "aborted"), (
        f"expected surfaced/aborted after record_verdict rejection, got {res.get('status')!r}"
    )
    # finalize_run must still have been called (stage exits cleanly)
    assert disp.count("finalize_run") == 1


def test_record_attempt_error_payload_surfaces_without_judge(tmp_path):
    """LV-1: a record_attempt success-path that returns an error dict surfaces
    the stage immediately — no judge routing, no record_verdict.  Without
    _raise_on_error_payload the rejection dict silently left attempt_id=None
    and allowed gate_eligible_judges to run."""
    disp = _FakeDispatcherAttemptRejected(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.05,
                "tokens_in": 80, "tokens_out": 40, "model": "claude-sonnet-4"})
    assert res.get("status") in ("surfaced", "aborted"), (
        f"expected surfaced/aborted after record_attempt error payload, "
        f"got {res.get('status')!r}"
    )
    assert disp.count("gate_eligible_judges") == 0, (
        "gate_eligible_judges must NOT be called when record_attempt errors"
    )
    assert disp.count("record_verdict") == 0, (
        "record_verdict must NOT be called when record_attempt errors"
    )
    assert disp.count("finalize_run") == 1, (
        "finalize_run must still be called to release the pp run lock"
    )


# --------------------------------------------------------------------------- #
# LV-3: same-vendor producer relabeling                                       #
# --------------------------------------------------------------------------- #

def test_same_vendor_judge_producer_relabeled_for_ledger(tmp_path):
    """LV-3: when required_cross=False and the judge_producer equals the
    generator producer ('claude'), record_verdict must receive
    judge_producer='claude-same-vendor-host' so the pp ledger does not reject
    the generator-identical pair.  score_json._judge_tier stays 'same_vendor'."""
    disp = FakeDispatcher(required_cross_vendor=False)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.08,
                "tokens_in": 90, "tokens_out": 45, "model": "claude-sonnet-4"})
    # Submit same-vendor judge result (judge_producer == producer == "claude")
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "claude",
                "judge_model_id": "claude-haiku-4", "cost_usd": 0.02})
    verdict_calls = [
        (a.get("judge_producer"), a.get("score_json", {}).get("_judge_tier"))
        for _s, t, a, _q in disp.calls
        if t == "record_verdict"
    ]
    assert verdict_calls, "record_verdict was not called"
    actual_producer, actual_tier = verdict_calls[0]
    assert actual_producer == "claude-same-vendor-host", (
        f"expected judge_producer='claude-same-vendor-host', got {actual_producer!r}"
    )
    # _judge_tier must remain 'same_vendor' — the score_json reflects the truth
    # (same-vendor judging), not the relabeled name.
    assert actual_tier == "same_vendor", (
        f"expected _judge_tier='same_vendor', got {actual_tier!r}"
    )


# --------------------------------------------------------------------------- #
# G6: squad-kind mark_charged parity                                          #
# --------------------------------------------------------------------------- #

def test_squad_stage_mark_charged_parity(tmp_path):
    """mark_charged on a completed squad-kind cursor must flip already_charged to
    True — mirroring the engineering-kind charged flag (rider b idempotency guard).

    Flow: begin_squad_stage → submit_host_result (completes) → verify
    already_charged=False → mark_charged → re-read via submit (terminal
    short-circuit) → verify already_charged=True.
    """
    disp = FakeDispatcher()
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-mc", task_id="task-mc", squad_slug="executive",
        entrypoint="agent-impersonation", lead_agent="ceo",
        pack_cwd=str(tmp_path), request_text="frame decision",
        project_root=str(tmp_path))
    cfile = res["cursor_path"]

    # First submit: completes the squad stage.
    r1 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="squad-task-mc-0",
        result={"text": "decision doc", "cost_usd": 0.06})
    assert r1["status"] == "complete"
    assert r1.get("already_charged") is False, (
        "before mark_charged, already_charged must be False (charge not yet recorded)")

    # Mark as charged (the CLI does this after charging HydraState).
    host_bridge.mark_charged(cfile)

    # Re-read via a duplicate submit (terminal cursor → short-circuits to step result).
    r2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="squad-task-mc-0",
        result={"text": "decision doc", "cost_usd": 0.06})
    assert r2["status"] == "complete"
    assert r2.get("already_charged") is True, (
        "after mark_charged, already_charged must be True (prevents double-charge)")


# --------------------------------------------------------------------------- #
# G6: baseline timeout marker                                                  #
# --------------------------------------------------------------------------- #

def test_capture_baseline_timeout_marker(tmp_path, monkeypatch):
    """On TimeoutExpired _capture_baseline_failures must write a <sha>.timeout.json
    marker and on the second call return [] WITHOUT re-running the suite.

    The marker prevents re-paying an already-too-slow suite on every stage at the
    same HEAD commit (which would double the damage and blow step budget).
    """
    import json
    from hydra_core.host_bridge import _capture_baseline_failures

    # Create a tests/ dir so the candidate loop finds something to attempt.
    (tmp_path / "tests").mkdir()

    fixed_sha = "cafebabe1234abcd"

    # Bypass the real git subprocess: return a known fixed SHA so the cache paths
    # are deterministic and don't accidentally pick up real HEAD state.
    class _FakeGitResult:
        stdout: str = fixed_sha
        returncode: int = 0

    monkeypatch.setattr(host_bridge, "_git", lambda *a, **k: _FakeGitResult())

    call_count: list[int] = [0]

    def _fake_run(cmd, **kwargs):  # noqa: ANN001
        call_count[0] += 1
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 600))

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # First call: suite runs once, times out, marker written, returns [].
    result1 = _capture_baseline_failures(str(tmp_path))
    assert result1 == [], "TimeoutExpired must return []"
    assert call_count[0] == 1, "suite must run exactly once on the first timed-out call"

    # Marker file must exist in .harness/baseline/.
    baseline_dir = tmp_path / ".harness" / "baseline"
    timeout_markers = list(baseline_dir.glob("*.timeout.json"))
    assert timeout_markers, "a <sha>.timeout.json marker file must be created"
    marker_data = json.loads(timeout_markers[0].read_text(encoding="utf-8"))
    assert "timeout_s" in marker_data, "marker must contain the timeout_s value"

    # Second call: marker detected → suite must NOT re-run.
    result2 = _capture_baseline_failures(str(tmp_path))
    assert result2 == [], "marker-hit call must return []"
    assert call_count[0] == 1, (
        "suite must NOT re-run when the timeout marker already exists for this sha"
    )


# --------------------------------------------------------------------------- #
# W2-2/W2-3/W2-4: transport-shaped record_verdict failure holds the cursor    #
# open instead of downgrading + finalizing, and a sanctioned recovery path    #
# drives a stranded stage to completion.                                     #
# --------------------------------------------------------------------------- #

class _FakeDispatcherVerdictTransportFail(FakeDispatcher):
    """record_verdict fails with a transport-shaped error until `.recover()`
    flips it to succeed — simulating the SQLITE_BUSY/cold-start race that
    caused the incident this fix addresses."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.verdict_should_fail = True

    def call_mcp(self, server: str, tool: str, args: dict,
                 squad_id: str | None = None) -> dict:
        if tool == "record_verdict" and self.verdict_should_fail:
            self.calls.append((server, tool, dict(args), squad_id))
            return {"status": "failed", "timeout": True,
                    "error": "tool 'record_verdict' on 'pp_harness' timed out after 120s",
                    "phase": "call_tool", "timeout_s": 120.0}
        return super().call_mcp(server, tool, args, squad_id=squad_id)

    def recover(self) -> None:
        self.verdict_should_fail = False


def test_classify_infra_failure_transport_vs_deterministic():
    from hydra_core.host_bridge import _classify_infra_failure
    assert _classify_infra_failure(None) == "deterministic"
    assert _classify_infra_failure(RuntimeError(
        "pp ledger call 'record_verdict' returned error (status='failed'): "
        "\"tool 'record_verdict' on 'pp_harness' timed out after 120s\"")) == "transport"
    assert _classify_infra_failure(RuntimeError(
        "call_tool raised after connect: ConnectionResetError: [Errno 104]")) == "transport"
    assert _classify_infra_failure(RuntimeError(
        "pp ledger call 'record_verdict' returned error payload (status='rejected'): "
        "'vendor pinning'")) == "deterministic"
    assert _classify_infra_failure(RuntimeError(
        "validation failed: rubric_id must be a known rubric")) == "deterministic"
    # An unrecognized shape must fail the stage (deterministic), never mask a
    # real rejection by guessing "transport".
    assert _classify_infra_failure(RuntimeError("something odd happened")) == "deterministic"


def test_classify_infra_failure_venom_gate_fail_closed_is_deterministic():
    """A venom-gate fail-CLOSED rejection (dispatcher.py._venom_gate's
    gate-internal-error branch) must classify as "deterministic" even when
    its wrapped inner-exception text contains a transport-sounding phrase
    like "database is locked" -- e.g. a degraded/locked episodic audit
    store. The classification is keyed on the STRUCTURED rejection payload
    (status == "rejected", gate_error, hitl_required), not on message text,
    so this can never collide with the transport marker list no matter what
    the underlying exception says."""
    from hydra_core.host_bridge import PPLedgerError, _classify_infra_failure, _raise_on_error_payload

    # Exactly the shape dispatcher.py._venom_gate's fail-closed branch returns.
    venom_gate_payload = {
        "status": "rejected",
        "error": "venom gate internal error: database is locked",
        "hitl_required": True,
        "gate_error": True,
    }
    try:
        _raise_on_error_payload(venom_gate_payload, "record_verdict")
        assert False, "expected PPLedgerError"
    except PPLedgerError as exc:
        assert exc.payload == venom_gate_payload
        assert _classify_infra_failure(exc) == "deterministic"

    # Direct construction, in case a caller builds the exception by hand.
    exc2 = PPLedgerError(
        "pp ledger call 'record_verdict' returned error payload "
        "(status='rejected'): 'venom gate internal error: database is locked'",
        venom_gate_payload,
    )
    assert _classify_infra_failure(exc2) == "deterministic"

    # A hitl_required/gate_error payload without status=="rejected" also
    # forces deterministic via _DETERMINISTIC_PAYLOAD_KEYS.
    exc3 = PPLedgerError(
        "timeout: database is locked", {"gate_error": True},
    )
    assert _classify_infra_failure(exc3) == "deterministic"

    # A genuine transport-shaped PPLedgerError (status=="failed", no
    # deterministic payload keys) still falls through to the text markers.
    exc4 = PPLedgerError(
        "pp ledger call 'record_verdict' returned error (status='failed'): "
        "\"tool 'record_verdict' on 'pp_harness' timed out after 120s\"",
        {"status": "failed", "error": "timed out"},
    )
    assert _classify_infra_failure(exc4) == "transport"


def test_transport_verdict_failure_holds_cursor_open_not_finalized(tmp_path):
    """A transport-shaped record_verdict failure on a pass outcome must hold
    the cursor open (state='stalled_infra'), NOT downgrade to revise/surfaced
    and finalize. finalize_stage/finalize_run must never be called, and the
    original judge pending_action (call_key) must survive untouched so a
    re-issued submit_host_result can re-drive it."""
    disp = _FakeDispatcherVerdictTransportFail(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "tokens_in": 100, "tokens_out": 50, "model": "claude-opus-4"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex", "cost_usd": 0.05})

    assert res["state"] == "stalled_infra"
    assert res["status"] == "awaiting_host", "must not become a terminal status"
    assert res.get("stalled_infra") is True
    assert res["host_action"]["call_key"] == "judge-run-1-stage-1-att-1-0", (
        "pending_action must still carry the original judge call_key so a "
        "re-drive can match it"
    )
    assert disp.count("finalize_stage") == 0
    assert disp.count("finalize_run") == 0

    cursor = host_bridge.load_cursor(cfile)
    assert cursor.get("verdict_recorded_for") is None
    assert cursor.get("pending_verdict_payload", {}).get("idempotency_token") == "judge-run-1-stage-1-att-1-0"


def test_stalled_infra_redrive_completes_exactly_once(tmp_path):
    """A re-issued submit_host_result carrying the SAME call_key/result after a
    stalled_infra hold re-enters record_verdict (now succeeding), finalizes,
    and does NOT double-count the judge's cost_usd/tokens."""
    disp = _FakeDispatcherVerdictTransportFail(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "tokens_in": 100, "tokens_out": 50, "model": "claude-opus-4"})
    judge_result = {"outcome": "pass", "judge_producer": "codex", "cost_usd": 0.05,
                    "tokens_in": 20, "tokens_out": 10}
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0", result=judge_result)
    assert res["state"] == "stalled_infra"
    cost_after_stall = res["cost_usd"]

    # The underlying transport issue clears; the SAME call_key/result is
    # resubmitted (a real recovery caller resubmits exactly what it has).
    disp.recover()
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-1-stage-1-att-1-0", result=judge_result)

    assert res2["status"] == "complete"
    assert res2["cost_usd"] == cost_after_stall, (
        "re-driving the same call_key must not double-count the judge's cost_usd"
    )
    # record_verdict was called twice at the transport layer (once failed, once
    # succeeded) but pp's idempotency_token makes that safe; only ONE
    # finalize_run/finalize_stage happened.
    assert disp.count("finalize_stage") == 1
    assert disp.count("finalize_run") == 1
    # Every record_verdict call carried the SAME idempotency_token.
    tokens = {a.get("idempotency_token") for _s, t, a, _q in disp.calls
              if t == "record_verdict"}
    assert tokens == {"judge-run-1-stage-1-att-1-0"}


class _FakeDispatcherTransportFailThenLedger(FakeDispatcher):
    """Combines the W2-3 transport-fail-until-recovered behaviour with a
    per-instance verdict ledger keyed by idempotency_token (mirrors pp's
    unique index on that column via findVerdictByIdempotencyToken). Used to
    prove -- by test, not by reading call sites -- that a stalled-infra
    re-drive reuses the SAME token and that token maps to EXACTLY ONE
    verdict row even though record_verdict is invoked twice at the
    transport layer (once failed, once succeeded)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.verdict_should_fail = True
        self.verdict_ledger: dict[str, dict] = {}

    def call_mcp(self, server: str, tool: str, args: dict,
                 squad_id: str | None = None) -> dict:
        if tool == "record_verdict":
            self.calls.append((server, tool, dict(args), squad_id))
            if self.verdict_should_fail:
                return {"status": "failed", "timeout": True,
                        "error": "tool 'record_verdict' on 'pp_harness' timed out after 120s",
                        "phase": "call_tool", "timeout_s": 120.0}
            token = args.get("idempotency_token")
            if token and token in self.verdict_ledger:
                # pp's real short-circuit: same idempotency_token returns the
                # ORIGINAL row instead of inserting a duplicate.
                return {"status": "done", "result": self.verdict_ledger[token]}
            row = {"verdict_id": f"verdict-{len(self.verdict_ledger) + 1}",
                   "cross_vendor": True, "attempt_id": args.get("attempt_id")}
            if token:
                self.verdict_ledger[token] = row
            return {"status": "done", "result": row}
        return super().call_mcp(server, tool, args, squad_id=squad_id)

    def recover(self) -> None:
        self.verdict_should_fail = False


def test_stalled_infra_redrive_reuses_token_and_yields_one_verdict_row(tmp_path):
    """Retry-fix verification (item 3): a judge call that stalls on
    transport, then gets re-driven exactly the way a stalled-infra hold (or
    recover_stalled_stage) would, must (a) carry the SAME idempotency_token
    on every record_verdict attempt and (b) end up with EXACTLY ONE row in
    pp's verdict ledger for that token -- not "the code reads like it
    should", an actual assertion against a ledger that rejects/short-circuits
    duplicate tokens the way pp's unique index does.

    Also re-drives a THIRD time with the identical call_key/result after the
    stage has already completed (a duplicate host resubmit), and asserts the
    ledger still holds exactly one row -- the exactly-once property survives
    beyond the single stalled-infra recovery this scenario was built around.
    """
    disp = _FakeDispatcherTransportFailThenLedger(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "tokens_in": 100, "tokens_out": 50, "model": "claude-opus-4"})
    judge_result = {"outcome": "pass", "judge_producer": "codex", "cost_usd": 0.05,
                    "tokens_in": 20, "tokens_out": 10}
    judge_call_key = "judge-run-1-stage-1-att-1-0"

    # First attempt: transport fails, no row is written.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_call_key, result=judge_result)
    assert res["state"] == "stalled_infra"
    assert disp.verdict_ledger == {}, "a failed transport call must not write a row"

    # Re-drive with the SAME call_key/result, exactly as a stalled-infra
    # recovery caller would.
    disp.recover()
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_call_key, result=judge_result)
    assert res2["status"] == "complete"
    assert list(disp.verdict_ledger.keys()) == [judge_call_key], (
        "the re-drive must write exactly one row, under the SAME token"
    )
    assert len(disp.verdict_ledger) == 1

    # Duplicate resubmit after completion (e.g. a retried host call arriving
    # late): must not create a second row.
    res3 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_call_key, result=judge_result)
    assert len(disp.verdict_ledger) == 1, (
        "a duplicate resubmit of an already-completed judge call must not "
        f"insert a second verdict row; ledger={disp.verdict_ledger!r}"
    )


def test_recover_stalled_stage_via_resume_action(tmp_path):
    """recover_stalled_stage (the W2-4 recovery function reachable only via
    `hydra resume --action recover-stalled-stage`) drives a stalled_infra
    cursor to completion: worktree merges, finalize runs, and record_verdict
    is not double-recorded."""
    from pathlib import Path
    _init_repo(tmp_path)
    disp = _FakeDispatcherVerdictTransportFail(required_cross_vendor=True)
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-rec", run_id="run-rec",
        project_path=str(tmp_path), request_text="add a feature file",
        project_root=str(tmp_path), isolate=True)
    wt = res["host_action"]["cwd"]
    Path(wt, "feature.py").write_text("print('hi')\n", encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "added feature.py"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-rec-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["state"] == "stalled_infra"
    # The worktree must still be present -- recovery needs it.
    assert Path(wt).exists()

    disp.recover()
    rec = host_bridge.recover_stalled_stage(disp, cursor_file=res["cursor_path"])

    assert rec["status"] == "complete"
    assert rec["merge"]["merged"] is True
    assert (tmp_path / "feature.py").exists()
    assert not Path(wt).exists()
    assert disp.count("finalize_stage") == 1
    assert disp.count("finalize_run") == 1


def test_recover_stalled_stage_workflow_terminal_stalled_infra_refuses_merge(tmp_path):
    """Hydra#69 round 6 remaining-gap fix: `recover-stalled-stage` must never
    continue a terminal workflow. A `stalled_infra` cursor that WOULD pass
    (worktree still present, verdict already pass) reaches
    `host_bridge.recover_stalled_stage` with `workflow_terminal=True` (the
    caller having already read this from the authoritative checkpoint) --
    the pp-ledger bookkeeping for the already-incurred attempt/verdict still
    runs exactly once, but the worktree merge-back is refused and the branch
    is preserved for manual operator pickup instead of landing in the repo."""
    from pathlib import Path
    _init_repo(tmp_path)
    disp = _FakeDispatcherVerdictTransportFail(required_cross_vendor=True)
    res = host_bridge.begin_stage(
        disp, workflow_id="wf-rec-term", run_id="run-rec-term",
        project_path=str(tmp_path), request_text="add a feature file",
        project_root=str(tmp_path), isolate=True)
    wt = res["host_action"]["cwd"]
    Path(wt, "feature.py").write_text("print('hi')\n", encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "added feature.py"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="judge-run-rec-term-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex", "cost_usd": 0.05})
    assert res["state"] == "stalled_infra"
    assert Path(wt).exists()

    disp.recover()
    rec = host_bridge.recover_stalled_stage(
        disp, cursor_file=res["cursor_path"], workflow_terminal=True)

    assert rec["ok"] is True
    assert rec["workflow_terminal"] is True
    # Never merged -- the workflow was already terminal, so recovery must
    # refuse to land code even though the underlying stage would have passed.
    assert rec["merge"]["merged"] is False
    assert not (tmp_path / "feature.py").exists(), (
        "recovery must never land code once the workflow is terminal"
    )
    assert rec.get("preserved_branch") or rec.get("merge", {}).get("error"), (
        "the branch must be preserved / the refusal explained, not silently "
        "discarded"
    )
    # The pp-ledger bookkeeping for the already-incurred attempt/verdict
    # still ran exactly once (real spend already happened).
    assert disp.count("finalize_stage") == 1
    assert disp.count("finalize_run") == 1
    assert rec["cost_usd"] == pytest.approx(0.05)


def test_recover_stalled_stage_legacy_surfaced_shape_merges_from_branch(tmp_path):
    """The pre-fix shape: a cursor already finalized 'surfaced' with a
    preserved_branch and no verdict_recorded_for (the worktree is gone, but
    _preserve_non_complete_work already committed the change to the branch).
    Recovery must re-issue record_verdict and merge directly from the branch
    without needing a live worktree."""
    _init_repo(tmp_path)
    branch = "attended/legacy-run"
    subprocess.run(["git", "checkout", "-b", branch], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    (tmp_path / "legacy_feature.py").write_text("print('legacy')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "legacy work", "--no-verify"],
                   cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "checkout", "master"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    subprocess.run(["git", "checkout", "main"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)

    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-legacy" / "attended" / "run_legacy.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-legacy",
        "run_id": "run_legacy",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        "branch": branch,
        "preserved_branch": branch,
        "state": "surfaced",
        "outcome": "revise",
        "final_status": "surfaced",
        "cost_usd": 0.10,
        "tokens_in": 100,
        "tokens_out": 50,
        "smoke_status": None,
        "finalized": True,
        "charged": True,   # the original (buggy) submit already charged this
        "pending_verdict_payload": {
            "attempt_id": "att-1",
            "judge_producer": "codex",
            "judge_model_id": "codex-default",
            "outcome": "pass",
            "critique_md": "looks good",
            "score_json": {},
            "rubric_id": "rfc-2119-normative",
            "idempotency_token": "judge-0",
        },
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(disp, cursor_file=cfile)

    assert rec["ok"] is not False, rec.get("error")
    assert disp.count("record_verdict") == 1
    verdict_call = next(a for _s, t, a, _q in disp.calls if t == "record_verdict")
    assert verdict_call["idempotency_token"] == "judge-0"
    assert rec["merge"]["merged"] is True
    assert (tmp_path / "legacy_feature.py").exists()
    # already_charged must be honoured: the caller (CLI) is responsible for
    # skipping charge_and_gate, but recover_stalled_stage itself never touches
    # budget -- confirm the flag survives untouched.
    assert rec["already_charged"] is True


def test_recover_stalled_stage_workflow_terminal_surfaced_never_calls_merge_branch_back(
    tmp_path, monkeypatch,
):
    """Hydra#69 round 6 remaining-gap fix: the legacy 'surfaced' recovery
    shape merges directly from a preserved branch via `_merge_branch_back` --
    once the workflow is terminal, that call must never happen at all (not
    just refuse after running). Assert on the function object itself so a
    regression that re-introduces an unconditional call is caught even if
    `_merge_branch_back`'s own internals later change to look like a no-op
    success."""
    _init_repo(tmp_path)
    branch = "attended/legacy-run-terminal"
    subprocess.run(["git", "checkout", "-b", branch], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    (tmp_path / "legacy_feature_terminal.py").write_text(
        "print('legacy terminal')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "legacy work", "--no-verify"],
                   cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "checkout", "master"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    subprocess.run(["git", "checkout", "main"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)

    called = {"merge_branch_back": 0}
    real_merge = host_bridge._merge_branch_back

    def _tripwire(*a, **kw):
        called["merge_branch_back"] += 1
        return real_merge(*a, **kw)

    monkeypatch.setattr(host_bridge, "_merge_branch_back", _tripwire)

    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-legacy-term" / "attended" / "run_legacy_term.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-legacy-term",
        "run_id": "run_legacy_term",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        "branch": branch,
        "preserved_branch": branch,
        "state": "surfaced",
        "outcome": "revise",
        "final_status": "surfaced",
        "cost_usd": 0.10,
        "tokens_in": 100,
        "tokens_out": 50,
        "smoke_status": None,
        "finalized": True,
        "charged": False,
        "pending_verdict_payload": {
            "attempt_id": "att-1",
            "judge_producer": "codex",
            "judge_model_id": "codex-default",
            "outcome": "pass",
            "critique_md": "looks good",
            "score_json": {},
            "rubric_id": "rfc-2119-normative",
            "idempotency_token": "judge-terminal-0",
        },
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(
        disp, cursor_file=cfile, workflow_terminal=True)

    assert called["merge_branch_back"] == 0, (
        "_merge_branch_back must never be called once the workflow is terminal"
    )
    assert rec["ok"] is True
    assert rec["workflow_terminal"] is True
    assert rec["merge"]["merged"] is False
    assert rec["merge"]["error"] == "workflow_terminal"
    assert not (tmp_path / "legacy_feature_terminal.py").exists(), (
        "the branch's work must never land in repo_root once terminal"
    )
    # The branch itself is untouched (recovery never ran a merge against it),
    # so it is still exactly as recoverable as before this call.
    chk = subprocess.run(["git", "rev-parse", "--verify", branch], cwd=tmp_path,
                         capture_output=True, text=True)
    assert chk.returncode == 0, "the preserved branch must survive a terminal refusal"
    # The pp-ledger reconciliation (record_verdict for the already-incurred
    # attempt) still ran exactly once.
    assert disp.count("record_verdict") == 1


def test_recover_stalled_stage_legacy_surfaced_failing_smoke_reverts_merge(tmp_path, monkeypatch):
    """WS2 fix: in the legacy 'surfaced' recovery shape the merge from the
    preserved branch necessarily runs before smoke can (the worktree is
    already gone, so repo_root is the only place left to run it). If smoke
    then FAILS, the recovery must not leave the merge silently landed while
    the cursor/pp ledger both say 'surfaced' -- it must revert the merge
    commit it just created, and the repo's actual file state (not a mock call
    count) must prove the code did not stay in the tree."""
    _init_repo(tmp_path)
    base_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    branch = "attended/legacy-run-failing-smoke"
    subprocess.run(["git", "checkout", "-b", branch], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    (tmp_path / "legacy_feature.py").write_text("print('legacy')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "legacy work", "--no-verify"],
                   cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "checkout", "master"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    subprocess.run(["git", "checkout", "main"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)

    # Override the autouse "smoke always passes" fixture: this test needs the
    # post-merge smoke to FAIL to exercise the revert path.
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("fail", "unit tests failed"))

    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-legacy2" / "attended" / "run_legacy2.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-legacy2",
        "run_id": "run_legacy2",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        "branch": branch,
        "preserved_branch": branch,
        "state": "surfaced",
        "outcome": "revise",
        "final_status": "surfaced",
        "cost_usd": 0.10,
        "tokens_in": 100,
        "tokens_out": 50,
        "smoke_status": None,
        "finalized": True,
        "charged": True,
        "pending_verdict_payload": {
            "attempt_id": "att-1",
            "judge_producer": "codex",
            "judge_model_id": "codex-default",
            "outcome": "pass",
            "critique_md": "looks good",
            "score_json": {},
            "rubric_id": "rfc-2119-normative",
            "idempotency_token": "judge-1",
        },
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(disp, cursor_file=cfile)

    assert rec["ok"] is not False, rec.get("error")
    # The merge itself must have succeeded (that part of the ordering is
    # unchanged and correct) ...
    assert rec["merge"]["merged"] is True
    # ... but since smoke failed, the code must not remain in the tree: the
    # merge commit must have been reverted, and the repo's HEAD must be back
    # at the pre-merge base (the observable that actually matters, not a
    # mocked call count).
    assert rec["merge"]["reverted"] is True
    head_after = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    assert head_after != base_sha  # a revert commit was added, not a hard reset
    assert not (tmp_path / "legacy_feature.py").exists(), (
        "smoke failed but the merged file is still present in the working "
        "tree -- the merge was not actually reverted")
    # The cursor and pp ledger both agree the stage did not pass.
    assert rec["status"] == "surfaced"
    assert rec["final_status"] == "surfaced"


def test_recover_stalled_stage_surfaced_no_preserved_branch_falls_back_to_branch(tmp_path):
    """A cleanly-committed engineer leaves the worktree with nothing
    uncommitted, so `_preserve_non_complete_work` never sets
    `preserved_branch` -- but `cursor["branch"]` still names the real branch
    with every commit. Recovery must fall back to it instead of refusing, and
    must record on the cursor + trace which branch it used and that it came
    from the fallback (not preserved_branch)."""
    _init_repo(tmp_path)
    branch = "attended/clean-commit-run"
    subprocess.run(["git", "checkout", "-b", branch], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    (tmp_path / "clean_feature.py").write_text("print('clean')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "clean work", "--no-verify"],
                   cwd=tmp_path, capture_output=True, text=True)
    subprocess.run(["git", "checkout", "master"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)
    subprocess.run(["git", "checkout", "main"], cwd=tmp_path,
                   capture_output=True, text=True, check=False)

    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-clean" / "attended" / "run_clean.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-clean",
        "run_id": "run_clean",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        "branch": branch,
        # NOTE: no preserved_branch -- the engineer committed everything
        # cleanly, so _preserve_non_complete_work never ran/never set it.
        "state": "surfaced",
        "outcome": "revise",
        "final_status": "surfaced",
        "cost_usd": 0.10,
        "tokens_in": 100,
        "tokens_out": 50,
        "smoke_status": None,
        "finalized": True,
        "charged": True,
        "pending_verdict_payload": {
            "attempt_id": "att-1",
            "judge_producer": "codex",
            "judge_model_id": "codex-default",
            "outcome": "pass",
            "critique_md": "looks good",
            "score_json": {},
            "rubric_id": "rfc-2119-normative",
            "idempotency_token": "judge-clean-0",
        },
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(disp, cursor_file=cfile)

    assert rec["ok"] is not False, rec.get("error")
    assert rec["merge"]["merged"] is True
    assert (tmp_path / "clean_feature.py").exists()
    saved = host_bridge.load_cursor(cfile)
    assert saved["recovery_branch"] == branch
    assert saved["recovery_branch_source"] == "branch_fallback"


def test_recover_stalled_stage_surfaced_no_branch_at_all_refuses(tmp_path):
    """When neither preserved_branch nor a valid cursor['branch'] exists,
    recovery must still refuse cleanly with a clear error rather than
    fabricating a branch to merge from."""
    _init_repo(tmp_path)
    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-nobranch" / "attended" / "run_nobranch.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-nobranch",
        "run_id": "run_nobranch",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        # branch names a ref that was never created (e.g. gc'd or never
        # pushed) -- must not be treated as recoverable.
        "branch": "attended/never-existed",
        "state": "surfaced",
        "outcome": "revise",
        "final_status": "surfaced",
        "finalized": True,
        "charged": True,
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(disp, cursor_file=cfile)

    assert rec["ok"] is False
    assert "no recoverable" in rec["error"] or "no preserved_branch" in rec["error"]
    assert disp.count("record_verdict") == 0


def test_recover_stalled_stage_branch_with_no_commits_beyond_base_surfaces_honestly(tmp_path):
    """The fallback branch exists but was branched off HEAD and never
    advanced (no commits beyond base) -- there is nothing to merge.
    Recovery must surface `no_changes_to_merge` honestly rather than
    reporting success."""
    _init_repo(tmp_path)
    branch = "attended/empty-branch-run"
    subprocess.run(["git", "branch", branch], cwd=tmp_path,
                   capture_output=True, text=True, check=False)

    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-empty" / "attended" / "run_empty.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-empty",
        "run_id": "run_empty",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        "branch": branch,
        "state": "surfaced",
        "outcome": "revise",
        "final_status": "surfaced",
        "finalized": True,
        "charged": True,
        "pending_verdict_payload": {
            "attempt_id": "att-1",
            "judge_producer": "codex",
            "judge_model_id": "codex-default",
            "outcome": "pass",
            "critique_md": "looks good",
            "score_json": {},
            "rubric_id": "rfc-2119-normative",
            "idempotency_token": "judge-empty-0",
        },
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(disp, cursor_file=cfile)

    assert rec["ok"] is False
    assert "no_changes_to_merge" in rec["error"]
    saved = host_bridge.load_cursor(cfile)
    # Must not claim complete/passed when there was nothing to merge.
    assert saved.get("final_status") != "complete"


def test_revert_merge_commit_conflict_clean_abort(tmp_path):
    """When git revert fails but nothing else is wrong with repo_root, the
    subsequent `git revert --abort` succeeds and cleanly restores the repo.
    This must be distinguishable, on the repo's REAL state, from the case
    where the abort itself fails (next test).

    A revert of the tip commit against a working tree that exactly matches
    it can never conflict on its own (the reverse patch is guaranteed to
    apply cleanly against the very tree it was diffed from) -- the only real
    way `git revert` fails here is exactly the "unrelated concurrent
    activity" scenario named in the fix: a pre-existing, already-in-progress
    (and independently abortable) revert sequencer left on an unrelated file.
    That is reproduced for real below (an actual `git revert --no-commit`
    that genuinely conflicts on `g.txt`), not simulated. The observable that
    proves a clean abort: no revert sequencer state is left behind
    (`.git/REVERT_HEAD` absent, `git status --porcelain` empty), the
    unrelated file is restored to its pre-seed content, and HEAD is
    unchanged."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    (tmp_path / "g.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c0", "--no-verify"], tmp_path)

    (tmp_path / "g.txt").write_text("y\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c1-seed-target", "--no-verify"], tmp_path)
    seed_target_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    (tmp_path / "g.txt").write_text("z\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c2", "--no-verify"], tmp_path)

    _git(["checkout", "-b", "feature"], tmp_path)
    (tmp_path / "conflict.py").write_text("feature-change\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "cf", "--no-verify"], tmp_path)

    _git(["checkout", base_branch], tmp_path)
    pre_merge_base = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    merge_res = _git(["merge", "--no-ff", "--no-edit", "feature"], tmp_path)
    assert merge_res.returncode == 0, merge_res.stderr
    merge_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    # Seed a REAL, independently-abortable conflicted revert sequencer on the
    # unrelated g.txt (context "y" no longer matches current "z" -- a
    # genuine conflict, not a dirty-tree preflight refusal), then leave it
    # dangling exactly as unrelated concurrent activity would.
    seed = _git(["revert", "--no-commit", seed_target_sha], tmp_path)
    assert seed.returncode != 0, "expected the seed revert to genuinely conflict"
    assert (tmp_path / ".git" / "REVERT_HEAD").exists()
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == merge_sha

    out = host_bridge._revert_merge_commit(
        str(tmp_path), merge_sha, expected_base=pre_merge_base)

    assert out["reverted"] is False
    assert out["abort_failed"] is False
    assert out["abort_state"] == "clean"
    assert out["error"] and "revert_failed" in out["error"]
    assert "abort_failed" not in out["error"]

    # Real observables (not a mock call count): the sequencer state left by
    # the seeded conflict is gone, the unrelated file is back to its clean
    # pre-seed content, and HEAD never moved -- proof the abort actually ran
    # for real and restored repo_root.
    assert not (tmp_path / ".git" / "REVERT_HEAD").exists()
    status = _git(["status", "--porcelain"], tmp_path).stdout
    assert status.strip() == "", f"expected a clean repo after abort, got: {status!r}"
    assert (tmp_path / "g.txt").read_text(encoding="utf-8") == "z\n"
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == merge_sha


def test_revert_merge_commit_preflight_refusal_is_not_reported_as_abort_failed(tmp_path):
    """Regression guard for the false-positive the naive fix would have
    introduced: when `git revert` refuses BEFORE ever starting a sequencer
    (here, a dirty uncommitted edit overlapping the file it must touch --
    git's real, unmocked "local changes would be overwritten" preflight
    check), the subsequent `git revert --abort` legitimately exits nonzero
    ("no revert in progress") even though repo_root was never left dirty by
    this call at all. Checking the abort's exit code alone would misreport
    this extremely common shape as abort_failed=True and send an operator to
    inspect a repo that was already clean. The real observable that proves
    it: no sequencer state (`.git/REVERT_HEAD` / `.git/sequencer`) was ever
    created, so `abort_failed` must be False even though `git revert --abort`
    itself returned nonzero."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    (tmp_path / "conflict.py").write_text("line1\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c1", "--no-verify"], tmp_path)

    _git(["checkout", "-b", "feature2"], tmp_path)
    (tmp_path / "conflict.py").write_text("feature-change\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c2-feature", "--no-verify"], tmp_path)

    _git(["checkout", base_branch], tmp_path)
    pre_merge_base = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    merge_res = _git(["merge", "--no-ff", "--no-edit", "feature2"], tmp_path)
    assert merge_res.returncode == 0
    merge_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    # Dirty uncommitted edit overlapping the file the revert must touch --
    # git refuses the revert upfront, before any sequencer exists.
    (tmp_path / "conflict.py").write_text("uncommitted-dirty-edit\n", encoding="utf-8")

    out = host_bridge._revert_merge_commit(
        str(tmp_path), merge_sha, expected_base=pre_merge_base)

    assert out["reverted"] is False
    # The key assertion this test exists for: NOT abort_failed, despite
    # `git revert --abort` itself having exited nonzero underneath.
    assert out["abort_failed"] is False
    assert out["error"] and "revert_failed" in out["error"]
    assert "abort_failed" not in out["error"]

    # Real observables: no sequencer was ever created (nothing to clean up),
    # the dirty edit git refused to touch is untouched, and HEAD never moved.
    assert not (tmp_path / ".git" / "REVERT_HEAD").exists()
    assert (tmp_path / "conflict.py").read_text(encoding="utf-8") == "uncommitted-dirty-edit\n"
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == merge_sha


def test_revert_merge_commit_genuine_abort_failure_leaves_sequencer_state(tmp_path, monkeypatch):
    """The failure mode this fix targets for real: a genuine sequencer is
    active (seeded exactly as in the clean-abort test -- a real, conflicting
    `git revert --no-commit` on an unrelated file, left dangling as unrelated
    concurrent activity would) and the abort that should tear it down does
    not. Only the `revert --abort` call itself is intercepted to not execute
    (simulating e.g. a permission/lock failure on that specific operation);
    the preceding revert failure and the seeded conflict are both real,
    unmocked git state. The distinguishing observable from the clean-abort
    case: the sequencer file genuinely still exists on disk afterward."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    (tmp_path / "g.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c0", "--no-verify"], tmp_path)

    (tmp_path / "g.txt").write_text("y\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c1-seed-target", "--no-verify"], tmp_path)
    seed_target_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    (tmp_path / "g.txt").write_text("z\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c2", "--no-verify"], tmp_path)

    _git(["checkout", "-b", "feature3"], tmp_path)
    (tmp_path / "conflict.py").write_text("feature-change\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "cf", "--no-verify"], tmp_path)

    _git(["checkout", base_branch], tmp_path)
    pre_merge_base = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    merge_res = _git(["merge", "--no-ff", "--no-edit", "feature3"], tmp_path)
    assert merge_res.returncode == 0, merge_res.stderr
    merge_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    seed = _git(["revert", "--no-commit", seed_target_sha], tmp_path)
    assert seed.returncode != 0, "expected the seed revert to genuinely conflict"
    assert (tmp_path / ".git" / "REVERT_HEAD").exists()

    real_git = host_bridge._git

    def _sabotage_abort_only(args, cwd, *a, **k):
        if args[:2] == ["revert", "--abort"]:
            # Do NOT run the real abort -- the seeded sequencer state is left
            # exactly as-is, as if the abort attempt itself failed to tear
            # it down (disk lock, permission error, etc).
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout="",
                stderr="fatal: simulated abort failure (sequencer untouched)",
            )
        return real_git(args, cwd, *a, **k)

    monkeypatch.setattr(host_bridge, "_git", _sabotage_abort_only)

    out = host_bridge._revert_merge_commit(
        str(tmp_path), merge_sha, expected_base=pre_merge_base)

    assert out["reverted"] is False
    assert out["abort_failed"] is True
    assert out["abort_state"] == "active"
    assert out["error"] and "abort_failed" in out["error"]

    # Real observable that distinguishes this from both the clean-abort case
    # AND the preflight-refusal case: the sequencer state is still genuinely
    # present on disk -- repo_root was NOT restored, which is exactly what
    # the operator needs to know before retrying anything.
    assert (tmp_path / ".git" / "REVERT_HEAD").exists()
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == merge_sha


def test_revert_merge_commit_active_vs_unknown_produce_distinguishable_state(tmp_path, monkeypatch):
    """Regression guard against a future bool-collapse: ``abort_failed`` is
    True for BOTH the "active" (genuine sequencer left dirty) and "unknown"
    (git dir unresolvable, cleanliness unverified) cases -- that shared bool
    is exactly the kind of value a future consumer could key on and silently
    discard the distinction ``abort_state`` exists to preserve. This test
    pins that ``abort_state`` (and the error text derived from it) must stay
    genuinely different between the two cases, not merely the same truthy
    ``abort_failed``, using two real, independently-seeded scenarios rather
    than mocked call counts.

    Scenario A ("active"): a real conflicting sequencer is seeded and the
    `revert --abort` call is sabotaged to not run, so the sequencer
    genuinely remains on disk afterward -- mirrors
    test_revert_merge_commit_genuine_abort_failure_leaves_sequencer_state.

    Scenario B ("unknown"): the same seeded conflict, but only
    `rev-parse --git-dir` is sabotaged; the real `revert --abort`
    underneath is left unmocked and genuinely succeeds, so the repo is
    actually clean afterward, but the function never got to verify that --
    mirrors
    test_revert_merge_commit_uninspectable_git_dir_fails_toward_abort_failed.

    If a future change collapsed both branches onto a single
    ``abort_failed`` bool without keeping ``abort_state``/error text
    distinct, this test fails."""

    def _seed_conflicted_merge(repo_path, branch_name):
        _init_repo(repo_path)
        base_branch = subprocess.run(
            ["git", "branch", "--show-current"], cwd=repo_path,
            capture_output=True, text=True, check=False,
        ).stdout.strip()

        (repo_path / "g.txt").write_text("x\n", encoding="utf-8")
        _git(["add", "-A"], repo_path)
        _git(["commit", "-m", "c0", "--no-verify"], repo_path)

        (repo_path / "g.txt").write_text("y\n", encoding="utf-8")
        _git(["add", "-A"], repo_path)
        _git(["commit", "-m", "c1-seed-target", "--no-verify"], repo_path)
        seed_target_sha = _git(["rev-parse", "HEAD"], repo_path).stdout.strip()

        (repo_path / "g.txt").write_text("z\n", encoding="utf-8")
        _git(["add", "-A"], repo_path)
        _git(["commit", "-m", "c2", "--no-verify"], repo_path)

        _git(["checkout", "-b", branch_name], repo_path)
        (repo_path / "conflict.py").write_text("feature-change\n", encoding="utf-8")
        _git(["add", "-A"], repo_path)
        _git(["commit", "-m", "cf", "--no-verify"], repo_path)

        _git(["checkout", base_branch], repo_path)
        pre_merge_base = _git(["rev-parse", "HEAD"], repo_path).stdout.strip()
        merge_res = _git(["merge", "--no-ff", "--no-edit", branch_name], repo_path)
        assert merge_res.returncode == 0, merge_res.stderr
        merge_sha = _git(["rev-parse", "HEAD"], repo_path).stdout.strip()

        seed = _git(["revert", "--no-commit", seed_target_sha], repo_path)
        assert seed.returncode != 0, "expected the seed revert to genuinely conflict"
        assert (repo_path / ".git" / "REVERT_HEAD").exists()
        return merge_sha, pre_merge_base

    # Scenario A: sequencer genuinely stays active (abort sabotaged).
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    merge_sha_a, pre_merge_base_a = _seed_conflicted_merge(repo_a, "feature-active")
    real_git = host_bridge._git

    def _sabotage_abort_only(args, cwd, *a, **k):
        if args[:2] == ["revert", "--abort"]:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout="",
                stderr="fatal: simulated abort failure (sequencer untouched)",
            )
        return real_git(args, cwd, *a, **k)

    monkeypatch.setattr(host_bridge, "_git", _sabotage_abort_only)
    out_active = host_bridge._revert_merge_commit(
        str(repo_a), merge_sha_a, expected_base=pre_merge_base_a)
    monkeypatch.undo()

    # Scenario B: sequencer state genuinely unverifiable (git-dir sabotaged),
    # even though the real abort underneath actually succeeds.
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()
    merge_sha_b, pre_merge_base_b = _seed_conflicted_merge(repo_b, "feature-unknown")
    real_git_b = host_bridge._git

    def _sabotage_git_dir_resolution(args, cwd, *a, **k):
        if args[:2] == ["rev-parse", "--git-dir"]:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=128, stdout="",
                stderr="fatal: simulated inability to resolve the git dir",
            )
        return real_git_b(args, cwd, *a, **k)

    monkeypatch.setattr(host_bridge, "_git", _sabotage_git_dir_resolution)
    out_unknown = host_bridge._revert_merge_commit(
        str(repo_b), merge_sha_b, expected_base=pre_merge_base_b)
    monkeypatch.undo()

    # Both share the same truthy abort_failed bool -- that alone must not
    # be treated as proof the two cases are the same.
    assert out_active["abort_failed"] is True
    assert out_unknown["abort_failed"] is True

    # The distinguishing fact must survive as a distinct abort_state value.
    assert out_active["abort_state"] == "active"
    assert out_unknown["abort_state"] == "unknown"
    assert out_active["abort_state"] != out_unknown["abort_state"]

    # And as distinct, non-overlapping error markers -- a consumer reading
    # only out["error"] must also be able to tell the two apart.
    assert out_active["error"] and "sequencer state still present" in out_active["error"]
    assert "abort_state_unknown" not in out_active["error"]
    assert out_unknown["error"] and "abort_state_unknown" in out_unknown["error"]
    assert "sequencer state still present" not in out_unknown["error"]

    # Confirm the two real, independently-seeded repos actually ended up in
    # different physical states, so the distinction being pinned above is
    # real and not an artifact of identical mocking.
    assert (repo_a / ".git" / "REVERT_HEAD").exists()
    assert not (repo_b / ".git" / "REVERT_HEAD").exists()


def test_revert_merge_commit_uninspectable_git_dir_fails_toward_abort_failed(tmp_path, monkeypatch):
    """Regression guard for the fail-open defect: if repo_root's git dir
    cannot be resolved after the abort attempt, that is a THIRD, distinct
    fact from both "sequencer active" and "sequencer clean" -- the state is
    genuinely unverified, and the function must fail TOWARD abort_failed
    (report it as unresolved, not silently as clean).

    This seeds a REAL dangling conflicted sequencer, then only intercepts
    the `git rev-parse --git-dir` call (simulating e.g. a disk or permission
    error at exactly that check) -- the real `git revert --abort` call
    underneath is left completely unmodified and genuinely runs, and
    genuinely succeeds at cleaning up the seeded conflict (confirmed below
    by an independent filesystem check that bypasses the function). The
    point this proves: even though the repo ends up ACTUALLY clean, the
    function must not report "clean" -- it never got to verify that, so it
    must report "unknown" regardless of what really happened. It is not
    allowed to peek at ground truth or get credit for a lucky outcome; only
    a real, completed check is allowed to produce "clean"."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    (tmp_path / "g.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c0", "--no-verify"], tmp_path)

    (tmp_path / "g.txt").write_text("y\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c1-seed-target", "--no-verify"], tmp_path)
    seed_target_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    (tmp_path / "g.txt").write_text("z\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "c2", "--no-verify"], tmp_path)

    _git(["checkout", "-b", "feature5"], tmp_path)
    (tmp_path / "conflict.py").write_text("feature-change\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "cf", "--no-verify"], tmp_path)

    _git(["checkout", base_branch], tmp_path)
    pre_merge_base = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    merge_res = _git(["merge", "--no-ff", "--no-edit", "feature5"], tmp_path)
    assert merge_res.returncode == 0, merge_res.stderr
    merge_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    seed = _git(["revert", "--no-commit", seed_target_sha], tmp_path)
    assert seed.returncode != 0, "expected the seed revert to genuinely conflict"
    assert (tmp_path / ".git" / "REVERT_HEAD").exists()

    real_git = host_bridge._git

    def _sabotage_git_dir_resolution(args, cwd, *a, **k):
        if args[:2] == ["rev-parse", "--git-dir"]:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=128, stdout="",
                stderr="fatal: simulated inability to resolve the git dir",
            )
        return real_git(args, cwd, *a, **k)

    monkeypatch.setattr(host_bridge, "_git", _sabotage_git_dir_resolution)

    out = host_bridge._revert_merge_commit(
        str(tmp_path), merge_sha, expected_base=pre_merge_base)

    assert out["reverted"] is False
    # The key assertions this test exists for: uninspectable fails TOWARD
    # abort_failed=True, with a marker distinct from the "found active" case
    # -- an operator reading the error must be able to tell "we checked and
    # it's dirty" apart from "we couldn't check at all".
    assert out["abort_state"] == "unknown"
    assert out["abort_failed"] is True
    assert out["error"] and "abort_state_unknown" in out["error"]
    assert "sequencer state still present" not in out["error"]

    # Independent real observable (bypassing the function's own -- sabotaged
    # -- git-dir check): the real, unmodified `git revert --abort` call
    # underneath actually ran and actually succeeded, so the sequencer is
    # genuinely gone and the repo is genuinely clean. The function had no
    # way to know that (its own visibility into that fact was cut), and
    # correctly reported "unknown" / abort_failed=True anyway -- proving it
    # fails toward "go look" on real ignorance rather than defaulting to
    # "clean" just because that happens to match reality here.
    assert not (tmp_path / ".git" / "REVERT_HEAD").exists()
    status = _git(["status", "--porcelain"], tmp_path).stdout
    assert status.strip() == ""


def test_revert_merge_commit_resolves_git_dir_for_linked_worktree(tmp_path):
    """The abort-vs-state check must resolve repo_root's REAL git dir via
    `git rev-parse --git-dir`, not assume `<repo_root>/.git` -- for a linked
    worktree that assumption is wrong (the git dir lives under the main
    repo's `.git/worktrees/<name>`), which would make the sequencer-state
    check silently never fire (permanently see "no state" and always report
    abort_failed=False, masking genuine failures) or, if some other path
    assumption were used, look in the wrong place entirely. Reproduce the
    exact clean-abort scenario from the dedicated test above, but with
    repo_root itself being a real `git worktree add` checkout, and confirm
    the function still correctly proves via the worktree's real git dir that
    the abort actually cleaned up the seeded conflict."""
    from pathlib import Path

    main_repo = tmp_path / "main"
    main_repo.mkdir()
    _init_repo(main_repo)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=main_repo,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    (main_repo / "g.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "-A"], main_repo)
    _git(["commit", "-m", "c0", "--no-verify"], main_repo)

    (main_repo / "g.txt").write_text("y\n", encoding="utf-8")
    _git(["add", "-A"], main_repo)
    _git(["commit", "-m", "c1-seed-target", "--no-verify"], main_repo)
    seed_target_sha = _git(["rev-parse", "HEAD"], main_repo).stdout.strip()

    (main_repo / "g.txt").write_text("z\n", encoding="utf-8")
    _git(["add", "-A"], main_repo)
    _git(["commit", "-m", "c2", "--no-verify"], main_repo)

    _git(["checkout", "-b", "feature4"], main_repo)
    (main_repo / "conflict.py").write_text("feature-change\n", encoding="utf-8")
    _git(["add", "-A"], main_repo)
    _git(["commit", "-m", "cf", "--no-verify"], main_repo)
    _git(["checkout", base_branch], main_repo)

    wt_path = tmp_path / "linked-wt"
    wt_branch = "attended/linked-wt"
    wt_res = _git(["worktree", "add", "-b", wt_branch, str(wt_path), base_branch], main_repo)
    assert wt_res.returncode == 0, wt_res.stderr
    assert not (wt_path / ".git").is_dir(), "expected a linked worktree (gitdir file, not a real .git dir)"

    pre_merge_base = _git(["rev-parse", "HEAD"], wt_path).stdout.strip()
    merge_res = _git(["merge", "--no-ff", "--no-edit", "feature4"], wt_path)
    assert merge_res.returncode == 0, merge_res.stderr
    merge_sha = _git(["rev-parse", "HEAD"], wt_path).stdout.strip()

    seed = _git(["revert", "--no-commit", seed_target_sha], wt_path)
    assert seed.returncode != 0, "expected the seed revert to genuinely conflict"

    # The real git dir for this worktree, resolved the same way the fix
    # does -- used only to assert on, never assumed by the test setup above.
    real_git_dir = Path(
        _git(["rev-parse", "--git-dir"], wt_path).stdout.strip()
    )
    if not real_git_dir.is_absolute():
        real_git_dir = wt_path / real_git_dir
    assert real_git_dir.resolve() != (wt_path / ".git").resolve()
    assert (real_git_dir / "REVERT_HEAD").exists()

    out = host_bridge._revert_merge_commit(
        str(wt_path), merge_sha, expected_base=pre_merge_base)

    assert out["reverted"] is False
    assert out["abort_failed"] is False
    assert out["abort_state"] == "clean"
    assert out["error"] and "revert_failed" in out["error"]

    # Real observable, checked at the worktree's actual git dir (not
    # `<wt_path>/.git`): the seeded sequencer is genuinely gone.
    assert not (real_git_dir / "REVERT_HEAD").exists()
    status = _git(["status", "--porcelain"], wt_path).stdout
    assert status.strip() == "", f"expected a clean worktree after abort, got: {status!r}"


# --------------------------------------------------------------------------- #
# Merge no-op / already-merged detection (data-loss fix)                      #
# --------------------------------------------------------------------------- #
# _merge_branch_back's old guard only caught "branch tip IS current HEAD"
# (branch_sha == base). For a branch that was ALREADY merged earlier (tip
# is an ANCESTOR of HEAD, not equal to it), `git merge --no-ff --no-edit
# <branch>` prints "Already up to date.", exits 0, and creates no commit --
# yet the old code unconditionally read `rev-parse HEAD` afterward and
# reported it as a fabricated "merged" sha. `recover_stalled_stage` then
# reverted that unrelated commit on any non-passing outcome. These tests
# pin the fix (before/after HEAD comparison) and its downstream safety
# consequence.

def test_merge_branch_back_already_merged_branch_reports_no_merge_no_sha(tmp_path):
    """A branch whose tip is an ancestor of HEAD (already merged earlier)
    must be reported as merged=False with the already_merged marker and NO
    sha -- not a fabricated merged=True pointing at whatever unrelated
    commit HEAD already was.

    This is the test that FAILS if Fix 1 is reverted: with the old
    branch_sha == base guard, branch_sha (an ancestor, not equal to base)
    does not match and the code falls through to git merge, which no-ops,
    then unconditionally reports merged=True with HEAD's unrelated sha."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    branch = "attended/already-merged"
    _git(["checkout", "-b", branch], tmp_path)
    (tmp_path / "feature.py").write_text("print(1)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "feature work", "--no-verify"], tmp_path)
    _git(["checkout", base_branch], tmp_path)

    # Merge it in for real, exactly once, BEFORE calling the function under
    # test -- this is what "already merged" means.
    merge_res = _git(["merge", "--no-ff", "--no-edit", branch], tmp_path)
    assert merge_res.returncode == 0, merge_res.stderr

    # An unrelated later commit lands on HEAD -- this is the commit that
    # must NOT be mistaken for a fresh merge of `branch`.
    (tmp_path / "unrelated.py").write_text("print(2)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "unrelated later work", "--no-verify"], tmp_path)
    unrelated_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    out = host_bridge._merge_branch_back(str(tmp_path), branch)

    assert out["merged"] is False
    assert out["sha"] is None
    assert out["error"] == "already_merged"
    # The repo must be untouched -- no new commit, no rewritten HEAD.
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == unrelated_sha


def test_merge_branch_back_genuine_merge_still_works_and_reports_base(tmp_path):
    """The real merge path is unaffected by the fix: a branch with genuine
    new commits merges normally, reports merged=True with the new sha, and
    now additionally reports the pre-merge base for provenance."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    pre_merge_base = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    branch = "attended/genuine-merge"
    _git(["checkout", "-b", branch], tmp_path)
    (tmp_path / "feature2.py").write_text("print(2)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "feature2 work", "--no-verify"], tmp_path)
    _git(["checkout", base_branch], tmp_path)

    out = host_bridge._merge_branch_back(str(tmp_path), branch)

    assert out["merged"] is True
    assert out["error"] is None
    assert out["base"] == pre_merge_base
    head = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    assert out["sha"] == head
    assert head != pre_merge_base
    assert (tmp_path / "feature2.py").exists()


def test_merge_branch_back_tip_equals_head_still_reports_no_changes_to_merge(tmp_path):
    """The fast-path guard (branch tip IS current HEAD) must still work and
    remain distinguishable from already_merged."""
    _init_repo(tmp_path)
    head = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    branch = "attended/tip-equals-head"
    _git(["branch", branch], tmp_path)  # branch created AT current HEAD, no new commits

    out = host_bridge._merge_branch_back(str(tmp_path), branch)

    assert out["merged"] is False
    assert out["sha"] is None
    assert out["error"] == "no_changes_to_merge"
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == head


def test_revert_merge_commit_refuses_provenance_mismatch_even_when_head_equals_it(tmp_path):
    """Fix 2's safety invariant: _revert_merge_commit must refuse to revert
    a commit it did not create, EVEN WHEN HEAD == merge_sha (the only
    precondition the old code checked). This reproduces the live
    incident's core defect directly: a caller passes a sha that happens to
    be HEAD but was never produced by merging from the caller's claimed
    expected_base.

    This is the test that FAILS if Fix 2 is reverted (or expected_base is
    dropped/ignored): the old code has no way to distinguish "a merge
    commit this call produced" from "literally any commit that happens to
    be HEAD right now", so it would proceed to revert unrelated_sha below,
    discarding an operator's real work."""
    _init_repo(tmp_path)

    # A commit that is NOT a merge this recovery created -- an ordinary
    # single-parent commit an operator made, standing in for the live
    # incident's "merge of a different branch carrying a real fix".
    (tmp_path / "operator_work.py").write_text("print(3)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "operators real work", "--no-verify"], tmp_path)
    unrelated_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    # A claimed "expected_base" that does NOT match this commit's parent --
    # the mismatch that must trigger refusal.
    bogus_base = "0" * 40

    out = host_bridge._revert_merge_commit(
        str(tmp_path), unrelated_sha, expected_base=bogus_base)

    assert out["reverted"] is False
    assert "provenance_mismatch" in out["error"]
    # The repo must be completely untouched -- no revert attempted at all.
    assert _git(["rev-parse", "HEAD"], tmp_path).stdout.strip() == unrelated_sha
    assert (tmp_path / "operator_work.py").exists()
    status = _git(["status", "--porcelain"], tmp_path).stdout
    assert status.strip() == ""


def test_revert_merge_commit_accepts_matching_provenance_and_still_reverts(tmp_path):
    """The provenance guard must not break the legitimate case: a real
    merge commit whose mainline parent genuinely equals the caller's
    observed expected_base still reverts correctly."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    pre_merge_base = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    branch = "attended/provenance-ok"
    _git(["checkout", "-b", branch], tmp_path)
    (tmp_path / "feature3.py").write_text("print(3)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "feature3 work", "--no-verify"], tmp_path)
    _git(["checkout", base_branch], tmp_path)

    merge_res = _git(["merge", "--no-ff", "--no-edit", branch], tmp_path)
    assert merge_res.returncode == 0, merge_res.stderr
    merge_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    out = host_bridge._revert_merge_commit(
        str(tmp_path), merge_sha, expected_base=pre_merge_base)

    assert out["reverted"] is True
    assert not (tmp_path / "feature3.py").exists()


def test_recover_stalled_stage_already_merged_branch_reproduces_live_incident(tmp_path):
    """Direct reproduction of the live incident: a repo with an
    already-merged branch, plus an UNRELATED LATER commit at HEAD carrying
    real operator work, driven through recover_stalled_stage with a
    non-passing outcome. The unrelated commit must survive intact -- no
    revert of any kind may touch it.

    Before the fix, this exact shape caused _merge_branch_back to report
    merged=True with the unrelated commit's sha, and the subsequent revert
    (triggered by the non-passing outcome below) discarded it."""
    _init_repo(tmp_path)
    base_branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path,
        capture_output=True, text=True, check=False,
    ).stdout.strip()

    branch = "attended/already-merged-recovery"
    _git(["checkout", "-b", branch], tmp_path)
    (tmp_path / "old_feature.py").write_text("print(4)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "old feature work", "--no-verify"], tmp_path)
    _git(["checkout", base_branch], tmp_path)
    merge_res = _git(["merge", "--no-ff", "--no-edit", branch], tmp_path)
    assert merge_res.returncode == 0, merge_res.stderr

    # This stands in for the "760b2bb" commit in the live incident: a real,
    # unrelated, later merge carrying a genuine fix that must never be
    # silently reverted.
    (tmp_path / "important_fix.py").write_text("print(5)\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-m", "unrelated real fix landed later", "--no-verify"], tmp_path)
    protected_sha = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()

    disp = FakeDispatcher()
    cfile = tmp_path / ".hydra" / "wf-incident" / "attended" / "run_incident.json"
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cursor = {
        "schema": host_bridge.CURSOR_SCHEMA,
        "kind": "engineering",
        "workflow_id": "wf-incident",
        "run_id": "run_incident",
        "stage_id": "stage-1",
        "attempt_id": "att-1",
        "project_path": str(tmp_path),
        "repo_root": str(tmp_path),
        "branch": branch,
        "preserved_branch": branch,
        "state": "surfaced",
        "outcome": "revise",  # non-passing outcome
        "final_status": "surfaced",
        "cost_usd": 0.10,
        "tokens_in": 100,
        "tokens_out": 50,
        "smoke_status": None,
        "finalized": True,
        "charged": True,
        "pending_verdict_payload": {
            "attempt_id": "att-1",
            "judge_producer": "codex",
            "judge_model_id": "codex-default",
            "outcome": "revise",
            "critique_md": "needs work",
            "score_json": {},
            "rubric_id": "rfc-2119-normative",
            "idempotency_token": "judge-incident-0",
        },
        "merge": {"merged": False, "error": "discarded_non_complete"},
    }
    host_bridge.save_cursor(cfile, cursor)

    rec = host_bridge.recover_stalled_stage(disp, cursor_file=cfile)

    # Recovery correctly fails to merge (there was nothing new to merge from
    # the already-merged branch) -- but the point of this test is what did
    # NOT happen: no revert of the protected, unrelated commit.
    assert rec["merge"]["merged"] is False
    assert rec["merge"]["error"] == "already_merged"
    assert rec["merge"].get("reverted") is not True
    head_after = _git(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    assert head_after == protected_sha, (
        "the unrelated, already-landed commit was touched by recovery -- "
        "this is the exact data-loss shape from the live incident")
    assert (tmp_path / "important_fix.py").exists()
    assert (tmp_path / "old_feature.py").exists()


# --------------------------------------------------------------------------- #
# E2-28 — squad host_action prompt carries full Hydra context                  #
# --------------------------------------------------------------------------- #

def test_squad_stage_prompt_carries_hydra_context(tmp_path):
    """The squad host_action prompt must be reproducible from the trace alone:
    Hydra context block, root goal, task description and budget constraints."""
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-e228", task_id="task-11", squad_slug="executive",
        entrypoint="agent-impersonation", lead_agent="executive-suite:boardroom",
        pack_cwd=str(tmp_path), request_text="Decompose goal + budget split",
        project_root=str(tmp_path),
        goal="Build Hydra Pulse, a live workflow dashboard",
        envelope_id="env-42",
        upstream_refs=["envelope:env-1 (executive)", "episodic:wf-e228/plan"],
        budget_usd=20.0, budget_remaining_usd=17.5,
        risk="high", priority="P1",
        acceptance_criteria=["A budget split per squad", "One page of rationale"],
    )
    prompt = res["host_action"]["prompt"]
    assert prompt.startswith("## Hydra context")
    assert "workflow_id: wf-e228" in prompt
    assert "task_id: task-11" in prompt
    assert "squad: executive" in prompt
    assert "envelope_id: env-42" in prompt
    assert "envelope:env-1 (executive)" in prompt
    assert "episodic:wf-e228/plan" in prompt
    assert "Build Hydra Pulse, a live workflow dashboard" in prompt
    assert "Decompose goal + budget split" in prompt
    assert "17.50 remaining of 20.00 total" in prompt
    assert "risk: high" in prompt
    assert "priority: P1" in prompt
    assert "- A budget split per squad" in prompt
    # The bare planner label stays available for hosts that want just the task.
    assert res["host_action"]["task_description"] == "Decompose goal + budget split"


def test_squad_stage_prompt_degrades_without_context(tmp_path):
    """With no optional context the prompt still carries identity + the task,
    and marks the missing fields explicitly rather than omitting them."""
    res = host_bridge.begin_squad_stage(
        workflow_id="wf-bare", task_id="task-12", squad_slug="garland",
        entrypoint="claude-skill", lead_agent="calliope",
        pack_cwd=str(tmp_path), request_text="draft the brand brief",
        project_root=str(tmp_path))
    prompt = res["host_action"]["prompt"]
    assert "workflow_id: wf-bare" in prompt
    assert "envelope_id: (none)" in prompt
    assert "upstream_refs: (none)" in prompt
    assert "acceptance_criteria: (none)" in prompt
    assert "budget_usd: unknown" in prompt
    assert "draft the brand brief" in prompt
    assert res["host_action"]["task_description"] == "draft the brand brief"


def test_squad_prompt_builder_omits_raw_upstream_content():
    """Hard rule 3: only handles cross a squad boundary, never blobs. The
    builder has no parameter that could carry raw upstream artifact text."""
    import inspect
    params = set(inspect.signature(host_bridge._build_squad_prompt).parameters)
    assert "upstream_refs" in params
    assert not {"upstream_text", "upstream_content", "artifacts"} & params


# --------------------------------------------------------------------------- #
# E2-27: judge_model_id validation / normalization                            #
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _clear_judge_pin_cache():
    """The doctor probe is cached process-wide; keep tests independent."""
    host_bridge._reset_judge_model_pin_cache()
    yield
    host_bridge._reset_judge_model_pin_cache()


class _FakeDispatcherWithDoctor(FakeDispatcher):
    """FakeDispatcher serving pp's doctor judge_capabilities map, and
    enforcing pp's real record_verdict judge-model pin."""

    def __init__(self, *, enforce_pin: bool = True, **kw):
        super().__init__(**kw)
        self._enforce_pin = enforce_pin
        self.verdicts: list[dict] = []

    def call_mcp(self, server, tool, args, squad_id=None):
        if tool == "doctor":
            self.calls.append((server, tool, dict(args), squad_id))
            return {"status": "done", "result": {"judge_capabilities": {
                "codex": {"critique_model": "gpt-5.6-terra",
                          "escalated_critique_model": "gpt-5.6-sol",
                          "allowed_critique_models": [
                              "gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna"]},
                "agy": {"critique_model": "gemini-3.8-flash-medium",
                        "escalated_critique_model": "gemini-3.1-pro-high",
                        "allowed_critique_models": [
                            "gemini-3.8-flash-high", "gemini-3.8-flash-medium",
                            "gemini-3.8-flash-low", "gemini-3.7-flash-high",
                            "gemini-3.7-flash-medium", "gemini-3.7-flash-low",
                            "gemini-3.1-pro-high", "gemini-3.1-pro-low"]},
                "claude": {"critique_model": None},
            }}}
        if tool == "record_verdict":
            self.calls.append((server, tool, dict(args), squad_id))
            self.verdicts.append(dict(args))
            if self._enforce_pin and args.get("judge_producer") == "codex" \
                    and args.get("judge_model_id") not in {"gpt-5.6-terra", "gpt-5.6-sol"}:
                return {"status": "failed", "error": (
                    "judge_producer=codex must record judge_model_id in "
                    "{gpt-5.6-terra, gpt-5.6-sol} because pp_codex.critique is pinned "
                    "to those models (default or escalated)")}
            return {"status": "done", "result": {"verdict_id": "v-1"}}
        return super().call_mcp(server, tool, args, squad_id)


def _drive_to_judge(disp, tmp_path, gate_type=None):
    res = _begin(disp, tmp_path, gate_type=gate_type)
    cfile = res["cursor_path"]
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "model": "claude-opus-4-8"})
    return cfile, res


def test_judge_host_action_carries_allowed_model_ids(tmp_path):
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    _cfile, res = _drive_to_judge(disp, tmp_path)
    allowed = res["host_action"]["allowed_judge_model_ids"]
    assert allowed["codex"] == ["gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna"]
    assert allowed["agy"][:2] == ["gemini-3.8-flash-medium", "gemini-3.1-pro-high"]
    assert allowed["claude"] == []
    # The instruction the host relays to the judge names the pinned ids.
    assert "allowed_judge_model_ids" in res["host_action"]["instructions"]
    assert "Never invent" in res["host_action"]["instructions"]
    # doctor ran read-only under the engineering RBAC scope.
    assert ("pp_harness", "doctor", {}, "engineering") in disp.calls


def test_mislabeled_codex_model_id_is_normalized_not_fatal(tmp_path):
    """E2-27: the live incident -- a judge reporting gpt-5.1-codex on a PASS.

    The verdict must be recorded against pp's pinned id, the stage must
    complete, and the judge's own claim must be preserved for audit.
    """
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, _ = _drive_to_judge(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile,
        call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.1-codex", "cost_usd": 0.05})

    assert res["status"] == "complete"
    assert res["final_status"] == "complete"
    assert res["stage_outcome"] == "pass"
    assert len(disp.verdicts) == 1
    v = disp.verdicts[0]
    assert v["judge_model_id"] == "gpt-5.6-terra"
    assert v["judge_producer"] == "codex"
    assert v["score_json"]["judge_model_id_reported"] == "gpt-5.1-codex"


def test_missing_model_id_normalizes_to_pin(tmp_path):
    """A judge that reports no model id must not send a made-up default."""
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, _ = _drive_to_judge(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile,
        call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "ok",
                "judge_producer": "codex", "cost_usd": 0.05})
    assert res["status"] == "complete"
    assert disp.verdicts[0]["judge_model_id"] == "gpt-5.6-terra"
    assert disp.verdicts[0]["score_json"]["judge_model_id_reported"] is None


def test_escalated_codex_model_id_passes_through(tmp_path):
    """gpt-5.6-sol is a legitimate pp escalation -- do NOT rewrite it to gpt-5.6-terra."""
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, _ = _drive_to_judge(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile,
        call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "ok",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-sol", "cost_usd": 0.05})
    assert res["status"] == "complete"
    assert disp.verdicts[0]["judge_model_id"] == "gpt-5.6-sol"
    assert "judge_model_id_reported" not in disp.verdicts[0]["score_json"]


def test_same_vendor_claude_model_id_is_not_normalized(tmp_path):
    """pp pins no Claude critique model -- the reported id must survive."""
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=False)
    cfile, _ = _drive_to_judge(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile,
        call_key="judge-run-1-stage-1-att-1-0",
        result={"outcome": "pass", "critique_md": "ok",
                "judge_producer": "claude-same-vendor-host",
                "judge_model_id": "claude-haiku-4", "cost_usd": 0.02})
    assert res["status"] == "complete"
    assert disp.verdicts[0]["judge_model_id"] == "claude-haiku-4"
    assert disp.verdicts[0]["judge_producer"] == "claude-same-vendor-host"


def test_record_verdict_pin_error_is_retryable_cursor_stays_await_judge(tmp_path):
    """E2-27 (3): a pp pin rejection must NOT surface a passing stage.

    Simulated by emptying the pin map so host-side normalization is a no-op
    and the mislabeled id reaches pp, exactly as it did before this fix.
    """
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]
    host_bridge._JUDGE_MODEL_PIN_CACHE = {"codex": (), "agy": (), "claude": ()}

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.1-codex", "cost_usd": 0.05})

    assert res["ok"] is False
    assert res["retryable"] is True
    assert "must record judge_model_id" in res["error"]
    assert "allowed_judge_model_ids" in res
    # Cursor is NOT terminal and the same judge step is still pending.
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_judge"
    assert res["host_action"]["call_key"] == judge_key
    assert disp.count("finalize_stage") == 0
    assert disp.count("finalize_run") == 0
    assert host_bridge.load_cursor(cfile)["state"] == "await_judge"

    # A corrected resubmit under the SAME call_key completes the stage.
    host_bridge._reset_judge_model_pin_cache()
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-terra", "cost_usd": 0.05})
    assert res2["status"] == "complete"
    assert res2["final_status"] == "complete"
    # Judge cost was accrued exactly once across both submits.
    assert res2["cost_usd"] == pytest.approx(0.15)


def test_unknown_judge_producer_is_retryable_without_advancing(tmp_path):
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "ok",
                "judge_producer": "definitely-not-a-vendor",
                "judge_model_id": "who-knows", "cost_usd": 0.05})

    assert res["ok"] is False and res["retryable"] is True
    assert "not a supported judge vendor" in res["error"]
    assert sorted(res["allowed_judge_model_ids"]) == ["agy", "claude", "codex"]
    assert res["state"] == "await_judge"
    assert res["host_action"]["call_key"] == judge_key
    # Nothing was written to the pp ledger and no judge cost was accrued.
    assert disp.count("record_verdict") == 0
    assert res["cost_usd"] == pytest.approx(0.10)   # generate only


def test_unknown_judge_producer_correction_budget_is_bounded(tmp_path):
    """A host that keeps re-reporting a bad producer must not livelock."""
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True,
                                     enforce_pin=False)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]
    bad = {"outcome": "pass", "critique_md": "ok",
           "judge_producer": "definitely-not-a-vendor",
           "judge_model_id": "who-knows", "cost_usd": 0.05}

    for _ in range(host_bridge._MAX_JUDGE_MODEL_CORRECTIONS):
        res = host_bridge.submit_host_result(
            disp, cursor_file=cfile, call_key=judge_key, result=dict(bad))
        assert res["ok"] is False

    # Budget exhausted -- the stage proceeds instead of bouncing forever.
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key, result=dict(bad))
    assert res.get("retryable") is not True
    assert res["state"] in host_bridge._TERMINAL
    assert disp.count("record_verdict") == 1


# ─── B2: cross-vendor judge PRODUCER selection + engine-side failover ────────
#
# pp's gate_eligible_judges returns preferred_producers in raw pool order
# ([codex, agy, claude] filtered to other vendors), which is NOT the same as
# the authoritative generator->judge mapping in pp's judge-cross-vendor.md.
# _judge_vendor_chain implements that mapping directly so a claude generator
# is not always routed to codex.

def test_judge_vendor_chain_codex_generator_prefers_agy():
    chain = host_bridge._judge_vendor_chain("codex", "code_style", ["agy", "claude"])
    assert chain[0] == "agy"


def test_judge_vendor_chain_agy_generator_prefers_codex():
    chain = host_bridge._judge_vendor_chain("agy", "code_style", ["codex", "claude"])
    assert chain[0] == "codex"


def test_judge_vendor_chain_claude_generator_security_spec_contract_prefers_codex():
    """B9 PART 2 — Hydra's operator-decided tiebreak INVERTS pp's own mapping
    (pp prefers agy for security/spec): security/spec/contract all route a
    claude generator to codex."""
    chain = host_bridge._judge_vendor_chain("claude", "security", ["agy", "codex"])
    assert chain[0] == "codex"
    chain = host_bridge._judge_vendor_chain("claude", "spec", ["agy", "codex"])
    assert chain[0] == "codex"
    chain = host_bridge._judge_vendor_chain("claude", "contract", ["agy", "codex"])
    assert chain[0] == "codex"


def test_judge_vendor_chain_claude_generator_design_prefers_agy():
    """B9 PART 2 — the design (architecture) gate is the one case Hydra routes
    to agy for a claude generator, INVERTING pp's own codex preference."""
    chain = host_bridge._judge_vendor_chain("claude", "design", ["codex", "agy"])
    assert chain[0] == "agy"


def test_judge_vendor_chain_claude_generator_default_defers_to_pp_order():
    """No security/spec/contract/design signal -- pp's own preferred order wins
    (still not hard-coded, and still a real vendor pp actually offered)."""
    chain = host_bridge._judge_vendor_chain("claude", "code_style", ["agy", "codex"])
    assert chain[0] == "agy"


def test_judge_vendor_chain_always_offers_both_cross_vendors_as_fallback():
    """Even with an empty/short preferred_producers hint (e.g. the legacy
    FakeDispatcher's gate_eligible_judges stub), the chain still offers the
    other cross-vendor lane so engine-side failover always has somewhere to
    go."""
    chain = host_bridge._judge_vendor_chain("claude", "code_style", [])
    assert set(chain) == {"codex", "agy"}


class _FakeDispatcherWithAllowedJudges(FakeDispatcher):
    """FakeDispatcher whose gate_eligible_judges response carries a real
    `allowed_judges` closing lane, like pp's actual response shape."""

    def __init__(self, *, preferred_producers, **kw):
        super().__init__(**kw)
        self._preferred_producers = preferred_producers

    def call_mcp(self, server, tool, args, squad_id=None):
        if tool == "gate_eligible_judges":
            self.calls.append((server, tool, dict(args), squad_id))
            return {"status": "done", "result": {
                "required_cross_vendor": self._required_cross,
                "rubric_id": "rfc-2119-normative",
                "allowed_judges": [{
                    "agent": "judge-cross-vendor", "tier": "cross_vendor",
                    "preferred_producers": self._preferred_producers,
                    "preferred_models": [],
                    "closing": True,
                }],
            }}
        return super().call_mcp(server, tool, args, squad_id)


def test_judge_host_action_carries_selected_judge_producer(tmp_path):
    """The host_action must name the SELECTED producer (from the mapping),
    not just leave the host to infer it from the agent type."""
    disp = _FakeDispatcherWithAllowedJudges(
        required_cross_vendor=True, preferred_producers=["codex", "agy"])
    res = _begin(disp, tmp_path)
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10, "model": "claude-opus-4-8"})
    host_action = res["host_action"]
    # generator is "claude" (the attended engineer); gate_type is code_style
    # (no security/spec/contract/design signal) so pp's own preferred order
    # (codex first here) is honored.
    assert host_action["judge_producer"] == "codex"
    assert "preferred_models" in host_action
    assert "judge_producer=" in host_action["instructions"]


def test_judge_vendor_failover_on_judge_tool_failed(tmp_path):
    """A judge that cannot reach its assigned vendor's CLI must NOT silently
    substitute another vendor itself -- the engine reissues the SAME call_key
    pointed at the next chain entry, and traces attended.judge_vendor_failover."""
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]
    first_producer = judge_res["host_action"]["judge_producer"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"judge_tool_failed": True,
                "reason": f"{first_producer} CLI not configured",
                "vendor": first_producer, "model": None})

    assert res["ok"] is False
    assert res["retryable"] is True
    next_producer = res["judge_producer"]
    assert next_producer != first_producer
    assert res["state"] == "await_judge"
    assert res["host_action"]["call_key"] == judge_key
    assert res["host_action"]["judge_producer"] == next_producer
    # Nothing was recorded to the pp ledger for the failed attempt.
    assert disp.count("record_verdict") == 0

    # The corrected resubmit (now against the failed-over vendor) completes
    # the stage normally.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": next_producer,
                "judge_model_id": (host_bridge.allowed_judge_model_ids(disp)
                                    .get(next_producer) or [None])[0],
                "cost_usd": 0.05})
    assert res2["status"] == "complete"
    assert disp.count("record_verdict") == 1


def test_judge_vendor_failover_exhausted_surfaces_stage(tmp_path):
    """When every vendor in the chain has failed, the stage surfaces instead
    of looping forever."""
    disp = _FakeDispatcherWithDoctor(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    chain = host_bridge.load_cursor(cfile)["judge_vendor_chain"]
    assert len(chain) >= 2

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"judge_tool_failed": True, "reason": "vendor A down",
                "vendor": chain[0], "model": None})
    assert res["ok"] is False and res["retryable"] is True

    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=res["host_action"]["call_key"],
        result={"judge_tool_failed": True, "reason": "vendor B down too",
                "vendor": res["judge_producer"], "model": None})

    assert res2["status"] == "surfaced"
    assert res2["state"] in host_bridge._TERMINAL
    assert disp.count("record_verdict") == 0


def test_judge_vendor_chain_excludes_generator_vendor_even_when_pp_pref_includes_it():
    """Regression: pp's real response never lists the generator's own vendor in
    preferred_producers (gates.ts:499 filters it), but this function must not
    trust that -- a malformed/legacy response listing it must never let a
    same-vendor lane into the failover chain (that would trip F31 on failover)."""
    chain = host_bridge._judge_vendor_chain("codex", "code_style", ["codex", "agy"])
    assert "codex" not in chain
    assert chain == ["agy"]

    chain = host_bridge._judge_vendor_chain("agy", "code_style", ["agy", "codex"])
    assert "agy" not in chain
    assert chain == ["codex"]

    # claude generator, no security/spec/contract/design signal: the
    # malformed pp_pref lists "claude" itself first -- primary must still
    # be guarded to a real cross-vendor pick, and "claude" must never appear
    # anywhere in the chain.
    chain = host_bridge._judge_vendor_chain("claude", "code_style", ["claude", "codex", "agy"])
    assert "claude" not in chain
    assert chain[0] == "codex"


def test_judge_vendor_chain_never_leaks_generator_vendor_for_every_gate_type():
    """B9: exhaustive guard -- for EVERY pp gate_type and EVERY generator
    vendor, the generator's own vendor must never appear anywhere in the
    returned chain. A previous round's judge caught exactly this leak."""
    from hydra_core.squad_node import _PP_GATE_TYPES

    for gate_type in sorted(_PP_GATE_TYPES) + [None, "unknown_gate_type"]:
        for generator in ("codex", "agy", "claude"):
            chain = host_bridge._judge_vendor_chain(
                generator, gate_type, ["codex", "agy", "claude"])
            assert generator not in chain, (
                f"generator={generator!r} gate_type={gate_type!r} chain={chain!r}"
            )
            assert chain, f"empty chain for generator={generator!r} gate_type={gate_type!r}"


# ─── B9: real gate_type reaches _judge_vendor_chain end-to-end ──────────────
#
# The bug this closes: gate_type_used was hardcoded to _pp_gate_type("code",
# "code_style") at every call site, so gate_type NEVER carried real signal
# into _judge_vendor_chain and the security/spec/contract/design tiebreak
# branches were unreachable dead code. These tests drive the real host_bridge
# entry points (begin_stage -> submit_host_result) and assert the actual
# gate_type argument _judge_vendor_chain receives, proving the plumbing (not
# just the pure function) is fixed.

def test_begin_stage_gate_type_reaches_judge_vendor_chain_design(tmp_path):
    """A stage opened with gate_type='design' (e.g. an ARCH_RFC-triggered
    attended task) must select an agy primary judge for the claude generator
    -- the old hardcoded code_style default would have selected codex via
    pp's own preferred_producers order instead."""
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path, gate_type="design")
    # B9 site 1 (host_bridge.begin_stage): the resolved gate_type is
    # persisted on the cursor.
    cursor = host_bridge.load_cursor(res["cursor_path"])
    assert cursor["gate_type"] == "design"

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "model": "claude-opus-4-8"})
    # B9 site 2 (the submit-host-result judge-routing step): the SAME
    # gate_type reaches gate_eligible_judges and _judge_vendor_chain.
    gate_call = next(a for (s, t, a, _sq) in disp.calls if t == "gate_eligible_judges")
    assert gate_call["gate_type"] == "design"
    assert res["host_action"]["judge_producer"] == "agy"


def test_begin_stage_gate_type_reaches_judge_vendor_chain_security(tmp_path):
    """gate_type='security' (e.g. a PRD-triggered attended task) must select
    codex for the claude generator -- Hydra's operator-decided inversion of
    pp's own agy-for-security preference."""
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path, gate_type="security")
    cursor = host_bridge.load_cursor(res["cursor_path"])
    assert cursor["gate_type"] == "security"

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "edited foo.py", "cost_usd": 0.10,
                "model": "claude-opus-4-8"})
    gate_call = next(a for (s, t, a, _sq) in disp.calls if t == "gate_eligible_judges")
    assert gate_call["gate_type"] == "security"
    assert res["host_action"]["judge_producer"] == "codex"


def test_begin_stage_no_gate_type_falls_back_to_code_style_default(tmp_path):
    """No gate_type signal (the planner-dispatched default case) must still
    fall through to the documented code_style DEFAULT, unchanged from before
    this fix."""
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin(disp, tmp_path)
    cursor = host_bridge.load_cursor(res["cursor_path"])
    assert cursor["gate_type"] == "code_style"


# --------------------------------------------------------------------------- #
# Hydra#71: attended generate-failure classifier discarded committed work    #
# --------------------------------------------------------------------------- #
#
# The attended host engineer COMMITS its work in the candidate worktree
# (unlike the headless drive loop, which the harness commits on the run's
# behalf later). `_apply_generate` used to attribute a run's changes from the
# uncommitted-dirty-set delta ONLY, so a host that committed its work showed
# `wrote_changes=False` -- and any narration-marker substring in the host's
# own prose summary (reporting the PROJECT's real test/build output) then
# looked, to the marker-classifier, like codex reporting its own sandbox was
# blocked with nothing written. Real, committed work was surfaced as a
# generate failure and its worktree (including untracked evidence excluded
# from the branch commit) was deleted.

def _begin_isolated(disp, tmp_path, monkeypatch, **kw):
    """Like `_begin` but against a REAL git repo with worktree isolation
    live, so the host `engineer` subagent commits into an actual linked
    worktree exactly like the real attended flow (`begin_stage`'s default
    `isolate=True`)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wt-root"))
    return host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(repo), request_text="implement the thing",
        project_root=str(repo), **kw)


def _commit_file(work_path, rel, content, message="engineer commit"):
    p = Path(work_path) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    _git(["add", "-A"], work_path)
    _git(["-c", "user.email=e@e.test", "-c", "user.name=Engineer",
          "commit", "-m", message, "--no-verify"], work_path)


def test_committed_work_with_soft_narration_text_is_not_discarded(tmp_path, monkeypatch):
    """Hydra#71 test (a): the host commits changes and its summary contains
    soft narration substrings describing the PROJECT's own test output. The
    stage must proceed to await_judge (not error), and changed_paths must
    list the committed files (commit-aware attribution)."""
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin_isolated(disp, tmp_path, monkeypatch)
    work_path = res["host_action"]["cwd"]
    _commit_file(work_path, "foo.py", "print('hi')\n")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": ("Implemented the fix. In the project's own test "
                          "run, one test timed out after 1800 s and a "
                          "fixture reported permission denied on a scratch "
                          "path -- both pre-existing and unrelated to this "
                          "change."),
                "cost_usd": 0.10, "tokens_in": 100, "tokens_out": 50,
                "model": "claude-opus-4-8"})
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_judge"
    cursor = host_bridge.load_cursor(res["cursor_path"])
    assert cursor["changed_paths"] == ["foo.py"]
    assert disp.count("record_attempt") == 1
    _, _, attempt_args, _sq = next(
        c for c in disp.calls if c[1] == "record_attempt")
    assert attempt_args["status"] == "ok"


def test_marker_text_with_no_attributed_changes_is_not_a_failure_on_attended_path(
        tmp_path, monkeypatch):
    """Hydra#71 fix (2), isolated from fix (1): a host result whose prose
    contains soft narration marker substrings must never be marker-classified
    on the attended path -- even when the run attributed NO commits/dirty
    changes at all (unlike test (a), which also exercises commit-aware
    attribution). Only the empty-output-with-no-changes hard case still
    fails (see the next test)."""
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin_isolated(disp, tmp_path, monkeypatch)
    # No files committed/edited in work_path -- wrote_changes will be False.
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": ("One test timed out after 1800 s and a fixture "
                          "reported permission denied on a scratch path; "
                          "both pre-existing and unrelated to this change."),
                "cost_usd": 0.05, "model": "claude-opus-4-8"})
    assert res["status"] == "awaiting_host"
    assert res["state"] == "await_judge"


def test_empty_text_no_changes_is_still_a_generate_failure(tmp_path, monkeypatch):
    """Hydra#71 test (b): a host result with empty text and NO commits/dirty
    changes is still a genuine generate failure -- the one hard case the
    attended path keeps."""
    disp = FakeDispatcher()
    res = _begin_isolated(disp, tmp_path, monkeypatch)
    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "", "cost_usd": 0.0, "model": "claude-opus-4-8"})
    assert res["status"] == "surfaced"
    assert res["state"] == "surfaced"
    assert "no output" in (res.get("error") or "").lower()


def test_reflexion_retry_attributes_only_its_own_new_commits(tmp_path, monkeypatch):
    """Hydra#71 test (d): a Reflexion×1 retry (generate-1) must attribute only
    the commits IT made, relative to its own base -- not re-attribute (or
    lose) the first attempt's commit."""
    disp = FakeDispatcher(required_cross_vendor=True)
    res = _begin_isolated(disp, tmp_path, monkeypatch)
    cfile = res["cursor_path"]
    work_path = res["host_action"]["cwd"]
    _commit_file(work_path, "attempt0.py", "v0\n")

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "first pass", "cost_usd": 0.05,
                "model": "claude-opus-4-8"})
    assert res["state"] == "await_judge"
    judge_call_key_0 = res["host_action"]["call_key"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_call_key_0,
        result={"outcome": "revise", "critique_md": "needs work",
                "judge_producer": "codex", "cost_usd": 0.02})
    assert res["state"] == "await_generate"
    assert res["host_action"]["call_key"] == "generate-1"

    cursor_mid = host_bridge.load_cursor(cfile)
    assert cursor_mid["changed_paths"] == ["attempt0.py"]

    _commit_file(work_path, "attempt1.py", "v1\n")
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-1",
        result={"text": "revised", "cost_usd": 0.05,
                "model": "claude-opus-4-8"})
    assert res["state"] == "await_judge"
    cursor_after = host_bridge.load_cursor(cfile)
    assert set(cursor_after["changed_paths"]) == {"attempt0.py", "attempt1.py"}


def test_generate_failure_preserves_untracked_evidence_before_worktree_removal(
        tmp_path, monkeypatch):
    """Hydra#71 test (e): on a genuine generate failure, untracked evidence
    excluded from the preserved-branch commit (``.harness/`` -- see
    ``_BYPRODUCT_PATTERNS``) must be copied out before the worktree is
    removed, and its location reported on the terminal result."""
    disp = FakeDispatcher()
    res = _begin_isolated(disp, tmp_path, monkeypatch)
    work_path = Path(res["host_action"]["cwd"])
    # Excluded so it is genuinely untracked/byproduct evidence, not something
    # the dirty-set attribution would (correctly) count as run-scoped work —
    # mirrors what `_write_worktree_gitexcludes` sets up on any preserve call.
    host_bridge._write_worktree_gitexcludes(str(work_path))
    evidence_dir = work_path / ".harness"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    (evidence_dir / "run.log").write_text("evidence of what happened\n",
                                          encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "", "cost_usd": 0.0, "model": "claude-opus-4-8"})
    assert res["status"] == "surfaced"
    assert res.get("preserved_evidence_path"), res
    preserved = Path(res["preserved_evidence_path"])
    assert (preserved / ".harness" / "run.log").exists()
    assert (preserved / ".harness" / "run.log").read_text(encoding="utf-8") == \
        "evidence of what happened\n"
    # The worktree itself is really gone (disk reclaimed) -- this is a copy,
    # not a reason to skip the removal.
    assert not work_path.exists()


def _begin_isolated_with_fixture(disp, tmp_path, monkeypatch, populate):
    """Like ``_begin_isolated``, but ``populate(repo_path)`` runs BEFORE the
    base commit -- so the fixture files it creates are already committed
    (part of the linked worktree's checkout) rather than freshly untracked
    edits the run itself would be attributed as having made. Used by the
    evidence-preservation bound tests, which need the worktree to hold
    pre-existing on-disk files WITHOUT that presence itself counting as
    ``wrote_changes`` and turning an intended generate failure into a
    (correctly) non-failing empty-summary success."""
    repo = tmp_path / "repo"
    repo.mkdir()
    populate(repo)
    _init_repo(repo)
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wt-root"))
    return host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(repo), request_text="implement the thing",
        project_root=str(repo))


def test_evidence_preserves_build_logs_excludes_binaries_and_node_modules(
        tmp_path, monkeypatch):
    """Hydra#71 follow-up: bound what evidence preservation copies.

    ``build/`` is a multi-gigabyte output tree on the repos that surfaced
    #71 -- only small report files are candidates, never build binaries or
    a whole ``build/`` tree, and vendor caches like ``node_modules`` are
    never descended into at all."""
    def _populate(repo: Path) -> None:
        # A ctest-shaped log under build/logs -- eligible evidence.
        log_dir = repo / "build" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "ctest.log").write_text("1/1 tests passed\n", encoding="utf-8")
        # A large build binary directly under build/ (not under
        # logs/Testing) -- never a candidate regardless of size: build
        # output, not a report.
        big_binary = repo / "build" / "engine.bin"
        with open(big_binary, "wb") as fh:
            fh.seek(25 * 1024 * 1024 - 1)
            fh.write(b"\0")
        # A log nested under node_modules/**/build/ -- the whole subtree
        # must never be descended into, even though it superficially
        # matches "build/**/logs".
        nm_log_dir = repo / "node_modules" / "somepkg" / "build" / "logs"
        nm_log_dir.mkdir(parents=True, exist_ok=True)
        (nm_log_dir / "vendor.log").write_text("vendor noise\n", encoding="utf-8")

    disp = FakeDispatcher()
    res = _begin_isolated_with_fixture(disp, tmp_path, monkeypatch, _populate)

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "", "cost_usd": 0.0, "model": "claude-opus-4-8"})
    assert res["status"] == "surfaced"
    preserved = Path(res["preserved_evidence_path"])

    assert (preserved / "build" / "logs" / "ctest.log").read_text(
        encoding="utf-8") == "1/1 tests passed\n"
    assert not (preserved / "build" / "engine.bin").exists()
    assert not (preserved / "node_modules").exists()

    manifest = json.loads((preserved / "manifest.json").read_text(encoding="utf-8"))
    copied_paths = {c["path"].replace("\\", "/") for c in manifest["copied"]}
    assert "build/logs/ctest.log" in copied_paths
    assert not any("engine.bin" in p for p in copied_paths)
    assert not any("node_modules" in p for p in copied_paths)
    # node_modules was pruned outright -- it never even reaches "skipped".
    skipped_paths = {s["path"].replace("\\", "/") for s in manifest["skipped"]}
    assert not any("node_modules" in p for p in skipped_paths)


def test_evidence_enforces_size_caps_and_records_skips_in_manifest(
        tmp_path, monkeypatch):
    """Hydra#71 follow-up: a per-file cap and a total-per-run cap
    (``HYDRA_EVIDENCE_MAX_BYTES``) bound the copy even for eligible
    report-shaped files; anything declined is listed in ``manifest.json``
    with its path/size/reason so nothing is silently dropped."""
    def _populate(repo: Path) -> None:
        evidence_dir = repo / ".harness"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / "a_small.log").write_text("x" * 50, encoding="utf-8")
        # Exceeds the per-file cap (100 bytes) on its own.
        (evidence_dir / "b_oversized.log").write_text("y" * 200, encoding="utf-8")
        # Under the per-file cap alone, but (processed after a_small.log,
        # alphabetically) pushes the run past the total cap (100 bytes)
        # once a_small.log's 50 bytes are already counted.
        (evidence_dir / "c_second.log").write_text("z" * 90, encoding="utf-8")

    disp = FakeDispatcher()
    # Small caps so modest fixture files exercise them without real
    # multi-megabyte writes.
    monkeypatch.setattr(host_bridge, "_EVIDENCE_PER_FILE_MAX_BYTES", 100)
    monkeypatch.setenv("HYDRA_EVIDENCE_MAX_BYTES", "100")
    res = _begin_isolated_with_fixture(disp, tmp_path, monkeypatch, _populate)

    res = host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"], call_key="generate-0",
        result={"text": "", "cost_usd": 0.0, "model": "claude-opus-4-8"})
    assert res["status"] == "surfaced"
    preserved = Path(res["preserved_evidence_path"])

    assert (preserved / ".harness" / "a_small.log").exists()
    assert not (preserved / ".harness" / "b_oversized.log").exists()
    assert not (preserved / ".harness" / "c_second.log").exists()

    manifest = json.loads((preserved / "manifest.json").read_text(encoding="utf-8"))
    skipped = {s["path"].replace("\\", "/"): s["reason"] for s in manifest["skipped"]}
    assert "exceeds_per_file_cap" in skipped[".harness/b_oversized.log"]
    assert "exceeds_total_cap" in skipped[".harness/c_second.log"]
    copied = {c["path"].replace("\\", "/") for c in manifest["copied"]}
    assert copied == {".harness/a_small.log"}


# --------------------------------------------------------------------------- #
# Hydra#72: judge_model_source / judge_override_reason provenance forwarding  #
# --------------------------------------------------------------------------- #
#
# pp's recordVerdict (daemon/src/orchestrator/runs.ts:981-1057) defaults
# judge_model_source to "default" when the caller omits it, which in turn
# requires judge_model_id to BE the vendor's pinned default model
# (runs.ts:1029,1045-1057) -- so an attended verdict reporting any OTHER
# pp-allowed model (the escalated pin, or any other allowed_models member)
# was unconditionally rejected. `_FakeDispatcherEnforcingProvenance` below
# reimplements that real three-part contract (allow-list, source enum + pin
# match, override-reason length) so these tests fail the SAME way the live
# bug did with the fix reverted.

class _FakeDispatcherEnforcingProvenance(_FakeDispatcherWithDoctor):
    """Enforces pp's real record_verdict provenance rules (runs.ts:1006-1057),
    not just the judge_model_id pin `_FakeDispatcherWithDoctor` checks."""

    _POLICY = {
        "codex": {
            "default": "gpt-5.6-terra", "escalated": "gpt-5.6-sol",
            "allowed": {"gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna"},
        },
        "agy": {
            "default": "gemini-3.8-flash-medium", "escalated": "gemini-3.1-pro-high",
            "allowed": {
                "gemini-3.8-flash-high", "gemini-3.8-flash-medium",
                "gemini-3.8-flash-low", "gemini-3.7-flash-high",
                "gemini-3.7-flash-medium", "gemini-3.7-flash-low",
                "gemini-3.1-pro-high", "gemini-3.1-pro-low",
            },
        },
    }
    _SOURCES = {"default", "escalated", "cli", "team_yaml", "hydra"}
    _SOURCES_REQUIRING_REASON = {"cli", "team_yaml", "hydra"}

    def call_mcp(self, server, tool, args, squad_id=None):
        if tool == "record_verdict":
            self.calls.append((server, tool, dict(args), squad_id))
            producer = args.get("judge_producer")
            model_id = args.get("judge_model_id")
            policy = self._POLICY.get(producer)
            if policy:
                if model_id not in policy["allowed"]:
                    return {"status": "failed", "error": (
                        "judge_producer=" + str(producer) +
                        " must record judge_model_id in {" +
                        ", ".join(sorted(policy["allowed"])) +
                        "} (JUDGE_MODEL_POLICY allow-list); got " + repr(model_id))}
                source = args.get("judge_model_source") or "default"
                if source not in self._SOURCES:
                    return {"status": "failed", "error": (
                        "judge_model_source must be one of {" +
                        ", ".join(sorted(self._SOURCES)) + "}; got " + repr(source))}
                reason = str(args.get("judge_override_reason") or "").strip()
                if source in self._SOURCES_REQUIRING_REASON:
                    if len(reason) < 8:
                        return {"status": "failed", "error": (
                            "judge_model_source=" + repr(source) +
                            " is an operator override channel and requires "
                            "judge_override_reason of at least 8 non-whitespace "
                            "chars explaining why the vendor pin was not used")}
                else:
                    expected = policy["escalated"] if source == "escalated" else policy["default"]
                    if model_id != expected:
                        return {"status": "failed", "error": (
                            "judge_model_source=" + repr(source) +
                            " for judge_producer=" + str(producer) +
                            " pins judge_model_id=" + repr(expected) +
                            ", but " + repr(model_id) + " was recorded. "
                            "Pass judge_model_source in {cli, team_yaml, hydra} with a "
                            "judge_override_reason to record a deliberate override.")}
            self.verdicts.append(dict(args))
            return {"status": "done", "result": {"verdict_id": "v-1"}}
        return super().call_mcp(server, tool, args, squad_id)


def test_escalated_model_forwards_source_escalated_and_completes(tmp_path):
    """codex's escalated pin (gpt-5.6-sol) must be recorded with
    judge_model_source="escalated" and no reason, and the stage must pass --
    NOT be rejected because it is not the default pin."""
    disp = _FakeDispatcherEnforcingProvenance(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-sol", "cost_usd": 0.05})

    assert res["status"] == "complete"
    assert res["final_status"] == "complete"
    assert len(disp.verdicts) == 1
    v = disp.verdicts[0]
    assert v["judge_model_source"] == "escalated"
    assert "judge_override_reason" not in v


def test_hydra_override_source_for_allowed_non_pinned_model(tmp_path):
    """A pp-allowed model that is NEITHER the default nor escalated pin
    (agy's gemini-3.7-flash-high) must be recorded via the "hydra" override
    channel with a real (>=8 char) reason, and the stage must pass."""
    disp = _FakeDispatcherEnforcingProvenance(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "agy",
                "judge_model_id": "gemini-3.7-flash-high", "cost_usd": 0.05})

    assert res["status"] == "complete"
    v = disp.verdicts[0]
    assert v["judge_model_source"] == "hydra"
    assert len(v["judge_override_reason"].strip()) >= 8
    assert "gemini-3.7-flash-high" in v["judge_override_reason"]


def test_default_model_forwards_source_default(tmp_path):
    """The vendor's default pin must be recorded with judge_model_source=
    "default" and no override reason."""
    disp = _FakeDispatcherEnforcingProvenance(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-terra", "cost_usd": 0.05})

    assert res["status"] == "complete"
    v = disp.verdicts[0]
    assert v["judge_model_source"] == "default"
    assert "judge_override_reason" not in v


def test_provenance_rejection_is_host_correctable_not_revise(tmp_path, monkeypatch):
    """Simulated pp provenance rejection (Hydra#72's actual live shape): with
    provenance forwarding unavailable (as it was pre-fix), record_verdict
    rejects a legitimate escalated-model verdict with its judge_model_source/
    judge_override_reason error. That must stay `await_judge` under the SAME
    call_key and return a retryable error -- NEVER get downgraded to a
    revise/surfaced verdict (the exact Hydra#72 defect)."""
    disp = _FakeDispatcherEnforcingProvenance(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    with monkeypatch.context() as m:
        # Simulate the pre-fix state: no provenance derived/forwarded at all.
        m.setattr(host_bridge, "_judge_verdict_provenance", lambda *a, **k: {})

        res = host_bridge.submit_host_result(
            disp, cursor_file=cfile, call_key=judge_key,
            result={"outcome": "pass", "critique_md": "looks good",
                    "judge_producer": "codex",
                    "judge_model_id": "gpt-5.6-sol",  # escalated, non-default
                    "cost_usd": 0.05})

        assert res["ok"] is False
        assert res["retryable"] is True
        assert "judge_model_source" in res["error"]
        assert "judge_override_reason" in res["error"]
        assert res["status"] == "awaiting_host"
        assert res["state"] == "await_judge"
        assert res["host_action"]["call_key"] == judge_key
        assert disp.count("finalize_stage") == 0
        assert disp.count("finalize_run") == 0
        assert len(disp.verdicts) == 0
        assert host_bridge.load_cursor(cfile)["state"] == "await_judge"

    # Resubmitting the SAME call_key with real derivation restored completes
    # the stage -- nothing about the cursor was corrupted by the rejection.
    res2 = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-sol", "cost_usd": 0.05})
    assert res2["status"] == "complete"
    assert res2["final_status"] == "complete"
    assert disp.verdicts[0]["judge_model_source"] == "escalated"
    # Judge cost accrued exactly once across both submits (double-count guard).
    assert res2["cost_usd"] == pytest.approx(0.15)


def test_supplied_valid_provenance_is_forwarded_verbatim(tmp_path):
    """A judge result that self-reports a valid judge_model_source/
    judge_override_reason for an allowed non-pinned model must be forwarded
    as-is, not overwritten by the synthesized reason."""
    disp = _FakeDispatcherEnforcingProvenance(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    own_reason = "operator explicitly requested gpt-5.6-luna for this stage"
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-luna",
                "judge_model_source": "hydra",
                "judge_override_reason": own_reason,
                "cost_usd": 0.05})

    assert res["status"] == "complete"
    v = disp.verdicts[0]
    assert v["judge_model_source"] == "hydra"
    assert v["judge_override_reason"] == own_reason


def test_invalid_supplied_provenance_falls_back_to_derivation(tmp_path):
    """A judge result claiming judge_model_source="hydra" with a reason too
    short to satisfy pp's >=8-char requirement must NOT be forwarded blindly
    -- the host must fall back to deriving provenance from judge_model_id
    itself (here, the default pin -> "default", no reason)."""
    disp = _FakeDispatcherEnforcingProvenance(required_cross_vendor=True)
    cfile, judge_res = _drive_to_judge(disp, tmp_path)
    judge_key = judge_res["host_action"]["call_key"]

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=judge_key,
        result={"outcome": "pass", "critique_md": "looks good",
                "judge_producer": "codex",
                "judge_model_id": "gpt-5.6-terra",  # the default pin
                "judge_model_source": "hydra",
                "judge_override_reason": "short",   # < 8 chars
                "cost_usd": 0.05})

    assert res["status"] == "complete"
    v = disp.verdicts[0]
    assert v["judge_model_source"] == "default"
    assert "judge_override_reason" not in v


def test_is_judge_provenance_error_matches_both_substrings():
    """Unit-level check on the broadened predicate: it must match pp's real
    provenance rejection text (both `judge_model_source` and
    `judge_override_reason` present) and must NOT match an unrelated
    validation error that happens to mention only one of the two terms."""
    real_pp_message = (
        'judge_model_source="default" for judge_producer=agy pins '
        'judge_model_id="gemini-3.8-flash-medium", but "gemini-3.1-pro-high" '
        'was recorded. Pass judge_model_source in {cli, team_yaml, hydra} '
        'with a judge_override_reason to record a deliberate override.'
    )
    assert host_bridge._is_judge_provenance_error(RuntimeError(real_pp_message)) is True
    assert host_bridge._is_judge_provenance_error(
        RuntimeError("judge_model_source must be one of {default, escalated, "
                     "cli, team_yaml, hydra}; got \"bogus\"")) is False
    assert host_bridge._is_judge_provenance_error(
        RuntimeError("some unrelated validation error")) is False
    assert host_bridge._is_judge_provenance_error(None) is False

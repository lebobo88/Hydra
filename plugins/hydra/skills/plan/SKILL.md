---
name: plan
description: "The planning squad's own runbook: Pyrrha (plan-author) drafts a PLAN, and the engine's ingest PLAN branch and node_plan_judge write and judge it before any squad is dispatched. Read this before touching squads/planning/ or the engine's planning task."
---

# Plan

## What this is, and what gates it

This skill documents the `planning` squad pack's contract. The engine wiring
is now in place: `node_planner` seeds a planning task, the plan barrier holds
every other task until the plan resolves, and `node_plan_judge` /
`node_plan_gate` carry it from drafted through judged to approved.

**This is the engine's default path now: `HYDRA_PLAN_PHASE` ships ON.** Every
workflow whose triaged `plan_rigor` is not `trivial` seeds a planning task and
authors a plan through this squad's contract unless the operator explicitly
disables it with `HYDRA_PLAN_PHASE=0` (the one documented kill switch — unset,
empty, or any other value all mean on). With the flag disabled nothing seeds a
planning task and no plan is authored — the engine behaves exactly as it did
before this feature; that legacy path still exists for environments that
cannot yet support an attended planning cursor (see "hostless production
paths" in `ARCHITECTURE.md` §2a). `--no-checkpoint` and `hydra replay` pass
`force_trivial_plan_rigor=True` at `build_supervisor(...)` instead of
disabling the flag wholesale. `hydra run --live` does not: a detached,
non-trivial run with no approved plan parks on a `plan_required` HITL
(Hydra#102). The flag gates *writers* of `plan_status`,
never readers; that asymmetry is deliberate and is what stops turning the flag
off mid-flight from releasing a barrier over unplanned work. See the
`_PLAN_BARRIER_STATES` comment in `hydra_core/state.py`.

Unchanged, and the reason this skill exists: do not treat any of this as
license to hand-author a plan artifact inline — from this skill, from
`/hydra:run`, or from anywhere else. The whole point of a dedicated
single-writer rule is that nothing else writes the plan file. A plan
reaches disk through the engine's ingest PLAN branch and `write_repo_artifact`,
or it does not exist.

## Why `claude-native`

`squads/planning/squad.yaml` declares `entrypoint: claude-native`, the ONLY
entrypoint `node_dispatch` (`hydra_core/squad_node.py`) defers
UNCONDITIONALLY to the attended host cursor. `agent-impersonation` and
`claude-skill` packs are deferred to the host only when live dispatch is
true; under a test harness or a null dispatcher they fall through to the
legacy in-graph path, where a supervisor LLM turn would have to improvise the
squad's output — i.e. fabricate a plan. For an artifact that frames every
downstream task and HITL gate, a fabricated one is the worst available
failure. `claude-native` cannot take that path: with no attended host it
returns `status="deferred_to_host"` honestly instead.

## The author and the engine

1. **Pyrrha (`plan-author`, gatekeeper)** — decomposes the routed goal into a
   draft PLAN: steps, each with an owner (squad) and a success statement
   phrased as a test. Refuses to decompose a goal whose success cannot be
   stated as a test. Read-only on code; it returns the PLAN in
   `emitted_envelopes` and writes nothing.
2. **The engine's ingest PLAN branch** — validates the envelope and renders
   it through `hydra_core.artifact_store.write_repo_artifact` against the
   TARGET repo, not Hydra's own tree. It is the only writer of the plan file.
3. **`node_plan_judge`** — judges the written plan (owners, checkable
   acceptance, sufficient dependencies) and parks at `plan_gate`. Revisions
   come from this judge or from the operator's `--modify-plan`.

plan-author does not bless its own work: the engine judges the plan it
drafts, and the operator approves or rejects it.

### `expects_no_changes` (verification-only steps)

`PlanStep.expects_no_changes` (default `false`) tells the engine that a step's
expected diff is empty. The plan author MUST set it to `true` on any
verification-only step (an audit, a check, or a test run that changes no
files). The flag is carried through `DevTask` and `TaskState` onto the attended
cursor, and it changes only how an empty stage is finalized. A stage that
passes smoke and the judge finalizes one of three ways:

- `no_changes_expected` — flagged and the worktree is clean: the stage
  finalizes `complete` with no merge, the dependent steps unblock, and the
  worktree and branch are removed. Ignored byproducts (`.harness/`, `*.log`,
  caches) do not count as changes.
- `unexpected_changes` — flagged but the worktree has real changes: the stage
  surfaces unmerged, and nothing lands in the repo.
- `empty_diff` — not flagged and the worktree is clean: the stage surfaces,
  as it always has.

A completed expected-empty stage records `cursor['teardown']`
(`worktree_removed`, `branch_deleted`, `error`). If cleanup is only partial,
the stage stays `complete` and the engine emits `attended.teardown_incomplete`.

## The two landmines this pack must never trip

- **`hitl_required`** on any gate in `squads/planning/squad.yaml` must stay
  `false`, and every agent's `hitl_trigger` must stay `false`.
  `_task_is_high_risk` (`hydra_core/supervisor.py`) checks
  `any(g.hitl_required for g in pack.gates)` across the **full task set**,
  not just selected squads — one `true` here would silently convert every
  planned Hydra workflow to `requires_human_approval=True,
  reason="high_risk"`. See
  `tests/test_planning_squad_containment.py::test_no_planning_gate_declares_hitl_required`.
- **`priority`**: whenever P5 wires a task seeded to this squad, that task
  must be `P2`, never `P0`/`P1` — either priority alone trips
  `_task_is_high_risk` regardless of the pack's gates.

## Containment (why `planning` cannot be routed to today)

`hydra_core/router.py` denies the slug in both the deterministic
keyword/industry pass and the LLM-fallback pass (`RESERVED_META_SQUADS`).
`hydra_core/supervisor.py` denies it at both `--squad`/goal-text
force-selection sites. `node_synthesis` filters a `planning`-origin envelope
out of the squad-voice grouping (the plan is the frame of a decision record,
not one of its voices), covering both emission points: an in-graph dispatch
envelope and `_materialize_attended_results`'s own DECISION_RECORD. See
`tests/test_planning_squad_containment.py` for the discriminating evidence
per guard.

## Reference

- `squads/planning/squad.yaml`, `squads/planning/heads.yaml`
- `plugins/hydra/agents/plan-author.md`
  (generated from `covenant/plan-author.cov` by `npm run build` in `covenant/`, which
  copies the emitted file into `agents/`; edit the `.cov` source, not this file, and see
  `docs/covenant-pilot.md`)
- `hydra_core/native_packs.py` (`NATIVE_PACKS["planning"]`)
- `hydra_core/plan_artifact.py`, `hydra_core/artifact_store.py` (P2 — the
  writer the engine's ingest PLAN branch calls)

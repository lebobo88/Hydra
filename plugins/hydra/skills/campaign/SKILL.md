---
description: "Multi-squad campaign template: routes executive + creative + engineering in one workflow with explicit dependency wiring. With the plan phase on, a campaign's dependency chain becomes a judged PLAN with real depends_on rather than prose."
argument-hint: "<campaign goal> [--launch-date YYYY-MM-DD] [--budget <usd>] [--repos id,id,...]"
model: opus
disable-model-invocation: false
---

# /hydra:campaign

A higher-level alias for `/hydra:run` that pre-wires the canonical three-squad pattern:

```
executive (strategy + pricing + comms approval)
  ├──► creative (press kit + in-app + social + video)
  └──► engineering (pricing page + telemetry + flag rollout)
            │
            ▼
   synthesizer (one DECISION_RECORD + go-live runbook)
```

Use this when a campaign explicitly needs creative AND engineering AND executive coordination. For single-squad work, prefer `/hydra:run`.

**With the plan phase on, a campaign is exactly the shape that benefits most.**
A campaign is multi-squad by definition, so triage rates it `major`: the plan is
authored, cross-vendor judged, and gated. Its pre-wired executive → creative →
engineering chain stops being prose in this template and becomes `depends_on`
on real `TaskState`s, enforced by the engine — a dependent task is not
selectable until its upstream reaches `attended_done_task_ids`, and a chain
that can never complete surfaces as `blocked_on_failed_dependency` instead of
silently reporting `ready_to_finalize` with half the campaign undone. Note the
campaign's pre-seeded tasks are held behind the plan barrier like any others
until the plan is approved.

**Engineering in a campaign routes through the deterministic engine, never raw `Agent({subagent_type: "hydra:engineer"})` fan-out and never your own Write.** Hybrid model (see `/hydra:run` § Hybrid execution model): you run the claude-skill legs in-host (executive framing, garland creative, rlm-gaming game design) and capture their emitted envelopes; the **engineering leg is dispatched deterministically in Python** — an interactive engineering leg is driven by the attended cursor, or by `hydra.workflow.submit_envelopes` for engineering envelopes a host-run skill emitted. Each engineering subsystem then runs a full pp-harness stage cycle (`start_stage → archive_artifact → record_attempt → record_verdict → finalize_stage → finalize_run`) with cross-vendor judges, and best-of-N when the squad's `invoke.mode` is `pp_best_of`. See Hard Rule 9 in `AGENTS.md`.

## Cross-repo fleet

Use `--repos <id,id,...>` (or the synonym `--fleet`) to launch a **parallel engineering fleet** across multiple allow-listed sibling repos. Each named repo receives its own pair-programmer run dispatched concurrently; all results are aggregated into one `DECISION_RECORD`.

Rules:
- `--repos` requires >=2 distinct allow-listed ids for fleet mode. Exactly 1 id through `hydra.workflow.launch`: without `HYDRA_ALLOW_DETACHED=1` it is refused before intake with `detached_disabled` (reason `no_authorization`); with `HYDRA_ALLOW_DETACHED=1` it behaves like `--repo`.
- `--repos` and `--repo` are mutually exclusive; using both surfaces an HITL.
- Ids are comma-separated; duplicates are silently deduplicated (first-occurrence order).
- Allow-listed ids (`hydra_core/repo_registry.py`): `hydra`, `pair-programmer`, `agentsmith`, `theeights`, `xenia`, `executivesuite`, `senate`, `marketbliss`, `rlm-creative`. Raw paths are rejected — the allow-list is the injection guard. Each id is resolved by a real `git rev-parse` check before dispatch.
- Unknown ids through `hydra.workflow.launch`: without `HYDRA_ALLOW_DETACHED=1` the launch is refused before intake with `detached_disabled` (reason `invalid_repos`) and never reaches the intake HITL; with `HYDRA_ALLOW_DETACHED=1` they surface an immediate HITL (`reason=high_risk`, `gate_node=intake`, options=["abort"]).
- Fleet is engineering-only; `selected_squads` is locked to `["engineering"]` for fleet runs (only `entrypoint="mcp"` packs are fleet-eligible).
- **Fleet is always detached.** The attended (host-bridged) cursor is single-stream by design — one persisted cursor, one visible engineer at a time — so multi-repo parallelism runs headless via `_drive_pp_stage_loop` in background workers. Do not try to drive a fleet through `plan/step/submit_host_result`. Launch it with `hydra.workflow.launch`, passing the ids in the structured `repos` param (for example `{"goal": "Fix the fail-open bug", "repos": "agentsmith,theeights,xenia"}`). That param, with >=2 distinct allow-listed ids, is what passes the detached gate without `HYDRA_ALLOW_DETACHED=1`. A `--repos` token inside the goal text does not open the gate, and nothing sets the env var for you.
- Cancellation propagates: if any repo's run surfaces, in-flight runs for other repos are cancelled (not-yet-started runs return `cancelled`; runs already past their entry-check finish naturally — threads are not force-killed).

### Per-repo budget scoping

The workflow's global `--budget` is **equal-split across the fleet repos**
by `HydraState.allocate_repos` (exact to the micro-dollar, 1e-6 USD). Each
repo charges against its own `repo_budgets[id]` / `repo_spend[id]` ledger via
`charge_and_gate_repo`, so one repo overrunning its slice does not consume
another repo's allocation — budgets are isolated, not shared.

### Deterministic result merge

`dispatch_fleet` collects worker results via `as_completed` (so cancellation
fires on the first surfaced result) but stores each result by its **input
index**, so the merged result list is always in submission order regardless of
which repo finishes first. The synthesizer then merges the per-repo
`SquadResult`s into a single `DECISION_RECORD` deterministically.

Example:
```
/hydra:campaign "Fix the fail-open bug --repos agentsmith,theeights,xenia"
```

## Examples

```
/hydra:campaign Launch our new tier-3 plan on June 1 --budget 8000
```

This emits:
- `CREATIVE_BRIEF` → `creative` squad (RLM `/rlm-exec-creative-brief`)
- `PRD` → `engineering` squad (PP `/pp:team feature-team`)
- `CSuiteDecisionPacket` → `executive` squad (ES `/board-meeting --format brief`)

Synthesizer merges into a single launch runbook artifact.

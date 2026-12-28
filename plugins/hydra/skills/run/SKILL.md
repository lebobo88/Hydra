---
description: "Run a goal through Hydra's full supervisor lifecycle. Routes to 1+ squads, executes, synthesizes, postchecks."
argument-hint: "<goal text> [--squad slug,slug] [--budget 50] [--risk low|medium|high] [--repo repo_id] [--repos id,id,...]"
model: opus
disable-model-invocation: false
---

# /hydra:run

Drive the user goal through Hydra's supervisor lifecycle:

`intake → planning → approval(?) → dispatch → executing → synthesis → postcheck`

## Hybrid execution model (READ FIRST)

Hydra runs **hybrid**: the deterministic Python engine drives engineering
dispatch + execution; you (the LLM) are the conversational front and the **only**
executor of claude-skill squads (rlm-gaming, garland) — because skills cannot run
headlessly. **You never hand-write engine source.** Engineering code is produced
by the pair-programmer harness, in Python, through the pp stage loop. The
`hydra-block-direct-write` hook enforces this (blocks your direct Write/Edit to
engine source when `HYDRA_ENFORCE_ROUTING=1`).

### Execution: interactive `/hydra:run` is ALWAYS attended

Every interactive `/hydra:run` drives the lifecycle IN-CONTEXT so the operator
follows along: `hydra.workflow.plan` → loop `hydra.workflow.step` (spawn the
visible `hydra:engineer`/judge `Agent`) → `hydra.workflow.submit_host_result`. The
engine stays authoritative (ledger, budget, judge routing, finalize gates); the
engineer writes into an isolated worktree outside the target repo (under
`resolve_worktree_root()`, default `<AIAPP_BASE>/.hydra-worktrees/<repo_id>/`)
merged back on pass. **This is exactly `/hydra:drive`** — see that command for the full
runbook. Do NOT call `hydra.workflow.launch` from an interactive session.

Detached execution (`hydra.workflow.launch`, headless background stage loop)
is **automation-only** — cron, external machine callers, and the cross-repo
fleet. It is gated by `HYDRA_ALLOW_DETACHED=1`; the one exception is a launch
whose structured `repos` param names >=2 distinct allow-listed ids (see
Cross-repo fleet below). Goal text never opens the gate.

The deterministic engine is reachable via the `hydra_control` MCP tools (or the
CLI they wrap):

- `hydra.workflow.plan` / `hydra.workflow.step` /
  `hydra.workflow.submit_host_result` — the attended cursor loop. Engineering
  dispatches through the full pp stage cycle (`start_stage → generate →
  archive_artifact → record_attempt → record_verdict → finalize_stage →
  finalize_run`) with cross-vendor judges, exactly-once on a persisted cursor.
  **This is how interactive engineering executes.**
- `hydra.workflow.submit_envelopes` — inject host-completed skill envelopes
  (DEV_TASK/PRD/ARCH_RFC) back into a running workflow so the engine forwards
  them to engineering. **This is the rlm-gaming → engineering seam** (see
  Skill-squad path below).
- `hydra.workflow.resume` — resolve a pending HITL gate.
- `hydra.workflow.launch` — detached start for automation (gated by
  `HYDRA_ALLOW_DETACHED=1`) and for the cross-repo fleet (structured `repos`
  param); never the interactive single-repo path.

## Steps

1. Parse `$ARGUMENTS` into `{goal, squad?, budget?, risk?, repo?, repos?}`. `--repo <id>` / `--repos <id,id>` resolve through the allow-list in `hydra_core.repo_registry` (raw paths rejected); `--budget <usd>` caps spend.
2. **Engineering / mcp-squad work** (or "uncertain — let the router decide"): follow the `/hydra:drive` runbook — `hydra.workflow.plan` with `{goal, squad?, budget?, repo?}`, present the plan (pause on HITL), then loop `hydra.workflow.step` → spawn the visible `Agent` the returned `host_action` names (engineer, then judge) → `hydra.workflow.submit_host_result`. The Python engine routes, records, judges, and finalizes — you spawn only the subagents the cursor asks for; **do not** invoke `Agent({subagent_type:"hydra:engineer"})` outside a `host_action`, write code yourself, or call `hydra.workflow.launch`. A passing judge verdict returns `state:"await_smoke"` (Hydra#70: the smoke runs as a detached background job, never blocking inside the submit call) — there is no agent to spawn for it; re-call `hydra.workflow.step` (it polls the in-flight job for the current task instead of opening a new stage) until the response goes terminal.
   - **Parallel head legs (W2.4):** a squad step response carries `host_actions` only when two or more head legs are served; spawn one visible `Agent` per entry and submit each with its own `run_id` and `host_action.call_key` (the top-level `host_action` is the first entry). A step opens every unrecorded head that is not yet open unless the budget gate blocks it; it opens nothing new when every unrecorded head is already open or budget-blocked. Heads it could not open for budget are named in `budget_blocked_heads`. A submit that returns `resume_in_progress` is retried unchanged. Engineering stays single-stream: an engineering step never returns `host_actions`. Full detail is in the `/hydra:drive` runbook.
   <!-- test_three_heads_one_step_returns_three_actions_in_declared_order -->
   <!-- test_restep_with_all_legs_open_is_idempotent -->
   <!-- test_budget_block_mixed_order_reserves_open_head -->
   <!-- test_submit_refused_while_resume_lock_held -->
   <!-- test_baseline_responses_match_capture -->
   - **Wrong branch or base (Hydra#230):** when a task pins `target_branch` / `base_sha`, a step can refuse with a `wrong_base` result whose `reason` is one of: `wrong_branch` — check out the named branch in the repo and re-step; `detached_head` — the repo is on a detached commit, so check out the named branch (not a commit) and re-step; `base_not_ancestor` or `base_sha_unknown` — fetch the right commit, or correct the plan's `base_sha`, then re-step; `worktree_unavailable` — the repo must be a git repo with worktree support. A `wrong_base` refusal happens before any stage cursor is written and the task is not marked done, so the next `hydra.workflow.step` re-attempts the same task (it opens a fresh pp run). Separately, when a stage ends the engine can report `landing_branch_changed`, meaning the landing branch moved while the stage ran. That stage is already closed as `surfaced` and the merge is not retried; `hydra.workflow.finalize` only synthesizes. The worktree and the attended branch are preserved (`preserved_worktree` / `preserved_branch` in the result), so land the work by merging the preserved branch into the landing branch through a new workflow, for example one whose step cherry-picks or merges it.
3. **Skill-squad work** (rlm-gaming game design, garland creative): run the squad's **Skill in-host** (only you can). Capture its `DECISION_RECORD` + `emitted_envelopes`. For each emitted engineering envelope (DEV_TASK/PRD), call `hydra.workflow.submit_envelopes({workflow_id, envelopes})` so the engine dispatches engineering deterministically. Garland-bound envelopes (CREATIVE_BRIEF/SHOT_LIST/ASSET_JOB) are returned as `deferred_to_host` — run the garland Skill in-host for those.
4. **HITL**: when a launch/ingest surfaces a pending gate, STOP and render it — operator resumes with `/hydra:approve` or `/hydra:resume` (which call `hydra.workflow.resume`).
   - **The plan leg** (the default now — `HYDRA_PLAN_PHASE` ships on; skipped only when the operator set `HYDRA_PLAN_PHASE=0` or triage called the work `trivial`): the first thing the cursor hands back is a `planning` task, and every other task is held behind the plan barrier until it resolves. Drive it exactly like any other attended task — spawn the `host_action`'s named agent, then `hydra.workflow.submit_host_result` — and submit the authored `PLAN` in that result's `emitted_envelopes`. The engine validates it, writes `docs/plans/plan-<slug>.html`, judges it, and parks at `plan_gate`. **Stop there and render the plan**: its repo-relative path, the step table with dependencies, the judge verdict and vendor, the budget estimate, and the open-question count. The operator approves, rejects, or requests a revision with `--modify-plan`. Only on approval do the plan's steps become dispatchable tasks. Never author the plan yourself and never write the artifact by hand — the engine's ingest branch is the only writer.
   - A terminal of `blocked_on_failed_dependency` is **not** `ready_to_finalize`. It means a task's `depends_on` can never be satisfied because an upstream task surfaced or aborted. Render it as the distinct condition it is rather than finalizing over it.
5. **Synthesis**: when the attended loop reports `{status:"ready_to_finalize"}`, call `hydra.workflow.finalize {workflow_id}` — the engine materialises the attended results, runs `judge_per_squad → synthesis → judge_synthesis → postcheck` over them (the bounded `drive_tail` loop) and persists the `DECISION_RECORD` to episodic memory. If it returns `{status:"pending_hitl"}`, a gate is open and nothing was finalized: show `pending_hitl` to the operator, who resolves it with `/hydra:approve` or `/hydra:resume`, then finalize again (until then finalize returns the same gate). `{status:"tail_incomplete"}` means the graph stopped short with no gate: finalize again. Present the returned engine `DECISION_RECORD` (decision, rationale, dissents, `artifact_refs`) plus artifact/commit paths, alongside the workflow `trace.jsonl`. It is idempotent (`already_finalized`) and refuses with `tasks_pending` while any task is still open.

## Cross-repo fleet

Use `--repos <id,id,...>` (or the synonym `--fleet`) to launch a **parallel engineering fleet** across multiple allow-listed sibling repos. Each named repo gets its own pair-programmer run dispatched concurrently; results are aggregated into one `DECISION_RECORD`. Fleet is the one sanctioned **detached** use from a session — the attended cursor is single-stream, so fleets run headless. Take the ids from the `--repos` / `--fleet` argument, remove that token from the goal, and call `hydra.workflow.launch` with the ids in the structured `repos` param. That param is what passes the detached gate without `HYDRA_ALLOW_DETACHED=1`; ids left only in the goal text are refused with `detached_disabled`.

Rules:
- `--repos` requires >=2 distinct allow-listed ids for fleet mode. Exactly 1 id through `hydra.workflow.launch`: without `HYDRA_ALLOW_DETACHED=1` it is refused before intake with `detached_disabled` (reason `no_authorization`); with `HYDRA_ALLOW_DETACHED=1` it behaves like `--repo`.
- `--repos` and `--repo` are mutually exclusive; using both surfaces an HITL with `reason=high_risk`.
- Ids are comma-separated; duplicates are silently deduplicated (first-occurrence order).
- Unknown ids through `hydra.workflow.launch`: without `HYDRA_ALLOW_DETACHED=1` the launch is refused before intake with `detached_disabled` (reason `invalid_repos`) and never reaches the intake HITL; with `HYDRA_ALLOW_DETACHED=1` they surface an immediate HITL (`reason=high_risk`, `gate_node=intake`, options=["abort"]).
- Fleet is engineering-only; `selected_squads` is locked to `["engineering"]`.
- Cancellation propagates: if any repo's run surfaces, the fleet cancels remaining in-flight runs.

Example:
```
/hydra:run "Fix the fail-open bug --repos agentsmith,theeights,xenia"
```

## Examples

```
/hydra:run Audit our customer-data retention policy for GDPR compliance
/hydra:run Launch Q3 campaign for billing-microservice (press kit + pricing-page update)
/hydra:run --squad engineering Add idempotency-key support to the payments API
/hydra:run --budget 200 --risk low Evaluate acquiring CompetitorX for $80M
/hydra:run --repo agentsmith --squad engineering Fix AS-GV-2 governance validation bug
/hydra:run "Fix the fail-open bug --repos agentsmith,theeights,xenia"
/hydra:run "Upgrade dependencies --fleet pair-programmer,agentsmith"
```

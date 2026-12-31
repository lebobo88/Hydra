# Hydra Architecture

This document is the engineer-facing companion to `HYDRA.md`. It describes
the runtime layers, the supervisor state machine, the cross-squad message
contract, the memory fabric, the MCP host topology, the governance plane,
how Hydra delegates to its three production squad packs, and the failure
modes a contributor should expect.

## 1. Layered topology

```
+--------------------------------------------------------------+
|  User / Claude Code CLI session                              |
|     - slash commands (/hydra:run, /hydra:approve, ...)       |
|     - SessionStart, UserPromptSubmit, Stop hooks             |
+----------------------------+---------------------------------+
                             |
+----------------------------v---------------------------------+
|  Hydra Claude Code plugin (plugins/hydra/)                   |
|     - main agent: hydra:hydra                                |
|     - engine-spawned agents: engineer, judge-cross-vendor,   |
|       judge-same-vendor, plan-author                         |
|     - skills: run, drive, campaign, plan, hitl-protocol,     |
|       cross-squad-message, budget-control, memory-handles,   |
|       squad-registry-discovery, workflow-recovery            |
+----------------------------+---------------------------------+
                             |  (subprocess + JSON-RPC)
+----------------------------v---------------------------------+
|  hydra_core supervisor (Python, LangGraph)                   |
|     state.py       -> HydraState (typed Pydantic)            |
|     supervisor.py  -> build_supervisor() compiles the graph  |
|     router.py      -> deterministic + LLM-fallback intent    |
|     squad_loader.py-> auto-discovers squads/<slug>/squad.yaml|
|     squad_node.py  -> 6 entrypoint branches                  |
|     governance.py  -> budget, loops, circuit break, redact   |
|     memory.py      -> episodic SQLite + in-memory semantic   |
|     telemetry.py   -> OTEL spans + JSONL trace               |
+----------------------------+---------------------------------+
                             |
        +--------------------+--------------------+
        |                    |                    |
+-------v------+    +--------v-------+   +--------v-------+
| Squad packs  |    | MCP host       |   | Memory fabric  |
| (15 today)   |    | per-squad      |   | episodic       |
|              |    | client session |   |                |
| executive    |    | hydra_memory   |   | ~/.hydra/      |
| engineering  |    | executive_suite|   |   episodic.db  |
| garland      |    | rlm_creative   |   |   checkpoints  |
| legal/Curia  |    | hydra_control  |   |                |
| customer-sup |    | xenia_tickets  |   |                |
| rlm-gaming   |    | rlm_gaming     |   |                |
| 5 marketing  |    | hydra_toolshed |   |                |
| planning     |    | hydra_gateway  |   |                |
| 3 stubs      |    |                |   |                |
+--------------+    +----------------+   +----------------+
```

Squad census: **15 packs, 12 active** (executive, engineering, garland,
legal-compliance/Curia, customer-support/Xenia Hearth, rlm-gaming/Arcade Crown,
the 5 `marketing-*` packs — filesystem symlinks into the MarketBliss
checkout — and the `planning` meta-squad) **and 3 stubs** (healthcare,
sales-gtm, research-ds).

A Claude Code session loads the plugin. `/hydra:run` drives the supervisor
through the `hydra_control` MCP verbs, each of which runs
`python -m hydra_core.cli`. The supervisor compiles a LangGraph state machine
(or a pure-python fallback runner when LangGraph is absent), dispatches each
squad through the entrypoint branch its `squad.yaml` declares
(`squad_node.py`: `mcp`, `subprocess`, `agent-impersonation`, `claude-skill`,
`claude-native`, `stub`), persists state to LangGraph's `SqliteSaver` at
`~/.hydra/checkpoints.db`, and emits OTEL-style spans to a JSONL trace at
`<project>/.hydra/<workflow_id>/trace.jsonl`.

The approved redesign toward one orchestrator and one engine policy is
`docs/plans/hydra-unified-orchestration.html` (epic Hydra#78). It is not yet
implemented; this file describes the code as it is.

## 2. LangGraph state machine

The supervisor graph has twelve nodes. The eight below are the main path; the
plan phase adds `plan_judge` and `plan_gate` (§2a), and `hitl_gate_dispatch` /
`hitl_gate_judge` hold a HITL pause raised during dispatch or by a verdict.
Each node is a Python function in `hydra_core/supervisor.py`; no plugin agent
performs a node's work.

| Phase | Implemented by | Purpose |
|---|---|---|
| `intake` | `node_intake` (`router.classify_intent`) | Classify goal -> 1+ squad slugs (deterministic keywords first, LLM fallback). Establish `Constraints` (budget, deadline, risk_tolerance, industries). |
| `planner` | `node_planner` | Triage plan rigor; seed typed `TaskState` entries (or a planning task), populate `selected_squads`. |
| `approval` | `node_approval` | `interrupt_before` checkpoint. Sets `pending_hitl`; supervisor halts until `/hydra:approve` resumes the thread. |
| `dispatch` | `node_dispatch` | Run each task through its squad's entrypoint branch (mcp / subprocess / agent-impersonation / claude-skill / claude-native / stub), produce a `SquadResult` per squad. `claude-native` tasks are always deferred to the attended host cursor. |
| `judge_per_squad` | cross-vendor judge | Per-squad rubric evaluation via `pp_codex` / `pp_agy`. Reflexion ×1 retry on `revise`. Skips host-pickup envelopes. |
| `synthesis` | `node_synthesis` | Merge all `SquadResult`s into a single `DECISION_RECORD`, post artifacts to episodic memory, append a master-plan patch. |
| `judge_synthesis` | cross-vendor judge | Judge the merged `DecisionRecord` against synthesis-level rubrics. HITL escalation on policy breach. |
| `postcheck` | `node_postcheck` | Re-evaluate budget, loop ceiling, residual risk. May surface back to HITL or to `done`. |

Conditional edges from `postcheck` route to `done`, back to `dispatch`
(if a missed dependency was discovered), or to `surfaced` (a terminal
state meaning "human must intervene").

**Attended finalize and `drive_tail` (Hydra#103).** `cli.drive_tail` is the
one bounded `invoke(None)` loop over a parked graph. It reads the checkpoint
before each invoke and after the last, never writes state, and reports why it
stopped (`pending_hitl`, `end`, `target`, `bound`). Attended finalize,
plan-revision re-entry and the bare-interrupt resume use it. The resume that
has just resolved an explicit gate, and the first-step dispatch pass, stay
single direct invokes.

`hydra.workflow.finalize` (`cli._cmd_finalize`) re-enters the graph at
`judge_per_squad`, so attended results are judged per squad before synthesis.
The engine does not re-dispatch host-produced work: a `revise` on it opens a
`policy_breach` gate, unless the verdict is the engine's own skeleton. That is
recorded by the judge node in `HydraState.skeleton_verdict_ids`; nothing inside
a verdict dict or a critique response can claim it. A judge gate records the
`verdict_ids` it covers, and approving it (`hitl_history`, with no option or
`approve_override`) stops those verdicts from gating again. A gate filed
without `verdict_ids` covers only the one `fail` verdict it named (by rubric),
and only if that verdict existed when the gate was filed. A missing or
unreadable field covers nothing; a `fail` whose rubric is missing, malformed or
unknown to the registry gates. A judge gate that covers no usable verdict offers
only `reject`: the run is rejected and re-run.

The gate wins: while any HITL gate is pending, including one `postcheck`
filed, finalize returns it (`status: "pending_hitl"`), persists no
`attended_finalized_record_id` and clears nothing. Resolve it with
`/hydra:approve` or `/hydra:resume`, then finalize again. A tail that stops
short of END without a gate returns `status: "tail_incomplete"`; finalize can
be re-run.

### 2a. The plan phase (`HYDRA_PLAN_PHASE`, default ON)

Two further nodes, `plan_judge` and `plan_gate`, sit on a loop **through**
dispatch rather than before it. That placement is forced: the attended cursor
machinery a plan must be authored through is reachable only from dispatch, so a
pre-dispatch leg could not author anything without fabricating it.

| Phase | Node | Purpose |
|---|---|---|
| `dispatch` | `plan_judge` | Reached when `plan_status == "drafted"`. Judges the `PLAN` against `plan-decomposition-quality@1`, computes the budget estimate and the revision ceiling, and files the gate pre-interrupt. |
| `dispatch` | `plan_gate` | `interrupt_before` checkpoint, `reason="plan_approval"`. On approval writes `plan_status="approved"` and materialises one `TaskState` per `PlanStep` — here, on approval only. |

The **plan barrier** is what makes this binding. While `plan_status` is one of
`authoring`, `drafted`, `judged` or `rejected`, `node_dispatch` holds every task
whose `owner_squad` is not `planning`, the fleet predicate is suppressed, and
the attended selectors will not pick a non-planning task. This is enforced in
four selectors plus the ingest path, because a barrier enforced in three of five
places is not a barrier.

**Default and kill switch.** The plan phase ships ON: `HYDRA_PLAN_PHASE` is
read as on unless it is set to the literal string `"0"` — unset, empty, or any
other value all mean on. This is deliberately fail-*safe* in the opposite
direction of a typical feature flag: an operator (or a stale CI job) that
forgets to export anything gets the plan phase, not the legacy sight-unseen
approval path, because forgetting to set a flag should never silently regress
safety-relevant precedence. `"0"` is the one documented disable spelling — the
kill switch for an environment that cannot yet support it (see "hostless
production paths" below).

**§6 stand-down.** When the plan gate is active (flag on, non-trivial
`plan_rigor`) `node_planner`'s `requires_human_approval` no longer folds in
`high_risk`/`needs_ac_hitl` directly — those sight-unseen reasons stand down
in favour of the plan gate itself (`reason="plan_approval"`,
`gate_node="plan_gate"`) as the one informed approval. This is a declared
behaviour change, not an oversight: a high-risk workflow now reaches
`plan_gate`, never `approval`, once it has a plan rigor above trivial. See
`tests/test_ws9_tier_acceptance.py::TestSection6PlanGateStandDownPositive` for
the positive proof and `CHANGELOG.md` for the operator-facing note.
`budget_exhausted` is deliberately excluded from the stand-down: a funded,
over-budget workflow still gates at `approval` (`reason="over_budget"`)
regardless of the plan phase.

**Hostless production paths.** Any caller that drives a *fresh* `workflow_id`
through `node_intake` → `node_planner` with no attended host on the other end
to resolve a deferred `owner_squad="planning"` task must pass
`force_trivial_plan_rigor=True` to `build_supervisor(...)` — this forces
`plan_rigor="trivial"` regardless of triage, so no planning task is ever
seeded and the legacy in-graph behaviour is preserved. `cli.py`'s `_cmd_run`
sets it only for `--no-checkpoint`; `_cmd_replay`
sets it unconditionally (it is *always* a detached-subprocess replay per its
own docstring, live or not — see the fix and its mutation proof in
`tests/test_replay_hostless_plan_phase.py`). This is an explicit **opt-in**,
not an opt-out: a new hostless entry point that forgets to set it deadlocks
silently at `phase="planning"` rather than failing loudly. That is a known
sharp edge in the current shape of the guard — the safer design would have
callers declare that they *have* a host (opt-in to the dangerous case)
instead of declaring that they don't, but restructuring that is out of scope
for this flip; treat every new caller of `build_supervisor` that drives a
fresh thread id as a checklist item against this section.

**Detached runs park on `plan_required` (Hydra#102).** `hydra run --live`
(`hydra.workflow.launch`) no longer forces trivial rigor. When the run is
detached, the plan phase is on, `plan_rigor` is not `trivial` and `plan_status`
is neither `approved` nor `bypassed`, `node_planner` surfaces a `plan_required`
HITL (`gate_node="planner"`, `options=["abort"]`, `phase="surfaced"`) before
seeding anything. The `after_planner` edge then routes `halt` → `postcheck`,
past `dispatch`, so pre-seeded fleet or campaign tasks do not run either.

To unpark (the same sequence as the gate's `next_action`):

1. Abort the parked run: `/hydra:resume <wf> --reject`.
2. Plan the goal attended (`/hydra:run`) up to `plan_gate`, and do not approve
   it there.
3. Approve and execute it detached:
   `hydra resume <planned_wf> --action approve --live` with
   `HYDRA_ALLOW_DETACHED=1`.

An attended (`--gate-only`) approval at `plan_gate` leaves the checkpoint with
no next node, so a later `--live` resume reports `no_pending_gate` and runs
nothing. `tests/test_hydra102_detached_plan_rigor.py` pins both orders.

A `trivial` rigor override (`plan_rigor_override="trivial"`, the `--rigor
trivial` flag) bypasses this gate, and a downgrade from the triaged value is
recorded in `hitl_history` as `plan_rigor_override_downgrade`. The CLI flag
exists on `hydra plan` only, not on `hydra run`.

`hydra run`'s default path (no `--live`, no `--no-checkpoint`) is deliberately
**not** on this checklist and does **not** set `force_trivial_plan_rigor` — it
is the attended entry point this repo mandates (`run` → `step` →
`submit-host-result`), not a hostless one. It uses the compiled LangGraph
graph with `thread_id=str(workflow_id)`, so a checkpoint always exists; a
non-terminal `phase` in its printed result is resumable, not abandoned, via
`hydra step <workflow_id>`. This is nonetheless a real, previously-
undocumented behaviour change: before the plan phase shipped on, most goals
reached a terminal phase inside this one call; now a non-trivial goal commonly
parks at `phase="planning"`. `_cmd_run`'s JSON output makes this explicit —
`"parked": true` and a `"next_action"` field naming the exact `hydra step
<workflow_id>` (or `hydra resume <workflow_id> --action ...` when a real
`pending_hitl` gate is pending instead) — rather than leaving the caller to
infer it from `phase` alone. See
`tests/test_run_park_resumability.py::test_default_run_parks_resumably_and_step_picks_it_up`
for the end-to-end proof that `hydra step` genuinely resumes the parked
workflow, not merely that the JSON claims it will.

**Replay cannot reproduce a plan.** `hydra replay` reconstructs a source
workflow's `root_goal`, `selected_squads`, repo-targeting, and budget only —
never the approved `PLAN` envelope or its materialised `PlanStep` tasks.
Replaying a source workflow that raised a plan (its `plan_status` advanced
past `"none"`, at any lifecycle stage) would otherwise silently regenerate a
different, legacy generic task set and skip the planning leg entirely —
turning replay's deterministic-reproduction contract silently divergent.
`_cmd_replay` refuses loudly instead (`status="replay_refused_planned_workflow"`)
whenever the source checkpoint's `plan_status` is anything other than
`"none"`/absent; a trivial-rigor source workflow (`plan_status` stayed
`"none"`) replays exactly as before. Carrying the plan itself through replay
is future work, not attempted here — see
`tests/test_replay_hostless_plan_phase.py::test_replay_of_planned_workflow_is_refused`
for the proof (parametrised over every `plan_status` lifecycle value) and its
paired mutation test.

Two further properties are worth stating because both are load-bearing and
neither is obvious:

- **The flag gates writers, not readers.** Every reader of `plan_status` is
  unconditional; only the writers check `HYDRA_PLAN_PHASE`. With the flag off
  nothing can move the status off `"none"`, so the barrier can never rise — and
  turning the flag off mid-flight therefore cannot release a barrier over work
  that was never planned. Reading it the other way round gets the safety
  direction backwards.
- **Steps are materialised on approval, never at draft.** `HydraState.tasks`
  carries an append reducer, so nothing can remove a task once appended.
  Materialising at draft time would leave a rejected or superseded revision's
  steps selectable permanently. Materialisation is additionally idempotent per
  step at the current `plan_revision`, because `plan_gate` can execute more than
  once — `hydra replay` re-invokes the graph against a snapshot that already
  holds the first materialisation.

The plan itself is a `PLAN` envelope, validated at construction (duplicate,
self-referential, dangling and cyclic step dependencies are all refused), and
rendered to `docs/plans/plan-<slug>.html` through `write_repo_artifact` — the
only repo-bound writer, fenced to an allow-listed subtree. It is tracked, so
`git diff` is the review surface. No graph node ever runs `git commit`.

Checkpointing uses `SqliteSaver(thread_id=workflow_id)` so long-running
campaigns survive a restart. `/hydra:resume` re-enters at the last
persisted node; `/hydra:replay` reconstructs deterministically from the
JSONL trace.

## 3. Typed state object

The state lives in `hydra_core/state.py`. Two reducers matter for
LangGraph merging: `_append` for list fields and `_merge_dict` for the
error-counter map. Everything else is replace-by-default.

```python
class HydraState(BaseModel):
    workflow_id: UUID
    tenant_id: str = "default"
    root_goal: str = ""
    phase: Literal["intake", "planning", "approval", "dispatch",
                   "executing", "judge_per_squad", "synthesis",
                   "judge_synthesis", "postcheck",
                   "done", "surfaced"] = "intake"

    selected_squads: list[str]
    current_node: Optional[str]

    tasks: list[TaskState]                 # append-reduced
    envelopes: list[dict[str, Any]]        # append-reduced
    artifacts: list[dict[str, Any]]        # append-reduced

    episodic_refs: list[str]
    semantic_queries: list[dict[str, Any]]

    budget: BudgetLedger                   # budget_usd, spent_usd, tokens
    iteration_count: int = 0
    depth: int = 0
    loop_ceiling: int = 25
    depth_ceiling: int = 5
    error_counters: dict[str, int]         # merge-reduced

    requires_human_approval: bool = False
    pending_hitl: Optional[dict[str, Any]]
    hitl_history: list[dict[str, Any]]
```

`TaskState` carries `task_id`, `owner_squad`, `description`, `status`
(pending/running/blocked/done/failed/surfaced), the envelope id that
triggered it, and a priority tag (P0..P3). Tasks are the unit the
synthesizer reasons over.

## 4. Cross-squad message schemas

Every cross-squad message inherits `HydraEnvelope` (`hydra_core/schemas.py`):

```python
class HydraEnvelope(BaseModel):
    id: UUID
    type: Literal[...]                    # discriminator
    origin_squad: str
    target_squad: Optional[str]
    workflow_id: UUID
    parent_id: Optional[UUID]
    context_refs: list[MemoryRef]         # handles, not blobs
    constraints: Constraints              # budget, deadline, risk_tolerance
    created_at: datetime
```

The discriminator types currently defined:

- `CSuiteDecisionPacket` — produced by `executive`, consumed by anyone.
- `PRD` — product requirement doc; produced by `engineering` or `executive`.
- `ArchRFC` — architecture RFC; produced by `engineering`.
- `DevTask` — granular implementation unit; consumed by `engineering`.
- `CreativeBrief` — produced by `executive` or `sales-gtm`; consumed by `garland`.
- `ShotList`, `AssetJob` — internal to and emitted by `garland`.
- `DecisionRecord` — terminal artifact, emitted by every squad and merged
  by the synthesizer.
- `HITLRequest` — any node can raise one; surfaces to the approval gate.
- `Handoff` — explicit cross-squad delegation with privilege scope.

A `schema-validate` hook runs at every squad-boundary edge. Invalid
envelopes fail closed (the task moves to `failed` and the error counter
increments).

## 5. Memory tiers

Three tiers, all exposed as MCP resources so any squad can read them by
handle:

| Tier | Storage | Lifetime | Handle form |
|---|---|---|---|
| Ephemeral | rolling prompt window | one node invocation | n/a (inline) |
| Episodic | SQLite, `~/.hydra/episodic.db` | append-only, full retention | `ep://wf/<workflow_id>/<task_id>/<seq>` |
| Semantic | none shipped: `hydra-mem.semantic_search` is a SQLite `LIKE` search over the episodic log; `SemanticIndex` is an in-memory fallback and the seam for a vector store | process lifetime | `sem://<index>/<doc_id>` |

`hydra_core/memory.py` provides `append_episodic`, `resolve_episodic`,
`list_episodic`, and `SemanticIndex` with per-squad read scoping. Agents
receive **handles** — never raw payloads — to keep prompt cost predictable.
The synthesizer is the only node allowed to dereference handles in bulk.

## 6. MCP host topology

Hydra consumes MCP servers registered at operator-managed user scope
(`~/.claude.json` mcpServers). It does **not** register them itself.
The servers fall into three categories:

### 6a. In-repo MCP servers (shipped with Hydra)

| Server | Location | Purpose |
|--------|----------|---------|
| `hydra_memory` | `mcp_servers/hydra_memory/server.py` | Thin shim over SQLite episodic store + TheEights cells |
| `executive_suite` | `mcp_servers/executive_suite/server.py` | Read-only introspection of ExecutiveSuite's `.claude/` directory (roster, skills, commands, output) |
| `rlm_creative` | `mcp_servers/rlm_creative/server.py` | Read-only introspection of the RLM-Creative plugin under `plugins/rlm-creative/` |
| `hydra_toolshed` | `mcp_servers/hydra_toolshed/server.py` | Search-describe-execute meta-tools over large tool catalogs (Speakeasy Dynamic Toolsets pattern) |
| `hydra_gateway` | `mcp_servers/hydra_gateway/server.py` | Unified proxy — consolidates all backend servers behind a single MCP registration with static tool catalog and on-demand backend connections |
| `hydra_control` | `mcp_servers/hydra_control/server.py` | Engine control surface. 17 tools, including the attended verbs `hydra.workflow.plan` / `.step` / `.submit_host_result` / `.finalize` (each runs `python -m hydra_core.cli`), `hydra.workflow.launch`, `hydra.workflow.submit_envelopes`, `hydra.squad.list`, `hydra.repo.list` / `.resolve`, `hydra.control.ping`, `hydra.workflow.resume` (launches the CLI resume path for a paused HITL gate — approve/reject/modify-budget/force-dispatch), `hydra.cockpit.audit` (files a `cockpit_write` audit envelope through the attestor for actions taken from the mesh console) |
| `xenia_tickets` | `mcp_servers/xenia_tickets/server.py` | Customer-support ticket filing for the Xenia Hearth squad. 9 tools: `xenia-tickets.create`, `.get`, `.list`, `.comment`, `.update_fields`, `.recommend`, `.send_response`, `.execute_approved`, `.ping`. Mutating tools (`send_response`, `execute_approved`) verify a server-side WS-AUTH operator/agent capability token (`mint_for_tool.py` + `clearance.py`) before acting — actor identity is taken from the dispatcher binding, never self-reported |

(Other shipped pack-shim servers — `xenia`, `xenia_kb`, `senate`,
`marketbliss`, `rlm_gaming` — follow the same read-only-introspection pattern
as `executive_suite`/`rlm_creative`.)

These are pack-shim servers that read filesystem state from sibling
projects. They are **not** the primary execution path for their
respective squads — `executive_suite` and `rlm_creative` provide
enrichment data (live roster, skill catalogue) while the actual work
flows through the squad's `claude-native` entrypoint.
`hydra_control` and `xenia_tickets` are the exception: they perform
real side-effecting writes (workflow resume, audit filing, ticket
mutation) and therefore enforce HITL-capability / WS-AUTH gating.

### 6b. Externally registered sibling servers (operator must install)

| Server | Source project | Purpose |
|--------|---------------|---------|
| `pp_harness` | [pair-programmer](https://github.com/lebobo88/pair-programmer) | Engineering work: `start_run`, `start_stage`, `archive_artifact` |
| `pp_codex` | pair-programmer daemon | Cross-vendor critique (OpenAI Codex) |
| `pp_agy` | pair-programmer daemon | Cross-vendor critique (Antigravity/agy) |
| `eights` | [TheEights](https://github.com/lebobo88/TheEights) | Evolution, governance, memory, cells |
| `agentsmith` | [AgentSmith](https://github.com/lebobo88/AgentSmith) | Artifact validation, audit, constitution attestation |

In **standalone mode** these are registered directly in `~/.claude.json`.
In **gateway mode** their specs live in `~/.hydra/backends.json` and the
gateway proxies them — see §6e.

### 6c. Non-MCP execution paths

| Squad | Entrypoint | Mechanism |
|-------|-----------|-----------|
| Executive, Garland, Legal, RLM-Gaming, 5 marketing-*, Planning | `claude-native` | `node_dispatch` defers the task to the attended host cursor; `hydra.workflow.step` returns a `host_action` naming the squad's lead agent (`hydra_core/native_packs.py`), which the host spawns as a plugin-scoped subagent. No in-graph path. |
| Customer Support | `claude-skill` | `dispatcher.invoke_claude_skill()` → host-pickup envelope; Claude Code invokes the pack's skill |
| Stubs | `stub` | Returns a placeholder `DecisionRecord` |

The loader also accepts `agent-impersonation` and `subprocess`; no squad
declares either today.

Only the Engineering squad uses MCP as its primary execution path.

**Attended vs detached execution.** Engineering dispatch runs in one of two
modes, differing only in *where* the pp stage loop runs. In **attended** mode
the host session drives the lifecycle in-context — `hydra.workflow.plan` →
loop `hydra.workflow.step` + spawn `Agent` subagents →
`hydra.workflow.submit_host_result` — while the Python engine stays
authoritative (ledger, budget, judge routing, finalize gates). In **detached**
mode `hydra_workflow_launch` detaches `hydra run --live` and the stage loop
runs headlessly in the background. Attended execution is single-stream;
fleet/parallel work always takes the detached path.

Note the mode is selected by **which CLI verb the host invokes**, not by an
engine flag. (`HYDRA_HOST_DRIVEN` is retired — it was never read by any
Python, and the `hydra-route-directive.ps1` hook that once used it for
guidance now emits an unconditional attended directive; interactive sessions
are always attended, and detached launch is automation-only behind
`HYDRA_ALLOW_DETACHED=1`.) The engine's real behavioral switch is
`dispatcher.live_execution` (`dispatcher.py`), which `build_supervisor` uses
to auto-wire `drive_pp_loop` and the `MCPCritiqueClient`; the engine itself is
mode-agnostic.

### 6c-bis. Cross-vendor judge selection for an engineering stage

`hydra_core/judge_vendor.py::_judge_vendor_chain` is the single authority for
which vendor judges a stage's diff. It is shared by both lanes — the headless
drive loop (`squad_node._drive_pp_stage_loop`) and the attended host-bridge
(`host_bridge`) — so the two cannot drift. Its rule: `generator=codex` maps to
`agy`, `generator=agy` maps to `codex`, and for a `claude` generator the
tiebreak is gate-type driven. The generator's own vendor can never appear in the
returned chain — three guard sites enforce it (primary selection, the
`preferred_producers` append loop, and the defensive other-lane append loop) —
because a same-vendor judge records `cross_vendor=0` and trips the F31
downgrade.

The **gate type** is derived from the dispatched envelope by
`squad_node._gate_type_for_envelope`:

| Envelope type | Gate type |
|---|---|
| `PRD` | `spec` |
| `ARCH_RFC` | `design` |
| `DEV_TASK` / `HANDOFF` | `code_style` |
| anything else | `code_style` (default) |

The gate type is resolved **once per stage** and reused for both
`gate_eligible_judges` and vendor selection, so the two cannot disagree. In the
attended lane `host_bridge.begin_stage` persists it as `cursor['gate_type']` and
`_apply_generate` reads that persisted value.

For a `claude` generator the tiebreak (`_CODEX_PREFERRED_GATE_TYPES` /
`_AGY_PREFERRED_GATE_TYPES`) **deliberately diverges** from pair-programmer's own
mapping, by operator decision (not drift):

| Gate type | pair-programmer prefers | Hydra picks |
|---|---|---|
| `security` | agy | **codex** |
| `spec` | agy | **codex** |
| `contract` | codex | codex *(unchanged)* |
| `design` | codex | **agy** |
| other | — | pp's `preferred_producers` order |

Only `security`/`spec` and `design` differ; `contract -> codex` is identical in
both systems. This is a considered override — a future reader comparing the two
repos should not "fix" it.

### 6c-ter. Attended cost provenance (B8) — estimate, never block

An attended host result (the `result` dict a caller hands to
`submit_host_result`) can omit `cost_usd`. Previously this silently charged the
stage $0.0 — a CFO tripwire reading a run's real spend as free money.
`host_bridge._priced_cost` now resolves, per accrual call (generate / judge /
squad-result):

- **measured** — the host reported `cost_usd` directly (unchanged behaviour).
- **estimated** — no `cost_usd`, but `tokens_in`/`tokens_out` and a `model` id
  were reported; `hydra_core/pricing.py::price_call` prices the call from a
  built-in rate table (overridable at `<HYDRA_HOME>/pricing.json`).
- **unmeasured** — neither a cost nor a priceable model+tokens; contributes
  $0.0 and emits an `attended.cost_unmeasured` trace event. This is a log, not
  a gate: no HITL, no block, and the stage still finalizes normally.

The stage's overall `cost_source` (surfaced in `_step_result` and read by
`cli.py`'s `charge_and_gate` call) picks the highest-priority source seen
across the stage's accrual calls — `estimated` > `measured` > `unmeasured`.
`governance.record_cost(state, usd, tokens, source=...)` folds measured AND
estimated dollars into `budget.spent_usd` (so the 80%/100% tripwires see
estimated money too — that is the point) while `budget.estimated_usd` tracks
only the estimated portion as a companion counter, and `budget.unmeasured_stages`
counts stages priced at $0.0 for lack of any usable signal.

**Host-side companion:** `hydra_core/transcript_cost.py::summarize_transcript_cost`
sums a subagent transcript's per-turn `message.usage` (JSONL,
`input_tokens`/`output_tokens`/`cache_creation_input_tokens`/
`cache_read_input_tokens` + `message.model`) and prices it through
`pricing.price_call`, so a host driving the attended loop can report a real
`cost_usd` instead of relying on the engine's estimate.

**Repo targeting.** The envelope's `target_repo_id` wins when present; otherwise
`squad_node._via_mcp` falls back to the workflow's already-resolved
`state.target_repo_id` (allow-list validated at intake in `supervisor.py` via
`_is_known_repo`, unknown ids routed to HITL). This matters because only
`DevTask` and `CSuiteDecisionPacket` define `target_repo_id` — `PRD` and
`ARCH_RFC` do not — so before this fallback existed those envelopes reached
engineering via ingest `execute_squad` and then failed the WS1-E guard, making
the `design -> agy` route unreachable. The WS1-E guard still fires when *neither*
source resolves: engineering never silently falls back to the Hydra cwd.

**Failover is engine-side only.** On `{judge_tool_failed: true}`,
`host_bridge._apply_judge` advances the vendor chain, re-issues the same
`call_key` to the next vendor, and traces `attended.judge_vendor_failover` (or
`..._exhausted`, surfacing the stage). The judge subagent must never substitute a
vendor itself, since a blind agent-side fallback can land a same-vendor judge.

Finally, `hydra_core/judge/router.py`'s post-synthesis gate is intentionally
hardcoded codex-only and exempt from the `preferred_judge_vendors` policy knob
that drives the rest of vendor preference.

### 6d. RBAC enforcement

Each squad's `squad.yaml#tools` block declares which tools and MCP
servers the squad is authorized to use, with privilege levels
(`read | write | execute | destructive`). `MCPStdioDispatcher.call_mcp()`
validates every call against the calling squad's tool allowlist and
rejects unauthorized access with a telemetry event. Cross-squad tool
delegation is supported via `Handoff` envelopes carrying explicit
`granted_tools` lists with expiration timestamps.

**RA-3 — pack shim auto-authorization.** Each pack-backed squad (the
`claude-skill` and `claude-native` squads listed below) is
automatically authorized for its own MCP shim pair without a `squad.yaml#tools`
entry — `garland` → `rlm_creative`, `legal-compliance` → `senate`,
`customer-support` → `xenia`, `rlm-gaming` → `rlm_gaming`,
`marketing-*` → `marketbliss`. This auto-authorization is narrow: only the
shim server/prefix pair registered in `squad_node._SKILL_PACK_SHIMS` is allowed.
An unknown slug (no shim entry) fails **CLOSED**: `_resolve_skill_shim` returns
`None`, the adapter surfaces a typed `surfaced` `SquadResult`, and the squad's
task status becomes `surfaced` — never a silent fallback to a wrong server.

**RA-1 — enforcement hook bypass guard.** The `hydra-block-direct-write.ps1`
PreToolUse hook permits `HYDRA_PP_STAGE_ACTIVE=1` to bypass write enforcement
only when a real active-stage marker file also exists on disk. A bare env-var
set outside an actual stage (e.g. a leaked or manually-set value) is ignored;
the hook logs `bare HYDRA_PP_STAGE_ACTIVE=1 ignored (no active stage marker)`
and enforcement stays on.

**Enforcement layers per transport (asymmetry, by design).** Two enforcement
stacks exist, and only one of them covers each transport. Host-session tool
calls (the operator, or Hydra-spawned attended subagents with pp's `.claude`
linked) pass through pp's client-side `hooks.json` Pre/PostToolUse hooks
(enforce-vendor-matrix, enforce-sandbox-policy, cost-tally, …) *in addition
to* Hydra's own session hooks. Hydra's **headless** dispatch path
(`MCPStdioDispatcher.call_mcp` stdio) bypasses all client-side hooks on both
sides; its integrity rests on Hydra RBAC (§6d) plus pp's **server-side**
gates — vendor pinning, Reflexion×1/loop-ceiling, findings-closed rejudge,
finalize auto-downgrade. Any policy that must hold on the headless path must
therefore be enforced server-side in the pp daemon (e.g. the codex sandbox
`danger-full-access` deny), never only in a client hook.

### 6e. Gateway consolidation (two-layer registry)

In gateway mode, Claude Code registers only `hydra_gateway`. Backend
specs live in a separate Hydra-owned file:

| Layer | File | Reader |
|-------|------|--------|
| Claude-visible | `~/.claude.json` (only `hydra_gateway`) | Claude Code |
| Backend registry | `~/.hydra/backends.json` | Gateway + internal dispatcher |

The gateway reads `backends.json`, connects to each backend via stdio,
and re-exposes their tools under namespaced names:
`{server}__{tool_name}` → Claude sees `mcp__hydra_gateway__{server}__{tool_name}`.

Both prefixes name the same gateway tool: `mcp__hydra_gateway__{server}__{tool_name}` and, when the gateway is registered by the plugin, `mcp__plugin_hydra_hydra_gateway__{server}__{tool_name}` (see `hydra_core/tool_names.py`).

Hydra's internal dispatcher (`MCPStdioDispatcher`) also reads
`backends.json` as a fallback, so supervisor/judge/squad_node calls
still work when backends are absent from `~/.claude.json`.

**Gateway RBAC scope.** Per-squad RBAC binds on the Python dispatcher path —
`MCPStdioDispatcher._check_tool_rbac` validates every squad-originated call
against the calling squad's `squad.yaml#tools` allowlist (§6d). Direct operator
tool calls made through the gateway (e.g. from a Claude Code session) are an
**intentional flat passthrough**: the gateway proxies and namespaces, it does
not arbitrate per-squad privilege.

**Connect timeout.** The gateway's backend connection timeout is tunable via
`HYDRA_GATEWAY_CONNECT_TIMEOUT_S` (float seconds, env var). Individual backends
can further override this via a `connect_timeout_s` key in their
`~/.hydra/backends.json` spec. Precedence (highest → lowest): per-backend
`connect_timeout_s` → `HYDRA_GATEWAY_CONNECT_TIMEOUT_S` → built-in default.
See `mcp_servers/hydra_gateway/server.py` `AsyncBackendPool._connect_timeout_for`.

See `docs/MCP_SETUP.md` for migration and setup instructions.

#### Tool CLI and loopback broker (W3.3)

`hydra tool` (Hydra#96) lets an agent in a Claude Code Bash shell call a
governed gateway tool without spawning its own backend processes. The CLI is a
second route into the same gateway core and never decides policy. Design note:
`docs/design/w3-3-tool-cli-broker.md`. Forms (each also accepts `--no-fallback`):

```
hydra tool list
hydra tool describe <server> <tool>
hydra tool call <server> <tool> [json-args | -]
```

`json-args` is one JSON object, or `-` to read it from stdin; omitted means `{}`.

**Files.**

| File | Role |
|------|------|
| `hydra_core/gateway_broker.py` | Loopback broker: server, client, endpoint files, outcome classes |
| `mcp_servers/hydra_gateway/server.py` | `GatewayCore.dispatch` (shared), broker lifecycle in `run()`, stale sweep |
| `hydra_core/tool_cli.py`, `hydra_core/cli.py` | `hydra tool` commands, fallback rules, exit codes |
| `plugins/hydra/bin/hydra`, `hydra.cmd` | Bare `hydra` launcher for the Bash tool PATH |

**Broker.** Bound to the literal `127.0.0.1` (port 0); `serve()` raises for any
other host or a non-loopback bound address, and non-loopback peers are dropped.
Auth is a mutual HMAC-SHA256 challenge-response: the server MAC covers both
nonces and the request and response digests, the client MAC both nonces and the
request digest; the server verifies the client MAC before the handler runs. The
token never crosses the socket. Frames are size-capped (4 MiB request, 32 MiB
response), the server-side handshake times out after 5 s, and each connection
carries one request. Each gateway writes a per-process endpoint file
`<HYDRA_HOME or ~/.hydra>/broker/gw-<pid>-<instance8>.json` (0600, exclusive
create, atomic rename), last, so a visible file means a listening broker. The
client opens it nonblocking and checks the directory chain: descriptor-relative
(`O_NOFOLLOW|O_DIRECTORY`) on POSIX; `lstat`/reparse-point by pathname on
Windows, which leaves a documented check-to-open window. Start is fail-soft: a
failure emits `gateway.broker.start_failed` and the gateway runs without a
broker. At startup the gateway sweeps another instance's file only on a
definitive connect refusal (`ConnectionRefusedError`/WinError 10061, 0.5 s
probe); it never uses `os.kill` and never sweeps its own pid. On shutdown
`run()` closes the listener and removes its file, with an `atexit` backstop.

**Env switches.**

| Variable | Effect |
|----------|--------|
| `HYDRA_GATEWAY_BROKER=off` | Gateway does not start the broker |
| `HYDRA_TOOL_FALLBACK=off` | CLI never falls back in-process (same as `--no-fallback`); an `absent` outcome then prints `gateway.broker_unavailable`, exit 2 |
| `HYDRA_ROOT` | Launcher checkout root (first in discovery order) |
| `HYDRA_PYTHON` | Launcher interpreter override; used as given, never probed (see Launcher and PATH) |

**Attribution rule.** `GatewayCore.dispatch` serves MCP calls (`route='mcp'`,
stamped) and CLI/broker calls (`route='cli'`). It resolves identity itself, via
`_resolve_call_identity`, before any governed call. On the CLI route any client
`_hydra_ctx` stamp is stripped and discarded unverified, so identity is unbound.
Identity mode (`HYDRA_GATEWAY_IDENTITY_MODE`, read per call): under `off` nothing
is resolved; under `audit` the unstamped call resolves as missing, the gateway
emits `gateway.identity.missing` and the call proceeds; under `enforce` the
resolution sets an identity denial, and the call is refused with
`gateway.identity_denied`, reason `missing`. The broker token authenticates the
transport only and never grants identity.

**Dispatch split.** `GatewayCore.dispatch` handles meta-tools (`gateway.*`)
directly through `_handle_meta_tool`, without `governed_call`. It hands routed
backend calls (and uncatalogued `server__tool` names) to `governed_call`, which
runs in this order: the identity denial set by dispatch, if any; the catalog
check (`gateway.catalog_refused`); RBAC via `check_tool_rbac`
(`gateway.rbac_denied`; in shadow mode it emits `gateway.identity.would_deny`
and proceeds); the venom gate (`gateway.venom_refused`); then the backend call.
Telemetry events are `gateway.call.allow`, `gateway.call.deny`,
`gateway.call.refuse` and `gateway.call.error`. Both routes share this logic, so
payloads match when the effective identity and policy context match. They need not match otherwise:
under `enforce` a validly stamped MCP call can succeed where the equivalent CLI
call is denied, because the CLI route is unbound.

**Outcome classes.**

| kind | When | Effect |
|------|------|--------|
| `absent` | Pre-dispatch: no file, refused, timeout, no or garbage hello | Next candidate (newest first); fallback allowed once all are absent |
| `auth_failed` | Pre-dispatch: endpoint file fails security checks | Exit 2, no fallback |
| `indeterminate` | Post-dispatch: timeout, dropped connection, bad response MAC | Exit 2 with `gateway.broker_indeterminate`; no fallback, no retry |
| `ok` | Response MAC verified | Print the gateway's response (a text response is printed as returned) |

**No fallback after dispatch.** Once the authenticated request frame is written
the gateway may have run the tool, so a retry or stdio fallback could repeat a
side effect. The in-process fallback (`route='cli'`, unbound, audited as
`gateway.cli.fallback`) is reachable only when every candidate is `absent`.
Exit codes: 0 ok, 1 governed refusal or backend failure, 2 usage, transport,
`auth_failed` or `indeterminate`, 127 launcher cannot find the checkout. Argv is
never echoed in errors.

**Launcher and PATH.** Claude Code documents plugin `bin/` files as on the Bash
tool's PATH while the plugin is enabled
([docs](https://code.claude.com/docs/en/plugins/components.md#executables)).
This is a Claude Code host-interface capability only; the Hydra gateway stays
authoritative for identity and RBAC, and PATH placement grants no authority.
The launcher never reads `CLAUDE_PLUGIN_ROOT`. Root order: `HYDRA_ROOT`, the
`../../..` script anchor, then `$AIAPP_BASE/Hydra`; otherwise exit 127. It
accepts an automatically discovered interpreter (`python`, `python3`, `py -3`)
only if a probe exits 0 and prints the exact sentinel `HYDRA_PY_OK` (Python
3.11+), so Store stubs are rejected. `HYDRA_PYTHON`, when set, bypasses that
check: `bin/hydra` runs it as the single command word and `hydra.cmd` runs it
quoted, with no probe or version check, so the operator owns its validity.
`--launcher-root` prints the resolved root. `hydra.cmd` exits 126 when it cannot
probe because TEMP is unusable (or cannot inspect arguments and finds no
interpreter); setting `HYDRA_PYTHON` skips the probe. Subagent Bash and Windows
Git Bash `bin/` handling are undocumented; `pm1-bin-path-validation` checks that a bare `hydra` resolves to
`<repo>/plugins/hydra/bin/hydra` in both contexts, and its failure blocks
completion. A pip-installed `hydra` console script can shadow the launcher
depending on PATH order, so pm1 checks the resolved path. The pip script is now `hydra-cli` (Hydra#215).

### 6f. AgentMesh enrollment (the binding control plane)

Hydra is an enrolled member of **[AgentMesh](https://github.com/lebobo88/AgentMesh)**,
the thin governed control plane that binds the nine sibling AI systems
into one mesh. AgentMesh provides one registry (SQLite
`~/.agentmesh/state.db`, the **sole writer** of `~/.hydra/backends.json`),
one lifecycle supervisor, one observability plane, one federated
read-only audit timeline, one external protocol edge (A2A, REST,
MCP-over-HTTP), and one operator console. It **enforces no governance of
its own** — authority remains with TheEights → AgentSmith → Hydra; the
mesh routes and observes, it does not arbitrate.

Hydra enrolls via the root **`mesh-manifest.yaml`** (`kind: SiblingManifest`),
which AgentMesh validates fail-closed: JSON-Schema validation against
`mesh-manifest.schema.json`, constitution attestation through TheEights
(`eights.constitution.attest` with `consumer="hydra"`, per the
TheEights → AgentSmith → Hydra precedence order), and AgentSmith
structural inspection must all pass before enrollment.

The manifest surfaces Hydra's MCP servers to the mesh:

| Manifest field | Value | Notes |
|----------------|-------|-------|
| `metadata.id` / `backendsKey` | `hydra` / `hydra_memory` | gateway registry key the mesh manages in `~/.hydra/backends.json` |
| `runtime.entrypoint` | `mcp_servers/hydra_memory/__main__.py` | the enrolled `hydra_memory` surface |
| `healthProbe.tool` | `hydra-mem.ping` | no-arg liveness probe |
| `audit.exportTool` | `hydra-mem.list_workflow` | episodic records exported for federated audit stitching (authoritative chain stays in TheEights) |
| `governance.attestTool` | `hydra-mem.read_episodic` | governance-connectivity probe; formal hash attestation routes through TheEights |

The read-only workflow/squad/HITL surface (`hydra-mem.workflows_list`,
`.workflow_status`, `.squad_list`, `.hitl_pending`) and the
`hydra_control` resume/audit server (§6a) are what the unified mesh
console reads and acts through. The mesh is the sole writer of
`~/.hydra/backends.json`; Hydra's gateway and internal dispatcher (§6e)
remain its readers.

### 6e. Attended broker dispatch (W3.5, Hydra#98)

`cli._attended_live_dispatcher` returns a `BrokerDispatcher`
(`hydra_core/broker_dispatcher.py`) instead of a bare `MCPStdioDispatcher`
when a gateway loopback broker is advertised, so every attended verb
(`step`, `submit`, `finalize`) reuses the gateway's single pooled backend
session rather than spawning a daemon per call. The RBAC/venom pre-check and
the per-tool timeout are the stdio dispatcher's, reused unchanged.

- **Advertised:** the call goes to the broker; the response is decoded like a
  stdio result.
- **`absent`** (no usable endpoint; nothing was sent): falls back to stdio for
  that call, once, and logs `dispatch.broker_fallback`.
- **`auth_failed` and `indeterminate`:** surface a `BrokerDispatchError` with
  no fallback and no retry. An `indeterminate` call may already have executed,
  so replaying it on stdio is unsafe.
- **`HYDRA_ATTENDED_BROKER=0`** forces the stdio dispatcher.

## 7. Governance plane

`hydra_core/governance.py` is intentionally small and pure. The key
functions:

```python
record_cost(state, usd, tokens)            # increments BudgetLedger
should_downgrade_model(state, threshold=0.8)
should_block_for_budget(state)
should_circuit_break(state, node, max_consecutive=3)
redact_for_squad_boundary(text)
enforce_governance(state, ...) -> GovernanceVerdict
```

Behaviour:

- **HITL**: `interrupt_before=["approval", "synthesis", "judge_synthesis"]`.
  The planner builds and files the `pending_hitl` request *before* the
  interrupt (so a paused workflow already carries the gate for
  `/hydra:status` and TheEights' HITL queue). Three triggers raise the
  approval gate:
  - **high_risk** — any P0/P1 task, or any task whose squad has an explicit
    `hitl_required` gate. `reason="high_risk"` is a frozen-contract value the
    mesh console keys off of.
  - **acceptance_criteria** (WS9) — a major (P0/P1) task on a squad *without*
    its own `hitl_required` gate is dispatching with no structured
    `TaskState.acceptance_criteria`. The gate pauses with
    `reason="acceptance_criteria"` and options
    `[approve_with_criteria, reject, modify-budget]`, asking the operator to
    confirm or supply criteria before dispatch. When a squad gate already
    fired (`reason="high_risk"` wins), missing-criteria detail is still
    appended to the summary so the operator is never blind to it.
  - **over_budget** — see Budget below.
- **Model tier propagation** (WS9): `TaskState.model_tier` (`haiku | sonnet |
  opus | fable | deep`, normalised by `hydra_core/tiers.py#normalize_tier`,
  fail-closed on unknown tokens) is threaded from the dispatch envelope /
  operator flag onto every per-squad dispatch packet and onto best-of-N and
  Reflexion-retry packets (`supervisor.py`). `fable`/`deep` route to
  pair-programmer's deep-reasoning team and are operator/flag-driven only —
  there is no automatic escalation path.
- **Budget**: enforced per workflow. At 80% consumption Hydra signals the
  current squad to downgrade model tier (mirrors PP's cost router); at
  100% it blocks dispatch and raises an HITL.
- **Loop ceiling**: `iteration_count >= loop_ceiling` (default 25) or
  `depth >= depth_ceiling` (default 5) terminates with `surfaced`.
- **Circuit breaker**: three consecutive failures on the same node
  disables that node for the rest of the workflow.
- **Redaction**: every cross-squad message passes through
  `governance.redact_for_squad_boundary()`, which strips PII (SSN,
  credit card, email, phone) and neutralizes MCP-attack patterns
  (prompt injection, cross-tool exfiltration, base64 obfuscation).
  Applied at squad dispatch and synthesis boundaries in `supervisor.py`.
- **Envelope validation**: `schemas.validate_envelope()` runs at every
  squad-boundary edge. Invalid envelopes fail closed (task → `failed`,
  error counter increments).
- **Telemetry**: OTEL spans per node plus JSONL trace at
  `<project>/.hydra/<workflow_id>/trace.jsonl` in PP-compatible format.
  Boundary crossings (dispatch, synthesis, redaction, RBAC violations)
  emit structured trace events.
- **Synthesis episodic persistence** (RA-8): after merging all results,
  `node_synthesis` appends the `DECISION_RECORD` and each artifact ref to
  episodic memory (`kind="decision_record"`, keyed
  `ep:<workflow_id>:decision_record`; one additional entry per artifact ref).
  Fail-soft — a DB error (locked file, schema mismatch) never prevents
  synthesis from returning its result.
- **Eights spool drain**: when the TheEights daemon is offline, pending spool
  entries are buffered on disk. `hydra doctor` probes the spool depth and emits
  a WARN when it exceeds `HYDRA_EIGHTS_SPOOL_WARN` (default 100). Run
  `python -m hydra_core.cli eights-drain` (or `hydra eights-drain`) to replay
  buffered calls via `EightsAttestor.replay_pending` in a bounded batch (default
  500 per run). Drain is fail-soft: entries remain on disk when the daemon is
  still unreachable; stale `.partial` crash-residue files older than 1 hour are
  removed unconditionally.
- **HITL lifecycle reconciliation (E2-17)**: every `hydra_gate` request Hydra
  files with TheEights carries `expires_at` = now + `HYDRA_HITL_EXPIRY_HOURS`
  (default 24h, the hitl-protocol wait window). Terminal transitions —
  `hydra resume` (gate-scoped), the `abort` option, `hydra reap --apply` —
  issue `eights.governance.hitl.resolve`, fail-soft and spooled. `hydra doctor`
  WARNs above `HYDRA_HITL_PENDING_THRESHOLD` (default 25) pending rows, and
  `hydra eights-hitl-reconcile [--apply]` sweeps the queue against the
  checkpoint store, resolving only terminal/unknown workflows' rows.

### 7a. Operator key and gate-clearing capability (W3.4, Hydra#97)

Claude Code tool permissions and hooks are host-interface capabilities. They shape what an agent may try, but they are not the authority. Two Hydra components stay authoritative: the backend's own `operator_identity_required` precheck, and the gateway capability stage. Details: `docs/design/w3-4-gate-clearing-capability.md`.

**Operator key source** (`hydra_core/auth/capability.py`). The key is read from `<HYDRA_HOME or ~/.hydra>/keys/operator.key`. The path has no override env var. The file wins over `HYDRA_OPERATOR_KEY`. A present but insecure file (a symlink, a reparse point, a non-regular file such as a FIFO, or one over 4096 bytes) yields no key and no env fallback. `HYDRA_OPERATOR_KEY` is a deprecated fallback used only when the file is absent, and it warns once per process.

**Migration.** `hydra operator-key init --from-env` is run by the operator in their own terminal. It writes the file with `O_EXCL` and never overwrites. It refuses key material whose hex encoding exceeds the reader's 4096-byte limit, so keys over 2048 bytes are refused. Removing the old value from `backends.json` is an optional manual step that Hydra describes but never performs or scripts.

**Gate-clearing table** (`hydra_core/gate_clearing.py`). One literal table classifies each `(server, tool)` as `gate_clearing` or `not_gate_clearing`, with a verifier of `gateway` or `backend`. `classify` returns `None` for an unclassified tool, and the gateway stage refuses it.

**Gateway capability stage** (`hydra_core/gateway_runtime.py`, `_gate_clearing_stage`). It runs after the catalog check and before RBAC. For a `gateway`-verified tool it calls `verify_operator_capability` with capability `gateway.gate_clear`, resource `<server>/<tool>`, and a workflow id taken from the call args, else `gateway`. The caller supplies the token in the reserved arg `_hydra_operator_capability`. Any failure, including an unclassified tool or no configured key, returns the refusal code `gateway.operator_capability_required`. `backend`-verified tools are delegated and traced as `gateway.gate_clearing.delegated`.

**`hydra capability mint`** (`hydra_core/curated_cli.py`) is the operator-only way to obtain that token. It refuses unless `HYDRA_OPERATOR_ID` is set, a key is configured, and the target is a `gateway`-verified gate-clearing tool.

**Shell hook** (`plugins/hydra/hooks/hydra_gate_shell.py`). A PreToolUse hook registered for both the Bash and the PowerShell tool in `plugins/hydra/hooks/hooks.json`. It exits 2 on `resume`, `approve`, `capability`, `operator-key`, `budget --set`, and `tool call` against a gate-clearing or undeterminable target. It also exits 2 on an unreadable payload, on any internal exception, and on a command that names a Hydra CLI program but cannot be tokenized. A command that names no Hydra CLI program and fails to tokenize is allowed, so ordinary commands are not blocked by mistake. Parsing is dialect-aware: in Bash a number is a file-descriptor prefix only as a separate token, and PowerShell block comments (`<# #>`) do not nest.

**Budget posture (Hydra#217).** `hydra budget <wf> --set` is refused with `operator_identity_required` when no operator key is configured, before any checkpoint is opened. Before W3.4 it warned and proceeded with an unsigned token. Read-only `hydra budget` is unchanged. Run `hydra operator-key init` first.

## 8. Delegation to PP, ES, and RLM

**Pair-programmer (engineering).** Entrypoint is `mcp`. Hydra opens an
MCP client session against the local `pp-daemon` and invokes
`pp.harness.start_run`, `pp.harness.start_stage`, `pp.codex.generate`,
`pp.codex.critique` / `pp.agy.critique`, and `pp.harness.archive_artifact`. The squad
yaml's `invoke.mode` selects between `pp_run`, `pp_team`, `pp_best_of`,
and `pp_review`; `default_team` is `feature-team`, `forum_for_review`
is `change-advisory-board`. Engineering produces `PRD`, `ARCH_RFC`,
`DEV_TASK`, and `DECISION_RECORD` envelopes. See
`squads/engineering/squad.yaml` for the full surface.

**ExecutiveSuite (executive).** Entrypoint is `claude-native` — ES is a
Claude Code plugin (`executive-suite`). On the attended path
`hydra.workflow.step` returns a `host_action` for the squad's lead agent
(`executive-suite:boardroom`), which the host spawns as a subagent. Only
the lead is mapped today (`hydra_core/native_packs.py`); the other heads
are reached through the lead, not dispatched by the engine (Hydra#89
changes this). The squad emits a `CSuiteDecisionPacket`.

**RLM-Creative (garland).** Entrypoint is `claude-native`; the lead agent
is `rlm-creative:calliope`, dispatched the same way. The garland squad emits
`SHOT_LIST`, `ASSET_JOB`, and `DECISION_RECORD`. Outputs land under
`RLM/output/{phase}/{topic}-{date}.md` per the squad yaml.

**Packaging (Hydra#273).** Claude Code is the install and load interface;
the Python engine stays authoritative for state, HITL, budgets and governance.
The `hydra` plugin declares the packs as
[plugin dependencies](https://code.claude.com/docs/en/plugins/dependencies)
and ships the gateway in `.mcp.json`. `.claude-plugin/marketplace.json` pins
each pack to a release tag with a
[plugin source](https://code.claude.com/docs/en/plugins/marketplace-reference#plugin-sources)
`ref` (`git-subdir` for ExecutiveSuite and MarketBliss). The dependencies carry
no `version` range, because ranges resolve against `{name}--v{version}` git tags
and the packs are tagged `vX.Y.Z`. `rlm-creative` and `senate` are listed but
are not dependencies (their tagged manifests do not load). Installing a pack
does not change how it is dispatched: `claude-native` leads still resolve
through `hydra_core/native_packs.py`. TheEights has no plugin manifest.

## 8a. Cross-repo fleet dispatch (WS8)

A single workflow can fan out engineering work across *distinct sibling
repos* in parallel. Three `hydra_core` modules cooperate.

### Sibling-repo registry (`hydra_core/repo_registry.py`)

`target_repo_id` on `HydraState` directs pair-programmer at a sibling
repository. Resolution is **allow-list-only** — raw path strings are
rejected (the allow-list is the injection guard). The built-in allow-list maps
twelve `repo_id`s (`hydra`, `pair-programmer`, `agentsmith`, `theeights`,
`xenia`, `executivesuite`, `senate`, `marketbliss`, `mc-test`, `rlm-creative`,
`rlm-gaming`, `candc`) to exact on-disk folder names under a shared base dir
(`…/AiAppDeployments/`, overridable via `HYDRA_REPO_BASE`). Operators extend
the registry beyond the built-ins via `~/.hydra/repos.json` (a JSON object
`{"<id>": "<abs-path>"}`) or the `HYDRA_EXTRA_REPOS` environment variable
(the same JSON-object shape as a string; env overrides file, malformed
entries are skipped fail-soft).
`resolve_repo_path()` layers three guards: allow-list lookup → base-escape
check (`candidate.is_relative_to(base)` defeats symlink traversal) → a real
local `git -C <path> rev-parse --show-toplevel` (10 s timeout, no network)
that must round-trip to the same path. CLI parsing helpers:
`parse_repo_arg` (single `--repo <id>` / `--repo=<id>`) and
`parse_repos_arg` (`--repos`/`--fleet <id,id,…>`, comma-list with
whitespace tolerance, dedup preserving first-occurrence order).

### Parallel fan-out (`hydra_core/fleet.py`)

`dispatch_fleet()` is a bounded-concurrency `ThreadPoolExecutor` fan-out
over `execute_squad`. Invariants:

- **Distinct-repo guard** — two tasks sharing a `target_repo_id` (including
  two both `None`) would collide on the per-project `.harness/.lock`;
  duplicates are rejected *before* fan-out.
- **mcp-only eligibility** — only `entrypoint="mcp"` packs are fleet-eligible.
  Non-mcp packs race on `state.error_counters` or ignore `target_repo_id`,
  so they stay on the sequential path.
- **No shared-state mutation in workers** — each worker gets a *fresh*
  `Dispatcher` from `dispatcher_factory()` (own asyncio loop, no shared
  `run_until_complete()` races) and a per-call collector list; the main
  thread merges `open_pp_runs` and the per-task `ToolUsageTracker` slots
  after the join.
- **Per-repo budget isolation** — each repo's run is scoped to its own
  `.harness` budget; one repo overrunning does not charge another.
- **Deterministic ordering** — results are collected via `as_completed`
  (so cancellation fires on the first surfaced result regardless of submit
  order) but stored by **input index**, so `results[i]` always corresponds
  to `tasks[i]`.
- **Cancellation tokens** — an optional `cancel_event` (read-only to
  workers; set only by the main-thread collection loop) plus a
  `should_cancel(result)` predicate. On trigger, `cancel_event` is set and
  `future.cancel()` is called on every not-yet-started future, whose slot is
  filled with `status="cancelled"`. In-flight workers past their entry-check
  complete naturally — threads cannot be force-killed.
- **Failure isolation** — one worker's exception yields a
  `SquadResult(status="failed")` for that slot only; it never crashes the
  fleet or cancels siblings.

Concurrency is clamped to `[1, FLEET_MAX_CAP=8]` (default 4 via
`state.fleet_max_concurrency`). Campaign wiring chains fleet dispatches
across phases with deterministic multi-repo synthesis.

### Operator-capability tokens (`hydra_core/auth/capability.py`)

WS-AUTH mints HMAC-SHA256 operator-capability tokens that gate HITL
resume and cross-system writes. Format is byte-identical to Xenia's signer
so one token verifies in both systems on a shared key:

```
canonical = json.dumps({all fields except "sig"}, sort_keys=True,
                        separators=(",",":"), ensure_ascii=True)
sig.value = base64url-nopad( HMAC-SHA256(HYDRA_OPERATOR_KEY, canonical) )
```

- **Mint** — `mint_capability(payload)` requires `v, actor_id, actor_kind,
  capability`; auto-generates a `jti` nonce and enforces strict expiry (`exp`
  must be an exact `int`; default TTL 900 s). `mint_for_approval()` /
  `apply_approval(state, operator)` derive the capability + `resource_id`
  from the pending HITL gate and stash the token on
  `state.operator_capability`. The seam is invoked by `cli.py`
  `_cmd_resume_locked` on approve and by the `hydra-hitl-gate` agent.
- **Inject** — the minted token rides on the resume / dispatch path to the
  consuming system.
- **Verify** — `verify_capability` (lower-level) and
  `verify_operator_capability` (strict: `v==1`, `actor_kind=="human"`,
  non-sentinel `actor_id`, required `workflow_id`/`resource_id` binding for
  replay-prevention). Both **fail closed** on every error path including
  degraded tokens, expiry (`now >= exp`), and signature mismatch
  (constant-time compare), and never raise for any input shape.
- **Degraded mode** — when `HYDRA_OPERATOR_KEY` is unset the token is still
  produced with `sig.value=None, degraded=True` (instrument-first posture);
  the approval is not blocked on Hydra's side, but consumers that call the
  verifiers (TheEights and Xenia enforce them server-side on governance /
  ticket writes) reject degraded tokens. The CLI logs a warning.
- **RA-9 — WS-AUTH doctor probe**: `hydra doctor` checks whether
  `HYDRA_OPERATOR_KEY` is provisioned (process env or any backend spec's `env`
  block in `~/.hydra/backends.json`). An unprovisioned key means
  `xenia send_response` and `execute_approved` reject all tokens fail-closed.
  The probe is informational only — missing key is a WARN, never a FAIL.

### 8b. Scoped smoke command (RA-11)

The smoke command is resolved by `squad_node._detect_smoke_command`. Resolution
precedence (highest → lowest):

1. **Worktree-local override** — `<worktree>/.harness/smoke_cmd.json`
   (`{"cmd": ["non-empty", "list", "of", "strings"]}`).
2. **Main-repo override** (RA-11) — when `project_path` is a git linked
   worktree, `_resolve_worktree_main_root` locates the main checkout's
   `.harness/smoke_cmd.json`. This handles attended finalise runs where the
   worktree's `.harness/` directory is gitignored and therefore empty.
3. **Heuristic auto-detection** — `package.json` test/build scripts, Python
   pytest (`sys.executable -m pytest -q`), Go (`go build ./...`), Cargo.

Smoke timeout is controlled by `HYDRA_SMOKE_TIMEOUT_S` (default 600 s, fail-soft
parse). Full smoke output is persisted to
`<project>/.harness/smoke/<stage_id>-<ts>.log` for post-mortem access.

## 8b. Consult tier (W4.1, Hydra#99)

A consult is a governed shortcut for a single-head, read-only question. Hydra
(`hydra_core/consult.py`) is authoritative for consult state and charging; the
Claude Code host only spawns the one agent that `open` names.

**Lifecycle.** `open` resolves the squad head, redacts the question and records
an entry. It returns one of two shapes. Success is `{ok, escalate: false,
consult_id, agent_type, prompt, ticket}`; the host spawns `agent_type` with
`prompt`. Escalation at open (the head is an engineer or judge agent) is
`{ok, escalate: true, consult_id, escalation}` and has no `agent_type` or
`prompt`; no agent is spawned and `close` is refused (`escalated_at_open`).
`close` takes the answer, `cost_usd`, tokens, any `emitted_envelopes` and
`tools_used`, and returns either `status: closed` or `status: escalated`.

**State and locking.** All state is one file, `.hydra/consults/state.json`
(`entries`, `spent_usd`, `charged_keys`, `close_results`). Every
read-modify-write holds an exclusive kernel byte-range lock on the first byte of
`.hydra/consults/state.lock` (`msvcrt.locking` on Windows, `fcntl.flock` on
POSIX) for the whole transaction. The kernel releases the lock when its holder
dies, so no owner bookkeeping or stale-lock handling exists. `flock` is only
reliable on a local filesystem; network filesystems are unsupported. Budget
checks run inside that transaction against `spent_usd`, the consult tier's own
ledger. Envelope validation happens before the commit. Trace lines are written
after the commit, under the same lock (`_with_lock`), and deduplicated by
`event_id`, so exactly one line exists per event.

**Files.** Each consult owns `.hydra/consults/<id>/`: `question.md`,
content-addressed `answer-<sha16>.md` (MemoryRef key
`consult:<id>:answer:<sha16>`), `ticket.json` and `trace.jsonl`. The derived
open files are written before the state commit; the trace converges on `list`
and `close`. Files are published by a create-only hard link of a fully written
temp file; if hard links are unsupported the helper raises `OSError` and has no
fallback, so partial bytes are never exposed. Differing bytes at an existing
path are refused.

**Charging.** `close` charges exactly once under the key
`consult-charge:<consult_id>`, recorded in `charged_keys` in the same commit as
the new `spent_usd`. A crash before the commit leaves nothing charged and a retry
completes it; a retry after the commit, even with different arguments, returns
the original pinned result from `close_results`.

**Triggers.** Six codes escalate, in precedence order:
`engineer_or_judge_agent`, `write_attempt`, `venom_tool`,
`second_squad_or_unscoped_tool`, `emitted_envelopes`, `spend_over_threshold`.
The first in that order is the reported trigger; all fired codes are listed.
Spend triggers when `cost_usd` exceeds `HYDRA_CONSULT_MAX_USD` (default 0.50) or
the consult budget would be exceeded.

**Tool scope.** A tool is in scope only when it is RBAC-authorized for the squad
AND classified read-only by `hydra_core/consult_scope.py`. Name hints never
authorize; anything unknown, ambiguous or unclassified fails closed.

**Escalation.** The escalation object carries the trigger, reason, a `goal`,
a `question_ref`, a `plan` command (`python -m hydra_core.cli plan --squad ...`,
never executed by the consult) and a suggested `/hydra:run` line. The operator
decides whether to launch it.

**Rule 3.** No raw blob crosses a boundary: the redacted answer is stored and
returned as a MemoryRef, and a second squad escalates instead of being consulted.

**Hooks (W4.2, Hydra#100).** `plugins/hydra/hooks/hydra_hook.py` opens and
closes consults at the Agent tool. The Agent `pre` and the `scope` (`.*`)
entries in `plugins/hydra/hooks/hooks.json` carry `onFailure: block`. An internal
error on the consult path denies (`consult_pre_internal_error`,
`consult_scope_internal_error`); the hook's top-level handler exits 0, so
`onFailure` does not cover an error that reaches it. For an unticketed eligible
head spawn, `pre` runs `hydra consult open --agent-type <type> --spawn-id
<tool_use_id> --question "@<prompt-file>"`, which first adopts a single unbound,
unexpired consult of the same type and otherwise opens one, then returns
`permissionDecision: allow` with an `updatedInput` (the consult's prompt, run in
foreground). `post` closes the consult bound to the spawn, priced from model and
token usage (`cost_source` `priced` or `usage_unpriced`), or with
`--usage-missing` (`usage_unavailable`). `scope` denies every non-read-only tool
in a consult agent and records the attempt with `consult attempt` into the
consult's state entry; only when that CLI call fails, or the attribution deadline
is reached, does it fall back to appending a line to
`.hydra/consults/<id>/hook_attempts.jsonl`. At close the engine merges both
sources, and an unreadable fallback line escalates as `write_attempt`. Every deny
is a `permissionDecision: deny`: unticketed engineer, judge and plan-author
(`ungoverned_spawn`), `missing_tool_use_id`, escalation, CLI failure
(`hydra_core_unavailable` when none of `HYDRA_REPO`, `CLAUDE_PROJECT_DIR` or the
hook's own location finds `hydra_core`), a refusal from open other than
`not_a_consult_head`, `agent_type_ambiguous`, `adoption_ambiguous`,
`consult_identity_missing`, `consult_ambiguous`, `consult_write_attempt` and
`stale_bound_consult`. A malformed state file (`consult_state_unreadable`, or
`consult_scope_internal_error` when it is not valid JSON) denies every tool,
read-only ones included, in every subagent. TTL (`HYDRA_CONSULT_TTL_S`, default
1800s) expires only unbound consults (`expired` in `list`); a bound consult stays
enforced until closed, and once older than the TTL it is stale: the next
`--agent-type` open for that type refuses with `stale_bound_consult`, cleared by
`hydra consult close <id> --answer "Abandoned consult; no answer available"
--usage-missing --usage-reason abandoned`.

**Non-goal.** No automatic escalation launch: an escalation is shown to the
operator and no escalation workflow is launched automatically.

## 9. Failure modes and recovery

| Failure | Detection | Recovery |
|---|---|---|
| Squad subprocess / MCP server crashes | `squad_node.execute_squad` catches, increments `error_counters[node]` | Retry up to 2x; on 3rd consecutive failure the circuit breaker disables the node and surfaces the workflow. |
| Schema validation fails at squad boundary | `schema-validate` hook on the dispatch edge | Task -> `failed`. Synthesizer reports it; user can patch the envelope and `/hydra:resume`. |
| Budget exceeded mid-workflow | `should_block_for_budget` | Pending tasks pause, HITL request raised. `/hydra:approve` may grant a budget bump. |
| Loop ceiling tripped | `state.is_looping()` checked at `postcheck` | Workflow -> `surfaced`. Trace tells the human where it spun. |
| LangGraph absent | Importerror during `build_supervisor` | Falls back to `_PurePythonRunner` (same state contract, no checkpointing). `hydra doctor` warns. |
| Claude Code session killed mid-run | LangGraph checkpoint exists at `~/.hydra/checkpoints.db` | `/hydra:resume <workflow_id>` re-enters at the last persisted node. |
| Deterministic replay needed (audit) | JSONL trace contains every envelope + tool call hash | `/hydra:replay <workflow_id>` reconstructs prompts, model ids, artifact hashes. |

`/hydra:status` surfaces the count of `surfaced` workflows at
SessionStart so they don't get lost.

## 10. Instrumenting a new squad's hot path

When you add or activate a squad, instrument its execution as follows:

1. **Trace.** In your squad node adapter, call
   `telemetry.emit(project, workflow_id, event, payload)` at entry, on
   each tool call, and on result. Use the existing event names
   (`node_start`, `tool_call`, `node_end`, `node_error`) so the JSONL
   trace stays uniform.
2. **Cost.** After every billable model call, call
   `governance.record_cost(state, usd, tokens)`. This drives downgrade
   and HITL.
3. **Episodic memory.** Persist every outbound envelope and every
   non-trivial tool result with `memory.append_episodic(workflow_id,
   task_id, payload)` and return the resulting handle in
   `state.episodic_refs`.
4. **Redaction.** Wrap any text crossing a squad boundary in
   `governance.redact_for_squad_boundary(text)`. Redaction is
   unconditional; there is no opt-out parameter.
5. **Circuit breaker.** When you catch and swallow an exception from a
   downstream tool, increment `state.error_counters[node]` before
   continuing — otherwise the breaker can't see consecutive failures.
6. **Gates.** Honor the `gates:` block from `squad.yaml`. If a gate has
   `hitl_required: true` and its `when:` condition evaluates true, set
   `state.requires_human_approval = True` and populate `pending_hitl`.

Following these six steps means the squad participates correctly in
budget, retry, audit, and replay without any change to `hydra_core`.

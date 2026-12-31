# Hydra Changelog

All notable changes to Hydra's runtime (`hydra_core/`), squad registry, and
Claude Code plugin surface land here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) at the `hydra_core`
public-API boundary.

## [Unreleased]

### Added - one-command install (plugin 0.2.0)

- Hydra#273: the plugin now ships the gateway in `plugins/hydra/.mcp.json` (`scripts/gateway_launch.py` finds the checkout through `HYDRA_ROOT` or `AIAPP_BASE`; no credential is in the plugin). Gateway tools installed this way are named `mcp__plugin_hydra_hydra_gateway__*`. `plugin.json` depends on `agentsmith`, `pp`, `xenia`, `rlm-gaming`, `executive-suite` and `marketbliss`, and the `hydra-local` marketplace pins each pack to its release tag. `rlm-creative` and `senate` are listed but are not dependencies: their v1.0.0 `plugin.json` does not load on Claude Code 2.1.358. `hydra doctor` warns when the gateway is also registered by hand and says how to remove that copy. It also warns about the packs the plugin does not install (lebobo88/RLM-Creative#25, lebobo88/Senate#17) and an unbuilt `pp` daemon (lebobo88/pair-programmer#119). A set `HYDRA_ROOT` with no gateway fails the launcher; it does not fall back to another checkout. See [`docs/MCP_SETUP.md`](docs/MCP_SETUP.md).

### Changed - cockpit live launches go through the engine's launch gate

- Hydra#104: the web cockpit's `POST /api/launch` no longer spawns `python -m hydra_core.cli run --live`; live launches call `hydra.workflow.launch`. It answers **202** `{workflow_id, pid, log}` (the engine's log path), **409** `{refused:true, workflow_id, error, reason, detail, remediation}` when nothing started, or **504** `{refused:false, outcome_unknown:true, workflow_id, error, detail}` when the engine may be running it; a launch is never auto-retried. **A normal operator session without `HYDRA_ALLOW_DETACHED=1` now gets a refusal, by design.** Dry-run stays a local, ungated spawn that dispatches nothing. After a 202 the UI shows "Launching…" until the stream reports `launch_outcome` `running`, or "Launch refused: plan required" with `pending_hitl.next_action` verbatim for a `plan_required` park, which is never offered for approval.

### Changed - attended finalize judges each squad and never passes a pending gate

- Hydra#103: `hydra finalize` (`hydra.workflow.finalize`) now runs the per-squad judge (`judge_per_squad`) over attended results before synthesis. A HITL-severity `fail`, or a substantive `revise`, opens a `policy_breach` gate; approving it (with no option or `approve_override`; any other option overrides nothing) overrides exactly the verdicts it covers. The graph tail is driven by one bounded loop, `drive_tail`. **Finalize returns any pending HITL gate** (`status: "pending_hitl"`, no record id persisted), including a `postcheck` `constitution_breach` gate that it previously finalized over, and it no longer clears a gate filed by another node. Resolve with `/hydra:approve` or `/hydra:resume`, then finalize again. A tail that stops short of END returns `status: "tail_incomplete"` (exit 1) and can be re-run. Gates filed before `verdict_ids` existed are still honored when approved: each covers only the one failure it named, and nothing at all when the gate's own `created_at` or a same-rubric failure's age cannot be read. A `fail` whose rubric is missing, malformed or unknown to the registry gates. A judge gate that covers no usable verdict offers only `reject`. The engine records its own skeleton verdicts in `HydraState.skeleton_verdict_ids`, so a verdict payload cannot suppress a `revise` gate by claiming to be a skeleton.

### Changed - detached runs require an approved plan

- Hydra#102: `hydra run --live` (`hydra.workflow.launch`) no longer forces plan rigor to `trivial`. A detached, non-trivial run without an approved or bypassed plan now parks with a `plan_required` HITL (`gate_node` `planner`, options `abort`) and dispatches nothing. **Every `--repos` fleet run (2 or more repos) triages `major` (`hydra_core/plan_triage.py`), so fleet runs now need an attended plan first.** `--no-checkpoint` and `hydra replay` still force trivial, and `HYDRA_PLAN_PHASE=0` still turns the plan phase off. To unpark: abort with `/hydra:resume <wf> --reject`, plan the goal attended (`/hydra:run`) up to `plan_gate` and do not approve it there, then approve and execute it detached with `hydra resume <planned_wf> --action approve --live` (`HYDRA_ALLOW_DETACHED=1`).

### Changed - Claude pricing and default models

- Hydra#240: the Claude rows in `hydra_core/pricing.py` now carry Anthropic's published rates (vendor pricing page, checked 2026-12-22), and `claude-opus-5-6`, `claude-opus-5-5`, `claude-sonnet-5-6` and `claude-sonnet-5-5` are added. Estimated costs change: for example `claude-opus-5` drops from $15/$75 to $5/$25 per Mtok and `claude-fable-5-1` rises from $3/$15 to $10/$50. `get_rate` prices an id ending in `[1m]` as its base id when there is no exact match. The default headless generation model is now `claude-opus-5-6` and the same-vendor judge model is `claude-sonnet-5-6`; `HYDRA_CLAUDE_MODEL` and an explicit `model` argument still win.

### Added

- W4.2 (Hydra#100): consult hooks. The Agent hook (`plugins/hydra/hooks/hydra_hook.py`) now opens a consult automatically for an unticketed eligible head spawn (adopting a single unbound, unexpired manual consult of the same type first) and closes it at PostToolUse with priced cost (`cost_source` `priced`, `usage_unpriced`, `usage_unavailable`). New CLI surface (verb and flag names, not complete commands): `--agent-type` and `--spawn-id` on `consult open`; the `consult attempt` verb; `--model`, `--cache-write-tokens`, `--cache-read-tokens`, `--usage-missing` and `--usage-reason` on `consult close`. Denies unticketed engineer/judge/plan-author, `missing_tool_use_id`, escalation, CLI failure, ambiguity (`agent_type_ambiguous`, `adoption_ambiguous`, `consult_ambiguous`), `consult_identity_missing`, `stale_bound_consult` and any non-read-only tool inside a consult agent; a malformed state file denies every tool in every subagent; attempts are recorded via `consult attempt`, with `hook_attempts.jsonl` as the fallback when that call fails or the attribution deadline is reached; `HYDRA_CONSULT_TTL_S` (default 1800s) expires only unbound consults. Automatic escalation launch remains out of scope.

- W4.1 (Hydra#99): governed consult tier for single-head, read-only questions. `hydra consult open|close|list` and the `hydra.consult.*` MCP verbs (`hydra_core/consult.py`, `hydra_core/consult_scope.py`) keep one lock-guarded state file (`.hydra/consults/state.json`), charge each consult exactly once under `consult-charge:<consult_id>`, trace every event once, and escalate to a normal workflow (a non-executed `plan` command plus a suggested `/hydra:run` goal) on a write, spend over `HYDRA_CONSULT_MAX_USD`, second squad, emitted envelope, venom-class tool, or engineer/judge agent. Registers the `CONSULT_NOTE` envelope type (15 registered types). Adds `plugins/hydra/skills/consult/SKILL.md`. Hooks and automatic escalation launch are out of scope (W4.2, #100).

- W3.5 (Hydra#98): attended engineering verbs route through the gateway loopback broker via the new `BrokerDispatcher` (`hydra_core/broker_dispatcher.py`) when a broker is advertised, so `step`/`submit`/`finalize` share one pooled pp_harness session. `absent` falls back to stdio per call and logs `dispatch.broker_fallback`; `auth_failed` and `indeterminate` raise `BrokerDispatchError` with no fallback or retry. `HYDRA_ATTENDED_BROKER=0` forces stdio. Adds a `live_daemon` test, `tests/test_broker_dispatcher_live.py`.

### Fixed

- Hydra#246: the test suite no longer starts real vendor CLIs. `tests/test_dispatch_defer_nonmcp.py` was starting billed `claude -p --permission-mode acceptEdits` sessions against the operator's main checkout; it now supplies its own fake generator. A new guard (`hydra_core/vendor_guard.py`, armed by `HYDRA_TEST_NO_DAEMONS=1`) refuses to start `claude`, `codex` or `agy`, including through `bash -lc`, `cmd /k`, PowerShell `-c` and similar shell forms, and fails the test even when the caller swallows the error. It also reads a positional `powershell` command. Python child processes are covered through `hydra_core` or a tests-only `sitecustomize.py`; a child in which that install fails now fails the run. A second layer does not depend on how a child is launched: each session writes refusing `claude`, `codex` and `agy` stand-ins (shell scripts, plus `.cmd` and `.exe` on Windows, the `.exe` built with pip's own launcher) and puts them first on the suite's `PATH`, so a bare-name `["claude", ...]` start is refused and recorded. On Windows the directories holding the real ones are dropped from `PATH`, and the run does not start if the `.exe` stand-ins cannot be built (`python -m ensurepip`) or if a real `.exe` would still be found first. Stand-ins stay under `.tmp-pytest/vendor-cli/` after the session, so a surviving process is still refused; later sessions remove those older than a day. So `shutil.which` of these names now always succeeds under tests, and a leaking test is caught on machines without the CLIs. Windows also searches a program's own directory and the working directory before `PATH`: the suite sets `NoDefaultCurrentDirectoryInExePath=1` (honoured by `CreateProcess`, cmd and node, not by `Start-Process`), the in-process guard refuses a program that sits beside a real `claude`, `codex` or `agy` `.exe`/`.com`, and a process watcher (`tests/_vendor_guard_watcher.py`) puts pytest in a job object and terminates any descendant with one of those image names that is not a stand-in. The watcher is a backstop that acts just after a process is created, so a real CLI may run briefly; a session that cannot set it up does not start, and a failed job listing call fails the run, and processes that are exiting when the job is listed are skipped. Its job has no limits, so nothing under pytest can leave it: `CREATE_BREAKAWAY_FROM_JOB` is denied there and `popen_detached` retries without it, and a surrounding job that children could otherwise have left now keeps them too. Processes started for a caller by a service (WMI, the task scheduler, COM, elevation) are not descendants and are not watched. An npm-installed CLI runs as `node .../codex.js`, so the in-process guard and the watcher also check the script argument of node, bun, deno and python against the `@anthropic-ai/claude-code` and `@openai/codex` packages and script files named `claude`, `codex` or `agy`; other text on the command line is ignored. Image and script checks still miss a renamed copy, or a CLI hosted in a way they cannot recognise. `Start-Process` still searches the working directory, so with a replaced `PATH` only the watcher stops it. A running session's directory is now locked and never pruned. All layers report to a per-session log; the stand-ins have its path written into them and do not depend on the environment. `@pytest.mark.live_daemon` is the only opt-out: it gets the original `PATH` back and the watcher spares the processes that test starts; no path is exempt. Remaining limits are listed in the `vendor_guard` docstring.

- Hydra#230: attended runs now honor the branch and commit a goal names. The planner (`plan-author`) sets `target_branch` and `base_sha` on every engineering DEV_TASK step when the goal names a branch or commit (the same pair is valid on every step because the base only has to be an ancestor of the landing branch). A step refuses with `wrong_base` (`wrong_branch`, `detached_head`, `base_not_ancestor`, `base_sha_unknown`, `worktree_unavailable`), and a stage whose landing branch moved ends `surfaced` with `landing_branch_changed`, preserving the worktree and attended branch (land them by merging the preserved branch through a new workflow). Operator continuation paths are in `plugins/hydra/skills/run/SKILL.md`.

- Hydra#226: dispatch-ticket lookups no longer scan every workflow directory. Every published ticket is mirrored into a live index, `<project>/.hydra/_tickets/<ticket_id[:32]>.json`, and both readers (the hook's `resolve_ticket` and `gateway_identity` resolution) read ONLY `.hydra/_tickets/*.json`. Selection, expiry, type-mismatch, ambiguity and every reason string are unchanged. **Transition:** a ticket that exists only in the old per-workflow location (`.hydra/<workflow>/attended/tickets/`, written before this change) is no longer found; this is acceptable because tickets are short-lived. Expired index entries are pruned after a grace period set by `HYDRA_TICKET_INDEX_GRACE_S` (default `86400`; valid range `3600`-`2592000`; any invalid or out-of-range value falls back to the default).

- Attended worktrees now mirror gitignored squad-pack links (`squads/marketing-*`), so pack-dependent tests pass in engine worktrees (Hydra#119).

### Changed — the plan phase now ships ON by default

`HYDRA_PLAN_PHASE` flips from default-off to default-on: unset, empty, or any
value other than the literal string `"0"` means on. `"0"` is the one
documented disable spelling (the kill switch), chosen deliberately over an
unset-means-off convention so that forgetting to set the variable cannot
silently regress an operator (or a stale CI job) back to the legacy
sight-unseen precedence below — the safe direction requires an explicit,
positive act to opt out, not to opt in.

**This re-activates the §6 stand-down as the live default, not merely as an
opt-in feature**: a high-risk workflow (a P0/P1 task, or any squad declaring a
`hitl_required` gate) with non-trivial `plan_rigor` now reaches `plan_gate`
(`reason="plan_approval"`) instead of the old sight-unseen `approval` gate
(`reason="high_risk"`/`"acceptance_criteria"`) *by default*, everywhere. The
old precedence is preserved byte-for-byte only for `trivial` rigor, for
checkpoints predating the feature, and for any workflow that explicitly opts
out with `HYDRA_PLAN_PHASE=0` — see
`tests/test_ws9_tier_acceptance.py`'s frozen-precedence tests (opted out) and
`TestSection6PlanGateStandDownPositive` (the new default proven positively).

**Hostless-path guard, fixed as a prerequisite of this flip, not a
follow-up**: `hydra replay` (`_cmd_replay`) builds a fresh `workflow_id` and
drives it through `node_intake` → `node_planner` with no attended host on the
other end (it exists specifically to run as a detached Cockpit subprocess,
live or not) — without `force_trivial_plan_rigor=True` at its
`build_supervisor(...)` call, replaying any non-trivial-rigor workflow would
seed a real planning task, defer it to a host that will never come, and park
the replay at `phase="planning"` forever. This is now guarded and proven with
a paired mutation test (`tests/test_replay_hostless_plan_phase.py`).
`force_trivial_plan_rigor` remains an explicit **opt-in** signal, not an
opt-out from a declared "has a host" flag — any future hostless caller of
`build_supervisor` that forgets to set it will deadlock silently at
`phase="planning"` rather than fail loudly. That asymmetry is a known sharp
edge in the current shape of the guard (recorded here and in
`ARCHITECTURE.md` §2a); restructuring it to fail-closed instead of fail-open
was judged out of scope for this commit.

### Added — the plan phase, behind `HYDRA_PLAN_PHASE` (default OFF, now ON — see above)

Hydra could route, govern, budget, judge and replay, but it had no plan. It had
a task list: `node_planner` synthesised one task per selected squad whose
description was the operator's goal verbatim, and the approval gate asked the
operator to bless a squad list they could not see. The plan phase gives that
decision an artifact.

A `PLAN` envelope with typed, acyclic, per-step decomposition; a `planning`
squad pack whose three heads author, critique and scribe it; a barrier that
holds every other task until the plan resolves; a cross-vendor judged
`plan_gate` where the operator approves, rejects, or requests a revision
against the rendered plan; and the plan itself written to `docs/plans/` as a
tracked artifact so `git diff` is the review surface.

Everything above ships active by default now (see "the plan phase now ships ON
by default" above) and is inert only when the flag is explicitly disabled with
`HYDRA_PLAN_PHASE=0`. The flag gates *writers* of `plan_status` and never
readers — turning it off mid-flight therefore cannot release a barrier over
unplanned work.

### Changed — the pre-dispatch approval gate stands down when a plan is coming

**This is a declared behaviour change, not a no-op, and it is recorded here
rather than left to be discovered.**

`_task_is_high_risk` inspects every task in the workflow, so a P0/P1 task — or
any squad declaring a `hitl_required` gate — used to raise the one-line,
sight-unseen `approval` gate *before* any plan existed, on exactly the
high-risk workflows that most need one. Leaving it in place would have
double-gated the same decision and trained operators to rubber-stamp the first
of two prompts.

When the plan phase is active and rigor is not `trivial`, the `high_risk`
driver stands down and `plan_gate` becomes the single, *informed* approval.
`budget_exhausted` is deliberately excluded from the stand-down — an
over-budget workflow still stops at `approval` with `reason="over_budget"`,
because budget is not a risk signal that a plan can inform.

The previous precedence is preserved byte-for-byte for `trivial` rigor, for
checkpoints predating the feature, and for any workflow that explicitly
disables the flag with `HYDRA_PLAN_PHASE=0` — it is no longer every existing
workflow by default (see "the plan phase now ships ON by default" above).

### Changed — `hydra run`'s default result can now park at `phase="planning"`, and says so explicitly

A cross-vendor judge flagged the default `hydra run` (no `--live`, no
`--no-checkpoint`) as an unguarded hostless deadlock, same shape as the
replay bug above. That finding was refuted: this path checkpoints (compiled
LangGraph graph, `thread_id=str(workflow_id)`), so a non-terminal `phase` is
resumable via `hydra step <workflow_id>` — it is this repo's mandated
attended flow (`run` → `step` → `submit-host-result`), not a hostless one,
and `_cmd_replay`'s throwaway `replay_wf` (no command ever targets it) is
what made replay a genuine deadlock and this is not.

The refutation surfaced a real, smaller gap: before this flip, `hydra run` on
a typical goal usually completed in one call; now a non-trivial goal commonly
parks at `phase="planning"` awaiting the attended planning cursor, and the
JSON result gave no explicit signal of that — a caller had to infer "parked
vs. done" from `phase` alone. `_cmd_run`'s printed result now carries
`"parked": true/false` and an explicit `"next_action"` naming the exact
command to continue (`hydra step <workflow_id>`, or `hydra resume
<workflow_id> --action ...` when a real `pending_hitl` gate is pending
instead). Proven end-to-end, not merely asserted, by
`tests/test_run_park_resumability.py::test_default_run_parks_resumably_and_step_picks_it_up`
— it drives `hydra step` against the exact `workflow_id` `hydra run` printed
and confirms it genuinely resumes the parked planning task.

### Changed — `hydra replay` refuses a workflow that raised a plan, rather than reproducing something else

A cross-vendor judge finding (HIGH): `hydra replay` reconstructs a source
workflow's `root_goal`, `selected_squads`, repo-targeting, and budget only —
it never carries forward the approved `PLAN` envelope or the `PlanStep` tasks
materialised from it. Replaying a workflow that had actually raised a plan
would therefore silently regenerate a different, legacy generic task set and
skip the planning leg entirely — replay's contract is deterministic
re-execution, and that divergence would have been invisible.

`hydra replay` now refuses loudly instead
(`status="replay_refused_planned_workflow"`) whenever the source checkpoint's
`plan_status` is anything other than `"none"`/absent — chosen because it is
the one field `node_planner`/`node_plan_judge`/`node_plan_gate` advance
together through the entire lifecycle (`authoring` → `drafted` → `judged` →
`approved`, or → `rejected`), so it already implies a plan was raised at
every stage without needing a second signal. A trivial-rigor source workflow
(`plan_status` stayed `"none"`) replays exactly as before. Carrying the plan
itself through replay is deferred as future work, not attempted in this
commit. See `tests/test_replay_hostless_plan_phase.py` (refusal parametrised
over every `plan_status` lifecycle value, plus the unchanged-trivial
counterpart and the paired mutation proof).

### Added — `policy_override` is now actually emitted

`--force-dispatch` has been documented in two runbooks as logging a
`policy_override` event, with the operator owning the risk. The engine emitted
nothing, anywhere. Force-dispatching past *any* gate — budget, high-risk,
constitution — left no trace. It now emits for every force-dispatch, and the
emit is not contingent on any side effect succeeding.

### Added — Hydra's own register (plugin 0.1.7)

- New primary agents `plugins/hydra/agents/hydra.md` (cathedral register) and
  `plugins/hydra/agents/hydra-plaza.md` (plaza register) give Hydra an
  operator-configurable voice grounded in the manifesto's gestalt/register
  distinction, instead of relying solely on `CLAUDE.md` plus hook
  re-injection. `plugins/hydra/settings.json` (`{"agent": "hydra:hydra"}`)
  makes `hydra:hydra` the default primary agent; operators can switch to the
  stripped-voice `hydra:hydra-plaza` register with `claude --agent
  hydra:hydra-plaza`. Both agents defer to `AGENTS.md`/`CLAUDE.md`/
  `.claude/rules/*` for the governing contract and add voice only — no
  duplicated Hard Rules, no routing table, no `/pp:*` references.

### Changed — canonical plugin namespace (plugin 0.1.6)

- Moved Hydra agents, skills, and portable hooks into `plugins/hydra/`.
  Operator surfaces now resolve consistently as `/hydra:<verb>` and portable
  hooks have a single plugin owner, avoiding duplicate project-local discovery.

### Changed — Claude Code-native host surface (plugin 0.1.5)

Hydra now uses current Claude Code-native configuration surfaces wherever they
directly mirror existing host behavior, while keeping the Python supervisor and
all governance authority unchanged.

- **Plugin metadata and release hygiene** — plugin manifest now carries author
  metadata and version `0.1.5`; strict Claude Code manifest validation is part
  of regression coverage.
- **Native host interfaces** — project-scoped rules, skills, hooks, current
  `sonnet` model aliases, and structured agent authority/evidence contracts
  make the Claude Code surface explicit without replacing Hydra state,
  gateway/RBAC, HITL, telemetry, replay, or typed envelopes/`MemoryRef`.
- **Operator commands** — `/hydra:status`, `/hydra:approve`, and
  `/hydra:resume` are documented as thin Claude Code interfaces over the
  authoritative Hydra CLI/control-plane resume path; they never mutate
  checkpoints or HITL state directly.
- **Plugin activation** — source-repository project hooks and the installed
  plugin are documented as separate activation contexts, preventing duplicate
  lifecycle hooks. The installed plugin remains for consumer projects; MCP
  gateway registration remains machine-local under the existing setup contract.
- **Engineering isolation** — the pair-programmer stage worktree returned by
  Hydra remains authoritative; Claude Code native worktree isolation is not a
  substitute.

### Tests

- Added `tests/test_claude_native_configuration.py` to pin the native host
  surface, plugin agent-path integrity, activation boundary, and preservation
  of Hydra governance ownership.

### Added — Senate: the legal-compliance squad goes active (the Curia Crown)

The `legal-compliance` stub is promoted to an active `claude-skill` squad
backed by the external [Senate](https://github.com/lebobo88/Senate) pack —
12 jurists (9 Curia heads + 3 consilium) deliberating under the Law of
Citations (majority rules; Papinian breaks ties; dissents preserved
verbatim), bound by the Twelve Tables constitution, halting at the Tribune's
Veto (HITL). Fulfils the constellation roadmap item "Promote one stub squad
(legal-compliance) to active" (docs/constellation/exec-memos/cto.md).

- **`squads/legal-compliance/squad.yaml`** — stub → active: full 12-agent
  roster with mythic aliases, consilium `parent:` links, HITL triggers
  (Angerona/Tribonian/Janus), six gates (citation-integrity@1 +
  aba-512-ethics@1 always-on), `invoke.command_hint: /senate`. `best_of_n: 0`
  until the judge plane grows a legal best-of-N branch.
- **`squads/legal-compliance/heads.yaml`** — Curia cathedral overlay.
- **`hydra_core/heads.py`** — fourth crown: `Crown` literal gains `"curia"`,
  12 built-in jurist aliases, `crown_label_for_squad("legal-compliance") ==
  "the Curia Crown"`.
- **`hydra_core/squad_node.py`** — `_via_claude_skill` generalized via a
  `_SKILL_PACK_SHIMS` registry (garland→rlm_creative, legal-compliance→
  senate); RLM remains the fallback for unknown claude-skill squads.
- **`hydra_core/router.py`** — legal fingerprints extended with operational
  vocabulary (dpia, redline, indemnification, export controls, sanctions, …)
  and mythic routing keys (senate, curia, papinian, ulpian, cicero, …).
- **`hydra_core/judge/registry.py`** — five real `curia`-kind rubrics
  (citation-integrity@1, aba-512-ethics@1, gdpr-art-25-privacy-by-design@1,
  eu-ai-act-classification@1, open-source-license-compatibility@1) mirroring
  the Senate pack's rubric files.
- **`hydra_core/judge/router.py`** — legal-compliance boundary now binds the
  always-on pair unconditionally plus `_LEGAL_TOPIC_RUBRICS` content matches.
- **`mcp_servers/senate/`** — pack shim (`senate.roster.list`,
  `senate.agent.get`, `senate.skill.*`, `senate.command.*`,
  `senate.output.*`, `senate.ping`; root override `HYDRA_SENATE_ROOT`).
- **Gateway + doctor wiring** — `gateway_templates.json` senate entry,
  `SENATE_ROOT` interpolation, `toolshed.py` `SENATE_TOOLS` static catalog,
  `cli.py doctor` senate.ping probe, `hooks.json` senate matchers.
- **`tests/test_senate_integration.py`** — 20 tests pinning the contract
  (loader, consilium parents, gates, router, cathedral overlay, judge
  routing, shim dispatch, no mythic-name collisions); `tests/test_heads.py`
  updated for the fourth crown.

### Added — Cross-vendor judge plane

Hydra now incorporates the pair-programmer "rubber-duck across vendors" pattern
as an orchestrator-wide judging layer. PP keeps owning engineering verdicts;
Hydra now judges every other squad's output (executive, creative, healthcare,
legal-compliance, sales-gtm, research-ds, customer-support) plus the
post-synthesis Cathedral artifact, reusing PP's `pp_codex` / `pp_gemini` MCP
critique servers as the vendor abstraction.

- **`hydra_core/judge/` package** with versioned rubrics (`@1` IDs, immutable
  bodies for replay determinism), tier router (`cross_vendor | same_vendor |
  skip` with content-aware regex escalation), dispatcher with PP's pragmatic-
  pass guard ported, Borda-count best-of-N, Reflexion ×1 retry, and YAML-backed
  policy loader.
- **`JudgeVerdict` envelope** registered in `SCHEMA_REGISTRY`; verdict's
  `rubric_id@N` pinned so past verdicts replay against the exact rubric body.
- **Supervisor lifecycle extended**: two new nodes — `judge_per_squad` after
  dispatch and `judge_synthesis` after synthesis. `interrupt_before` now
  includes `judge_synthesis` so LangGraph pauses for HITL when synthesis fails
  on a high-severity rubric.
- **Best-of-N at squad level** (`squads/<slug>/squad.yaml: best_of_n: N`):
  executive + creative opt in with `N=3`. Produces N candidates, judges each,
  Borda-ranks, archives losers under `kind: bon_losers` (TheEights Kan-cell
  convention).
- **Reflexion ×1 bridge**: a `revise` verdict triggers exactly one re-dispatch
  to the source squad with the critique embedded; capped by the existing
  governance loop ceiling.
- **HITL escalation**: a `fail` verdict on a HITL-severity rubric
  (`constitution-alignment@1`, `phi-redaction-completeness@1`,
  `financial-hardcoding@1`) surfaces the workflow with
  `pending_hitl.reason="policy_breach"`.
- **`MCPCritiqueClient`** calls `pp-codex` and `pp-gemini` MCP critique tools
  through the existing `MCPStdioDispatcher`. Response normalizer unwraps PP's
  `result.parsed` envelope and tolerates flat / aliased shapes.
- **10 versioned rubrics** in `hydra_core/judge/registry.py`:
  `constitution-alignment@1`, `synthesis-coherence@1`,
  `board-decision-quality@1`, `mna-due-diligence@1`, `scenario-rigor@1`,
  `financial-hardcoding@1`, `brand-consistency@1`, `audience-fit@1`,
  `phi-redaction-completeness@1`, `compliance-coverage@1`,
  `sales-gtm-rigor@1`, `research-rigor@1`, `support-deflection-quality@1`.
- **Telemetry**: `judge.invoked`, `judge.verdict`, `judge.skipped`,
  `judge.borda`, `judge.reflexion`, `judge.hitl_escalation`,
  `judge.bon_fallback`, `judge.bon_all_pending` events on the per-workflow
  trace.
- **`.mcp.json`**: `pp-codex` + `pp-gemini` server entries pointing at PP's
  daemon CLI subcommands `mcp-codex` / `mcp-gemini`.

### Added — TheEights attestation adapter

Hydra now calls the eights-daemon's audit-ledger MCP tools at the right
lifecycle points so a future eights-daemon deployment lights up Hydra's
attestation surface with zero further code changes. Until the daemon registers,
all calls no-op cleanly.

- **`hydra_core/eights/attestation.py`** — `EightsAttestor` wrapping
  `eights.constitution.attest`, `eights.hydra.envelope_record`,
  `eights.governance.ceiling_tick`, `eights.governance.budget_charge`,
  `eights.governance.hitl_request`, `eights.redaction.redact_for_squad`,
  `eights.prompt.get`. Best-effort: dispatcher failure / missing tool / missing
  daemon all return `None` without raising.
- **Supervisor wiring**: `constitution_attest` at intake (stamps
  `state.constitution_hash` + version + receipt); `envelope_record` after
  every envelope emit in dispatch and judge_synthesis; `ceiling_tick` once
  per intake; `hitl_request` on both per-squad and synthesis HITL escalation.

### Added — Caveat fixes from the live smoke

- **Host-pickup envelopes skip the judge plane.** When the dispatcher returns
  `host_pickup_required` (Claude Code subagent will fulfil out-of-band),
  the produced envelope is tagged `_host_pickup_pending` and
  `node_judge_per_squad` skips it. Prevents the judge from scoring
  placeholder DecisionRecords. Best-of-N also short-circuits when every
  candidate is pending — no point ranking placeholders.
- **`hydra run --no-checkpoint` flag.** Forces the pure-Python supervisor
  runner, bypassing LangGraph's HITL interrupts. For smoke tests and dev
  loops; production runs still use the checkpointed graph and pause at HITL.

### Changed

- **AGENTS.md Hard Rule 8**: "Never modify a rubric's `@<version>` body in
  `hydra_core/judge/registry.py`. Past verdicts pin `rubric_id@N` for replay
  determinism. To change a rubric, register `@N+1` and update consumers to
  opt in."
- **`hydra_core/state.py`**: `HydraState.phase` literal extended with
  `judge_per_squad` / `judge_synthesis`; new append-only `verdicts: list[dict]`
  field.
- **`SquadResult.host_pickup_pending: bool`** field on the squad-executor
  result; impersonation and claude-skill paths set it when the dispatcher
  returned `host_pickup_required`.
- **`SquadPack.best_of_n: int`** field on the squad registry; executive +
  creative `squad.yaml` opt in with `best_of_n: 3`. Stub-squad `squad.yaml`
  files declare their cross-model rubric in `gates:` alongside existing
  domain-specific gates.
- **`build_supervisor`**: new kwargs `critique_client` (injectable), `profile`,
  `force_pure_python`.

### Fixed

- `.mcp.json` `pp-codex` / `pp-gemini` entries — initial Phase-2 attempt
  pointed at bare server modules which only *export* the runner. Correct
  invocation is `node dist/index.js mcp-codex` / `mcp-gemini`.
- `_PurePythonRunner` skipped `approval` unconditionally, which would
  short-circuit the lifecycle when `requires_human_approval=False`. Now the
  approval step is conditional, matching the compiled-graph behavior.

### Tests

- **70 new tests** across 8 new test files: `test_judge_router.py` (15),
  `test_judge_borda.py` (5), `test_judge_reflexion.py` (5),
  `test_judge_dispatcher_mock.py` (7), `test_judge_policy.py` (16),
  `test_judge_supervisor_integration.py` (3), `test_judge_best_of_n.py` (4),
  `test_judge_supervisor_phase34.py` (4), `test_judge_host_pickup_skip.py` (1),
  `test_eights_attestation.py` (11). Full suite: **216 passing**, 0
  regressions vs. the 146-test baseline.

### Live validation

End-to-end live cross-vendor critique confirmed:
`pp-gemini.critique` and `pp-codex.critique` both reachable; substantive
disagreement captured (e.g., Gemini scored `single_voice: 0.2 → revise` on
a synthesis output where Codex scored `0.96 → pass`); `judge.borda`,
`judge.verdict`, and `judge.invoked` events landed in
`.hydra/<workflow_id>/trace.jsonl`.

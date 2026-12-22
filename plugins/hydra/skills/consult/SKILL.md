---
description: "Ask one squad head a quick read-only question through a governed consult (open, spawn, close)."
argument-hint: "<squad> <head> <question>"
---

# /hydra:consult

Use a consult for a single-head, read-only question: no writes, one squad, no
emitted envelopes, no venom-class tools, no engineer or judge agent, and spend
under `HYDRA_CONSULT_MAX_USD`. Anything else is a workflow: use `/hydra:run`.
Hydra (`hydra_core/consult.py`) stays authoritative for state, charging and
trace; the host only spawns the agent.

## Procedure

1. Open: `hydra consult open --squad <squad> --head <head> --question "<question>"`
   (or the `hydra.consult.open` MCP verb with `squad`, `head` and `question`).
2. If open returns escalate: true, do not spawn any agent. There is no
   `agent_type` or `prompt`, and you must not call close. Show the escalation
   to the operator.
3. If open returns `escalate: false`, spawn the returned `agent_type` with the
   returned `prompt`.
4. Close: `hydra consult close <id> --answer "<answer>" --cost-usd <usd>
   --tokens-in <n> --tokens-out <n> --tools-used "@<tools-file>"` (the file holds
   a JSON list), or the `hydra.consult.close` MCP verb with `consult_id`,
   `answer`, `cost_usd`, tokens and `tools_used`.
5. If close returns `escalate: true`, the answer is still stored by reference.
   Show the escalation to the operator.

## Hooks (W4.2, Hydra#100)

The Agent hook opens and closes consults automatically, so a plain spawn of a
consultable head needs no manual open or close. Once the hook has closed a
consult, a later manual close returns the stored result and charges nothing more.
For an unticketed eligible head spawn the PreToolUse hook runs `hydra consult
open --agent-type <type> --spawn-id <tool_use_id> --question "@<prompt-file>"`,
where the question is the spawn prompt. That first adopts a single unbound,
unexpired consult opened manually for the same type (so a manual
`marketing-supervisor` consult is adopted), and otherwise opens a new one. It
then replaces the spawn prompt with the consult's prompt (for an adopted consult,
the one built from the manual question) and forces the spawn to run in the
foreground. At PostToolUse the hook closes the consult bound to that spawn with
priced cost: `hydra consult close <id> --answer "@<answer-file>" --model <m>
--tokens-in <n> --tokens-out <n> --cache-write-tokens <n> --cache-read-tokens
<n>`, where `--tokens-in` is the total input (input + cache creation + cache
read tokens). When the response has no usable usage it runs `hydra consult close
<id> --answer "@<answer-file>" --usage-missing --usage-reason <token>` and
charges 0.0.

New verbs and flags (names only, not complete commands): on `open`,
`--agent-type` (exclusive with `--squad/--head`) and `--spawn-id` (used only with
`--agent-type`); the `attempt` verb, which records a tool attempt and is run by
the scope hook, as in `hydra consult attempt <id> --tool <name>` with optional
`--command` and `--tool-use-id`; on `close`, `--model`, `--cache-write-tokens`,
`--cache-read-tokens`, `--usage-missing` and `--usage-reason`. A close takes
exactly one of `--cost-usd`, `--model` or `--usage-missing`. These flags are CLI
only: the `hydra.consult.open` MCP verb takes a squad and head, and
`hydra.consult.close` takes `cost_usd`.

`cost_source`, set on a consult closed with `--model` or `--usage-missing`, is
one of `priced` (priced from model and tokens), `usage_unpriced` (usage present but the model could not be priced;
charged 0.0) or `usage_unavailable` (`--usage-missing`; charged 0.0, with
`usage_reason`).

Identity contract: the consult's `agent_type` matches the spawned type when
qualified, `hydra:`-stripped or bare names agree. The scope hook reads the
agent identity from the payload; while any consult is enforced, a subagent tool
call with no usable agent type is denied with `consult_identity_missing`. The
scope hook never denies the main session.

The scope hook records each non-read-only attempt with the `consult attempt` verb
into the consult's state entry. Only when that CLI call fails, or the attribution
deadline is reached, does it fall back to appending a line to
`.hydra/consults/<id>/hook_attempts.jsonl`. At close, the engine merges both
sources; an unreadable fallback line escalates as `write_attempt`. The hook finds the Hydra checkout through `HYDRA_REPO`, then
`CLAUDE_PROJECT_DIR`, then its own location; if `hydra_core` cannot be found the
CLI call fails with `hydra_core_unavailable` and the spawn is denied.

TTL: `HYDRA_CONSULT_TTL_S` (default 1800 seconds) expires only unbound
consults. An unbound consult past the TTL shows as `expired` in
`hydra consult list` and is no longer adopted or enforced. A bound consult (one
with a `spawn_id`) stays enforced until it is closed; once it is older than the
TTL it is stale. A stale bound consult makes the next `--agent-type` open for
that type (the one the hook runs) refuse with `stale_bound_consult`. Clear it
with `hydra consult close <id> --answer "Abandoned consult; no answer available"
--usage-missing --usage-reason abandoned`.

The hook denies (permissionDecision `deny`) when:

- the spawn is an unticketed engineer, judge or plan-author (`ungoverned_spawn`);
- the spawn has no usable `tool_use_id` (`missing_tool_use_id`);
- open escalates (`escalate`); show it to the operator, never auto-launch;
- the CLI fails (for example `hydra_core_unavailable`) or open refuses; the one
  exception is `not_a_consult_head`, which lets the spawn through unchanged;
- the type is ambiguous (`agent_type_ambiguous`, `adoption_ambiguous`,
  `consult_ambiguous`);
- a stale bound consult exists (`stale_bound_consult`);
- a subagent tool call has no usable agent type while a consult is enforced
  (`consult_identity_missing`);
- a consult agent attempts any non-read-only tool (`consult_write_attempt`);
- the consult state file is malformed (`consult_state_unreadable`, or
  `consult_scope_internal_error` when it is not valid JSON), which denies every
  tool, read-only ones included, in every subagent;
- the hook hits an internal error on the consult path
  (`consult_pre_internal_error`, `consult_scope_internal_error`).

With no manual consult to adopt, `marketbliss:marketing-supervisor` is denied as
`agent_type_ambiguous` because the head exists in several `marketing-*` squads.
Run `hydra consult open --squad <marketing-squad> --head marketing-supervisor
--question "<question>"` first, then spawn it; the hook adopts that consult.

## Escalation

For any escalation, at open or at close, show it to the operator. Only on
operator approval run `/hydra:run` with the escalation `goal`. Never launch it
automatically.

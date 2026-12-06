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

1. Open: `hydra consult open` (or the `hydra.consult.open` MCP verb) with the
   squad, head and question.
2. If open returns `escalate: true`, do not spawn any agent. There is no
   `agent_type` or `prompt`, and you must not call close. Show the escalation
   to the operator.
3. If open returns `escalate: false`, spawn the returned `agent_type` with the
   returned `prompt`.
4. Close: `hydra consult close` (or `hydra.consult.close`) with the consult id,
   the answer, the real `cost_usd` and tokens, and `tools_used`.
5. If close returns `escalate: true`, the answer is still stored by reference.
   Show the escalation to the operator.

## Escalation

For any escalation, at open or at close, show it to the operator. Only on
operator approval run `/hydra:run` with the escalation `goal`. Never launch it
automatically.

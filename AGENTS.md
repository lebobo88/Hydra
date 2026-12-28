# AGENTS.md — Hydra Cross-Tool Behavioral Contract

This file is the single source of truth for any AI agent (Claude Code, Codex, Gemini, Copilot, etc.) working inside the Hydra repo. Tool-specific shims (`CLAUDE.md`, etc.) import from this file.

## What Hydra Is

A central LangGraph supervisor + Claude Code plugin that routes work across heterogeneous AI agent squads (executive, engineering, creative, legal, marketing, game development, customer support, plus stubs). Hydra does NOT do the squads' work; it routes, governs, and synthesizes.

See `HYDRA.md` for the master spec and `ARCHITECTURE.md` for the layered design.

## Squads

| Slug | Source pack | Entrypoint |
|---|---|---|
| executive | [`ExecutiveSuite`](https://github.com/lebobo88/ExecutiveSuite) | claude-native |
| engineering | [`pair-programmer`](https://github.com/lebobo88/pair-programmer) | mcp |
| garland | [`RLM-Creative`](https://github.com/lebobo88/RLM-Creative) | claude-native |
| marketing-strategy | [`MarketBliss`](https://github.com/lebobo88/MarketBliss) | claude-native |
| marketing-creative | [`MarketBliss`](https://github.com/lebobo88/MarketBliss) | claude-native |
| marketing-research | [`MarketBliss`](https://github.com/lebobo88/MarketBliss) | claude-native |
| marketing-production | [`MarketBliss`](https://github.com/lebobo88/MarketBliss) | claude-native |
| marketing-ops | [`MarketBliss`](https://github.com/lebobo88/MarketBliss) | claude-native |
| legal-compliance | [`Senate`](https://github.com/lebobo88/Senate) | claude-native |
| rlm-gaming | [`RLM-Gaming`](https://github.com/lebobo88/RLM-Gaming) | claude-native |
| planning | this repo (agents generated from `covenant/plan-*.cov`) | claude-native |
| customer-support | [`Xenia`](https://github.com/lebobo88/Xenia-Support) | claude-skill |
| healthcare | (stub) | stub |
| sales-gtm | (stub) | stub |
| research-ds | (stub) | stub |

**15 squads: 12 active, 3 stubs (healthcare, sales-gtm, research-ds).**
`claude-native` squads run as a plugin-scoped Claude Code subagent through the
attended host cursor; only each squad's lead agent is mapped today
(`hydra_core/native_packs.py`). `planning` authors the typed PLAN before any
other squad is dispatched and cannot be selected by the router or `--squad`.
The plan agents under `plugins/hydra/agents/` are generated: edit
`covenant/plan-*.cov` and rebuild, never the generated files. The five
`marketing-*` packs are filesystem symlinks into the MarketBliss checkout.
`rlm-gaming` is the **Arcade Crown** — RLM-Gaming's 20-agent game-development
studio squad.
`legal-compliance` is the **Curia** — Senate's Law-of-Citations council (9 jurists:
Papinian, Gaius, Ulpian, Angerona, Minerva, Scaevola, Cicero, Cato, Tribonian, +
consilium Paulus/Modestinus/Janus); it deliberates by majority with Papinian's
tiebreak and halts at the Tribune's Veto. `customer-support` is the **Xenia
Hearth** — an active consumer squad (not a stub) for ticket triage, recommendation,
and approval-gated execution, with server-side WS-AUTH capability enforcement on
`send_response` / `execute_approved`.

## Hard Rules

1. **Never edit `CONSTITUTION.md`.** It is the immortal head — the cryptographically hashed rule of faith. The user authors it; agents read it; the SHA-256 must be stable across a session. Proposed edits surface as HITL with reason=`constitution_breach`. See `hydra_core/immortal_head.py`.
2. **Never bypass HITL.** A paused workflow resumes only via `/hydra:approve` or `/hydra:resume`.
3. **Never cross a squad boundary with a raw blob.** Use `MemoryRef` handles.
4. **Never modify the squad registry inline.** Use `/hydra:add-squad` or edit `squads/<slug>/squad.yaml`.
5. **Always validate envelopes** with `hydra_core.schemas.validate_envelope` at squad boundaries.
6. **Always log** to the per-workflow trace via `hydra_core.telemetry.emit`.
7. **Always gate procedural-memory updates and venom-class capabilities** through `hydra_core.governance.enforce_constitution` before commit/execute.
8. **Never modify a rubric's `@<version>` body in `hydra_core/judge/registry.py`.** Past verdicts pin `rubric_id@N` for replay determinism. To change a rubric, register `@N+1` and update consumers to opt in.
9. **Engineering is attended and goes through the pair-programmer harness, never around it.** Interactive engineering runs `hydra.workflow.plan`, then loops `hydra.workflow.step` → spawn the agent the host_action names → `hydra.workflow.submit_host_result`, then `hydra.workflow.finalize`. The engineer writes only in an isolated worktree that the engine merges on a pass, and judges run at every stage. Detached `hydra.workflow.launch` is automation-only (`HYDRA_ALLOW_DETACHED=1`) and is also the transport for the cross-repo fleet. Never fan out raw `Agent({subagent_type: "engineer", …})` calls, and never hand-edit engine source.

## Engineering Standards

- Python 3.11+, Pydantic 2.x, LangGraph optional but recommended.
- Type-annotate everything in `hydra_core/`.
- Keep `hydra_core/` runtime-agnostic — dispatchers are injected, no provider SDK imports.
- Tests under `tests/` use `pytest`. Avoid network or LLM calls in unit tests.
- **hermetic suite** (E2-26): `tests/conftest.py` redirects every Hydra state path (`HYDRA_HOME`, `HYDRA_EPISODIC_DB`, `HYDRA_CHECKPOINT_DB`, `HYDRA_BACKENDS`, `HYDRA_EIGHTS_SPOOL`, `HYDRA_EIGHTS_DEAD_LETTER`) into `.tmp-pytest/hydra-home/` and sets `HYDRA_TEST_NO_DAEMONS=1`, which makes `MCPStdioDispatcher.call_mcp` refuse to fork a stdio daemon. Never write a test that needs the operator's real `~/.hydra`; a test that genuinely needs a daemon carries `@pytest.mark.live_daemon` and runs only under `pytest -m live_daemon`.
- **no-premature-done**: do not declare a task done until `pytest` (the full relevant suite, not just the new test) passes and the build is clean. A frozen contract in a sibling module can break silently if only the new test is checked.

## Security

- PII / PHI / financial data is redacted at every squad boundary (`governance.redact_for_squad_boundary`), unconditionally.
- The healthcare squad's `phi-redactor` agent runs FIRST on every inbound envelope.
- MCP tools are namespaced and whitelisted per-squad. The dispatcher (`MCPStdioDispatcher`) enforces RBAC at runtime on the engine path; agents do not self-check. The gateway itself is a flat passthrough today (tracked in Hydra#94, #95).
- In gateway mode, all MCP tools are proxied through `hydra_gateway`. Tool names follow the pattern `mcp__hydra_gateway__{server}__{tool}`. Backend specs live in `~/.hydra/backends.json`, not `~/.claude.json`.
- Both prefixes name the same gateway tool: `mcp__hydra_gateway__{server}__{tool}` and, when the gateway is registered by the plugin, `mcp__plugin_hydra_hydra_gateway__{server}__{tool}` (see `hydra_core/tool_names.py`).
- Each connected system (pair-programmer, TheEights, AgentSmith, ExecutiveSuite, RLM-Creative) can also run independently without Hydra by registering its MCP server directly.

## Where To Read More

- `CONSTITUTION.md` — **the immortal head.** Rule of faith. Read this first; everything else is downstream.
- `docs/MANIFESTO.md` — the Hydra Manifesto (Pentecost-not-Legion frame, Three Crowns, TheEights).
- `docs/ROADMAP-MANIFESTO.md` — six-stage ingestion roadmap (Stage 1 shipped; 2–6 specified).
- `HYDRA.md` — top-level architecture
- `ARCHITECTURE.md` — engineer-facing detailed design
- `CONTRIBUTING-SQUADS.md` — how to add a squad pack
- `docs/plans/hydra-unified-orchestration.html` — approved plan for one orchestrator and one engine policy (epic Hydra#78); not yet implemented
- `Enterprise Master AI Orchestration System Architecture.md` — upstream research doc grounding the design

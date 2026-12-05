# W3.4 design note: operator key file and gate-clearing capability (Hydra#97)

Status: implemented on `feat/w3-4-gate-clearing-capability`. Steps s1 to s7 are merged; this note is added in s8. Hydra's backend precheck and gateway capability stage stay authoritative. Claude Code tool permissions and hooks are host-interface capabilities that narrow what an agent may attempt, nothing more.

Related: `docs/design/w3-2-claude-code-host-facts.md`, `docs/design/w3-3-tool-cli-broker.md`, `hydra_core/gate_clearing.py`, `hydra_core/auth/capability.py`, `hydra_core/gateway_runtime.py`, `hydra_core/curated_cli.py`, `plugins/hydra/hooks/hydra_gate_shell.py`.

## Summary

- Operator key: `<HYDRA_HOME or ~/.hydra>/keys/operator.key`, no override env var, file beats `HYDRA_OPERATOR_KEY`, an insecure file fails closed with no env fallback. `hydra operator-key init --from-env|--generate` (operator terminal only) provisions it. `--from-env` refuses keys over 2048 bytes, because their hex form would pass the 4096-byte reader limit.
- Gate-clearing table in `hydra_core/gate_clearing.py`. The gateway stage refuses with `gateway.operator_capability_required`. `hydra capability mint` issues the token.
- `hydra_gate_shell.py` guards the Bash and PowerShell tools. In Bash a number is a file-descriptor prefix only as a separate token (`2>x`, not `resume2>x`), and PowerShell block comments do not nest.

## (a) Backend-verified tools and the residual risk

`hydra.workflow.resume` and `hydra.workflow.budget` are `verifier='backend'`. The gateway delegates them (trace event `gateway.gate_clearing.delegated`) and does not check a capability. The residual risk: an agent's direct MCP call to these tools is stopped by Claude Code's tool permission and by the `hydra_control` backend's own `operator_identity_required` precheck, which s5 proved end to end. The gateway does not stop it.

## (b) Capability binding

A gateway-verified token carries capability `gateway.gate_clear`, resource id `<server>/<tool>`, and workflow id (the call's `workflow_id` arg, else the literal `gateway`). `verify_operator_capability` requires actor kind `human`, a real actor id, a valid HMAC and an unexpired `exp` (default TTL 900 s).

Residual risk: a token can be replayed for the same server, tool and workflow until its TTL ends. Deferred hardening: a single-use `jti` ledger and binding to a target id (for example the evolution proposal or HITL ticket id). The token already carries a `jti`, but nothing consumes it yet.

## (c) Xenia

Xenia reads `HYDRA_OPERATOR_KEY` from its own process environment and is unaffected by the key file. Hydra's file-first lookup does not change what Xenia sees, and Hydra does not write to Xenia's env.

## (d) Gate-only resume child and TheEights

The gate-only resume child resolves the TheEights ticket through a direct `MCPStdioDispatcher` (`_build_gate_only_eights_client` in `hydra_core/cli.py`), not through the gateway. It is therefore not gated by the capability stage.

## (e) MCP SDK default env and launcher scrubbing

Evidence: `mcp.client.stdio.DEFAULT_INHERITED_ENV_VARS` and `get_default_environment()` do not include `HYDRA_OPERATOR_KEY` (pinned by `tests/test_child_env_operator_key.py::test_mcp_sdk_default_env_cannot_carry_operator_key`). A backend only receives the key if its spec names it.

s4 rule: processes that launch MCP stdio backends (the dispatcher, the gateway pool, and the `hydra_control` spawn sites that use `child_env(needs_operator_key=True)`) keep the key in their own env so `${HYDRA_OPERATOR_KEY}` references in backend specs can expand. Every leaf child (`claude -p`, smoke, pytest, git) is scrubbed through `hydra_core.auth.capability.child_env`. `tests/test_child_env_operator_key.py` scans for spawn sites that are neither scrubbed nor on the explicit allow table.

## (f) Hydra#217: `budget --set` refusal

`hydra budget <wf> --set` used to warn and proceed with an unsigned (degraded) token. It now refuses with `operator_identity_required` before any checkpoint is opened when no operator key is configured. Read-only `hydra budget` is unchanged. An operator who relied on the no-key path must run `hydra operator-key init` first.

## (g) Verification still owed

`tests/test_operator_key_source.py::test_fifo_key_path_fails_closed_promptly` and its negative check skip on Windows, because a FIFO cannot be created there. The O_NONBLOCK refusal of a FIFO at the key path has therefore not run in this environment. The operator must run both on a POSIX host (Linux, macOS or WSL) before merging to main.

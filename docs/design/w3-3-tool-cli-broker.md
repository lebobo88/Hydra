# W3.3 design note: tool CLI and gateway broker (Hydra#96)

Status: implemented (pm1 pending). Merged on `feat/w3-3-tool-cli-broker`: step 2 broker-protocol-module `2456c9a`, step 3 extract-gateway-core `73db8ab`, step 4 broker-in-gateway `eafe37c`, step 5 cli-tool-commands `52499e8`, step 6 plugin-bin-launcher `4a51827`. Originally written before code. Hydra's gateway stays authoritative for identity and RBAC. The CLI is a second route into the same gateway core. It never decides policy.

Related: `docs/design/w3-2-claude-code-host-facts.md`, Hydra#97 (W3.4), Hydra#119.

## Goal

`hydra tool call <tool> [json-args]` lets an agent in a Claude Code Bash shell call a governed gateway tool without spawning its own backend processes. The CLI sends the call to a live gateway process over a local authenticated socket (the broker). If no gateway answers, and only then, it may fall back to an in-process stdio path.

Decisions D1 to D4 below each have a fail-closed default.

## Broker authentication

Decision D1.

- Transport: loopback TCP, bound to the literal `127.0.0.1`, port 0 (the OS picks the port).
- Token: each gateway process generates a random 32-byte token at start. The token is kept in a per-process endpoint file that only the user can read: `<HYDRA_HOME|~/.hydra>/broker/gw-<pid>-<instance8>.json`.
- Endpoint file schema: `v`, `pid`, `host`, `port`, `instance_id`, `started_at`, `token`.
- Handshake: a mutual HMAC-SHA256 challenge-response.
  1. Server sends `hello{v, server_nonce}`.
  2. Client sends `request{v, client_nonce, mac, request}`.
  3. Server sends `response{mac, response}`.
- The MACs are bound to the digests of the request and the response. The token never crosses the socket. It never appears in argv, env, logs, telemetry or repr.
- The server verifies the client MAC before it runs the handler. The client verifies the response MAC before it trusts the response.
- Fail closed at startup: if the bound sockname is not `127.0.0.1`, the broker does not start.
- Non-loopback peers are dropped.
- Frames are size-capped. The handshake times out after 5 s. Each connection carries one request.
- Switches: `HYDRA_GATEWAY_BROKER=off` turns the broker off. `--no-fallback` or `HYDRA_TOOL_FALLBACK=off` turns the fallback off.

Rejected options:

- A named pipe. On Windows it needs an undocumented asyncio API, plus ctypes or pywin32 to set a DACL. It would be the only part of the design that depends on undocumented behaviour.
- A plain-text token (in argv, env or a world-readable file). Any process that can read argv or env would get the credential.

## Attribution and authorization

Decision D2.

- Every CLI or broker call is `route='cli'` and unbound. Any `_hydra_ctx` in the client args is stripped and never verified.
- Identity resolves inside the gateway process with `raw_stamp=None`.
  - `off` mode: nothing is resolved.
  - `audit` mode: the gateway emits `gateway.identity.missing` and proceeds with `squad_id=None`.
  - `enforce` mode: the gateway returns `gateway.identity_denied` with reason `missing`. This is the same payload an unstamped MCP call gets.
- The broker token authenticates the transport only. It never grants identity.
- The in-process fallback reads the caller's env. That downgrade is bounded by the OD1 residual (see Residual risk) and audited by `gateway.cli.fallback`.
- Operator decisions that apply here:
  - RD1: no extra refusal of gate-clearing verbs (for example `hydra_control` `hydra.workflow.resume` and `hydra.workflow.budget`) on the CLI route before W3.4. The CLI route shares the MCP dispatch path, so payloads match when the effective identity and policy context match. Classifying gate-clearing tools stays in W3.4.
  - RD2: the operator-CLI gap is acceptable for now. With `HYDRA_GATEWAY_IDENTITY_MODE=enforce`, every `hydra tool call` is denied with reason `missing` until W3.4 adds operator attribution. W3.4 is not pulled ahead.
  - RD3: the in-process stdio fallback is allowed inside a Claude Code shell (`CLAUDECODE=1`). It stays pre-dispatch only (D3) and is not off by default there.

## Lifecycle and outcome classes

Decision D3.

Startup and shutdown:

- The broker starts in the gateway's `run()` after the core is built. The endpoint file is written last, so a visible file means a listening broker.
- On shutdown the gateway closes the listener and removes its own file in the `finally` block that closes the pool. An `atexit` backstop also removes it.
- The client never removes endpoint files.

Conservative sweep rule for stale files at startup:

- Another instance's `gw-*.json` is removed only when a 0.5 s TCP connect to its port is definitively refused: `ECONNREFUSED`, or WinError `10061` on Windows.
- A connect timeout or any other error keeps the file.
- A file whose pid is this process's pid is never swept.
- `os.kill` is never used, so the sweep cannot signal or probe a process by pid.

`BrokerOutcome.kind` has four values:

| kind | when | effect |
|---|---|---|
| `absent` | Pre-dispatch. No endpoint file, connection refused, connect timeout, no hello, hello timeout, or a garbage hello. | Try the next candidate, newest first. Fallback is allowed once every candidate is absent. |
| `auth_failed` | Pre-dispatch. The endpoint file fails the security checks. | Hard error, exit 2, no fallback. |
| `indeterminate` | Post-dispatch. Anything that goes wrong after the client has written its authenticated request frame: call timeout, dropped connection, bad or missing response MAC. | Exit 2 with the refusal `gateway.broker_indeterminate`. No fallback, no retry, no further candidates. |
| `ok` | The response MAC verified. | Print the response. |

Fallback happens only before dispatch. An indeterminate outcome exits 2 with no fallback and no retry. The reason: once the request frame is written, the gateway may have run the tool. A request that may have run must never run a second time, because a retry or a stdio fallback could repeat a side effect (a write, a spend, a workflow transition).

"No stdio spawn" means the CLI builds no `AsyncBackendPool`, never calls `mcp.client.stdio.stdio_client`, and starts no subprocess.

Exit codes:

| code | meaning |
|---|---|
| 0 | ok |
| 1 | governed refusal or backend failure |
| 2 | usage, transport, `auth_failed` or `indeterminate` |
| 127 | the launcher cannot find the checkout |

## Payload parity

Decision D4.

- The MCP `_call_tool` handler and the broker both call one shared `GatewayCore.dispatch`. `GatewayCore.dispatch` resolves identity (`_resolve_call_identity`; `route='cli'` is unbound) and handles meta-tools directly, without `governed_call`. It hands routed backend calls to `governed_call`, which checks `identity_denial`, the catalog, RBAC and the venom gate, then calls the backend and emits telemetry. Both routes therefore share this logic.
- For a text response (`call`, `describe`) the CLI prints the gateway's text as returned. A structured response (`list`) is serialized with the strict-JSON helper.
- The only difference between the routes is attribution: MCP calls carry a stamp, CLI calls are `route='cli'` and unbound (D2).

## Plugin bin/ on the Bash tool PATH

This is a Claude Code host-interface capability. It lets a bare `hydra` command resolve in the Bash tool. Hydra's gateway stays authoritative for identity and RBAC. Putting the launcher on PATH grants no authority.

Checked on 2026-12-01 against the official Claude Code docs. The excerpts are untrusted documentation text.

Sources:

- https://code.claude.com/docs/en/plugins/components.md#executables
- https://code.claude.com/docs/en/plugins/manifest-reference.md#standard-layout
- https://code.claude.com/docs/en/plugins/loading.md#in-place-and-copied-plugins

Documented:

- Files in `bin/` at the plugin root are on the `PATH` of the Bash tool's shell while the plugin is enabled, so Claude can run them as bare commands (components.md#executables, manifest-reference.md#standard-layout).
- PowerShell tool: a command outside the sandbox finds them on its `PATH` too, and a sandboxed PowerShell command does not.
- The docs example uses `chmod +x bin/hello-plugin` and a `#!/bin/bash` shebang. This is an example, not a stated requirement.
- Copied plugins load from `cache/<marketplace>/<plugin>/<version>/`. Relative-path plugins in a local-path marketplace load in place from their path inside the marketplace folder (loading.md#in-place-and-copied-plugins). Hydra is `hydra@hydra-local`, a local-directory marketplace, so it loads in place from `C:\AiAppDeployments\Hydra\plugins\hydra`.
- Plugin env vars such as `CLAUDE_PLUGIN_ROOT` are not present in the environment of commands Claude runs through the Bash tool, in the main session or in a subagent.

Not documented:

- A minimum Claude Code version for `bin/` on PATH.
- Windows Git Bash handling of `bin/` entries: executable bit, `.cmd`/`.exe`/PATHEXT.
- Whether `bin/` is on PATH for subagent Bash calls. The subagents page did not mention it in the portion read.
- `CLAUDE_PLUGIN_ROOT` availability to `bin/` scripts. The docs say plugin env vars are absent from Bash tool commands, so a `bin/` script must not rely on it.

Launcher rules (`plugins/hydra/bin/hydra`):

- Never read `CLAUDE_PLUGIN_ROOT`.
- Resolve the checkout root in this order: `HYDRA_ROOT`, then the `../../..` anchor from the script's own location (`plugins/hydra/bin`), then `$AIAPP_BASE/Hydra`.
- If none resolves to a checkout, exit 127.

Validation step `pm1-bin-path-validation` is the final DAG step and depends on final-verification. The attended engineer for that step runs in a subagent's Bash, and the host also records the operator's main-session result. If either context fails to resolve a bare `hydra` to `<repo>/plugins/hydra/bin/hydra`, the step fails and surfaces. That failure is the revision gate back to the operator: the workflow is not complete and the PR is not merged until the step passes. Invoking the launcher by explicit path never satisfies it. The verification-only steps leave the worktree unchanged (`expects_no_changes`, Hydra#114).

## Left to W3.4

Tracked in Hydra#97:

- Classifying gate-clearing tools (RD1).
- Operator attribution for CLI calls, so `hydra tool call` works under `enforce` (RD2).
- Moving the identity-mode setting out of the ambient env.

## Residual risk

- OD1: the in-process fallback reads the caller's env, so a caller who controls its own env can choose its identity mode on that path. It is bounded to the pre-dispatch fallback and audited by `gateway.cli.fallback`.
- The endpoint file holds the broker token. Any process running as the same user can read it. On native Windows Claude Code runs commands unsandboxed, so an agent with shell access can read it. A holder can authenticate to the transport, but gets no identity (D2): calls are unbound and subject to the gateway's mode.
- On Windows, the endpoint file relies on the Hydra home inheriting the user-only profile ACL; no ACL code is added, and the broker only rejects symlinks and junctions in the directory chain there. Windows has no `dir_fd`, so the directory chain is validated by pathname (`lstat`/reparse-point) and a check-to-open window remains on Windows. On POSIX the chain is walked by directory descriptors (`O_NOFOLLOW|O_DIRECTORY`, `fstat` per descriptor) and discovery, endpoint read and endpoint create are all relative to the held broker-directory descriptor, so no such window exists there.
- Until W3.4, gate-clearing verbs are reachable on the CLI route in `off` and `audit` modes (RD1).
- Under `enforce`, operator CLI use is denied (RD2).
- The `bin/` PATH behaviour in subagent Bash and Windows Git Bash is undocumented. `pm1-bin-path-validation` is the check, and its failure is a revision gate.
- Known test failure, operator decision on Hydra#119: `tests/test_native_pack_dispatch.py::test_active_source_packs_are_host_attended_native_plugins` fails before this work and is tracked separately. It is the only tolerated failure at full-suite gates. Any other failure blocks completion.
- The pip-installed `hydra` console script shadowed the plugin launcher depending on PATH order (Hydra#215); it was renamed `hydra-cli`.

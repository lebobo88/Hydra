# W3.2: Claude Code host facts behind the gateway identity stamp

This note collects the Claude Code behaviour that the W3.2 caller-identity design (Hydra#95) depends on. Each fact was checked against the official documentation on 2026-11-30, with Claude Code 2.1.332 installed. Claude Code is the host interface here. Hydra stays authoritative for identity verification, RBAC, telemetry and HITL.

Sources:
- hooks: https://code.claude.com/docs/en/hooks
- environment variables: https://code.claude.com/docs/en/env-vars
- MCP: https://code.claude.com/docs/en/mcp
- sandboxing: https://code.claude.com/docs/en/sandboxing
- permissions: https://code.claude.com/docs/en/permissions
- sub-agents: https://code.claude.com/docs/en/sub-agents
- plugins reference: https://code.claude.com/docs/en/plugins-reference

## Caller identity in hook input

- `agent_id`: "Unique identifier for the subagent or in-process teammate the hook fires in."
- `agent_type`: "Present when the session uses `--agent` or the hook fires inside a subagent. For subagents, the subagent's type takes precedence over the session's `--agent` value."
- Plugin subagents report a plugin-scoped type, for example `my-plugin:reviewer`.
- Hydra's plugin sets `{"agent": "hydra:hydra"}`, so the operator's main session carries `agent_type` too. **Only `agent_id` marks a subagent.**
- For MCP tools, PreToolUse input carries `mcp_server` with `name` and `source`. The docs advise: "Base trust decisions on `source` rather than on `name` or the `mcp__<server>__` tool-name prefix." This needs Claude Code 2.1.274 or later.

## Hooks run everywhere, and can fail closed

- "Hooks from settings files, managed policy settings, and plugins also run inside subagents."
- Plugin subagents ignore `hooks`, `mcpServers` and `permissionMode` in their frontmatter. Governance hooks must therefore live in Hydra's plugin `hooks.json`, not in agent files.
- Exit code 2 blocks the call. Any other failure, including a timeout, lets the call proceed unless the hook sets `"onFailure": "block"`. That setting needs Claude Code 2.1.295 or later. With it set, a failure "does what exit code 2 does".
- A matcher that contains regex characters is an unanchored JavaScript regex, so `^mcp__hydra_gateway__.+$` works.
- `updatedInput` "replaces the entire input object". The docs do not explicitly confirm that it applies to MCP tools, so the design must fail closed if it doesn't.
- `claude --bare` skips hooks. A bare nested session never gets a stamp, which fails closed.

## Nested sessions

- Claude Code sets `CLAUDECODE=1` and `CLAUDE_CODE_CHILD_SESSION=1` in the processes it starts. A Bash tool shell in this session shows both, plus `CLAUDE_CODE_ENTRYPOINT=cli` and `CLAUDE_CODE_SESSION_ID`.
- A nested `claude` started from a tool shell inherits these markers.
- The docs do not say whether a hook in the top-level interactive session also sees `CLAUDE_CODE_CHILD_SESSION`. A live comparison is needed before the marker can be used to deny orchestrator stamps to nested sessions.

## Protecting a key file from agents

- The sandbox is the only OS-level control. It is configured with `sandbox.filesystem.denyRead`, and lockable with `allowUnsandboxedCommands: false`, `failIfUnavailable` and managed settings.
- The sandbox does not cover everything: "The sandbox covers shell commands only. Claude's file tools, MCP servers, and hooks run outside it."
- **It does not run on native Windows.** "On native Windows, Claude Code runs commands unsandboxed." It needs macOS, Linux or WSL2.
- Permission deny rules are not a boundary for the shell. A Bash rule "isn't a security boundary around the program". Read and Edit rules don't apply to "a Python or Node script that opens files itself".
- Plugins cannot ship permission or sandbox settings. Deny rules must go in user or managed settings. With `allowManagedPermissionRulesOnly`, managed rules cannot be overridden.
- Consequence for W3.2: on native Windows, any agent with shell access can read a key file on disk. The residual risk must be stated in those terms.

## Considered and not adopted (yet)

- An `mcp_tool` hook type calls an MCP tool directly, with `${path}` substitution from the hook input. It could let the gateway mint stamps from a key held only in memory. It is not adopted, for two reasons:
  - the issuing tool would also be callable by agents;
  - the docs do not show that an `mcp_tool` hook can return an `updatedInput` object.
- `headersHelper` runs per connection, and only for HTTP, SSE and WebSocket servers. It carries no agent identity, so it does not help a stdio gateway.

## Plugin bin/ on the Bash tool PATH

Checked on 2026-12-01 against the official Claude Code docs (untrusted documentation excerpts). A host-interface capability. Hydra's gateway stays authoritative for identity and RBAC.

Sources:

- https://code.claude.com/docs/en/plugins/components.md#executables
- https://code.claude.com/docs/en/plugins/manifest-reference.md#standard-layout
- https://code.claude.com/docs/en/plugins/loading.md#in-place-and-copied-plugins

Documented:

- Files in `bin/` at the plugin root are on the `PATH` of the Bash tool's shell while the plugin is enabled, so Claude can run them as bare commands.
- A PowerShell command outside the sandbox finds them on its `PATH` too. A sandboxed PowerShell command does not.
- Relative-path plugins in a local-path marketplace load in place. Hydra (`hydra@hydra-local`) loads in place from `C:\AiAppDeployments\Hydra\plugins\hydra`.
- Plugin env vars such as `CLAUDE_PLUGIN_ROOT` are not present in the environment of commands run through the Bash tool, in the main session or in a subagent.

Not documented:

- A minimum Claude Code version for `bin/` on PATH.
- Windows Git Bash handling of `bin/` entries (executable bit, `.cmd`/`.exe`/PATHEXT).
- Whether `bin/` is on PATH for subagent Bash calls.

Consequence: the launcher never reads `CLAUDE_PLUGIN_ROOT`. It resolves the root from `HYDRA_ROOT`, then the `../../..` script anchor, then `$AIAPP_BASE/Hydra`. The step `pm1-bin-path-validation` checks a bare `hydra` in both a subagent's Bash and the operator's main session. Failure is a revision gate. See `docs/design/w3-3-tool-cli-broker.md`.

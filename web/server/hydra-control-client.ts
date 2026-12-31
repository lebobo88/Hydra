/**
 * web/server/hydra-control-client.ts
 *
 * Stdio MCP child client for the hydra_control MCP server.
 *
 * Forks the hydra-mem-client.ts idioms EXACTLY:
 *   - Single-flight mutex: only one tool call in flight at a time.
 *   - Line-framed JSON-RPC over stdout/stdin.
 *   - MCP initialize handshake on connect.
 *   - call() with timeout; one busy-retry for allow-listed read-only tools only
 *     (READ_ONLY_RETRY_TOOLS). Writes are never resent (#270).
 *   - Graceful child shutdown.
 *   - Child-died surfaces as a clean degraded error; never hangs.
 *   - Handshake-gated single-flight via handshakeComplete + connectPromise
 *     (carries the C1 connect-race fix forward — no tools/call before handshake
 *     is complete; concurrent callers share one in-flight connectPromise).
 *
 * Launch resolution order (see findHydraRoot in ./hydra-root.ts):
 *   1. HYDRA_ROOT env var (operator override, existence-gated)
 *   2. anchor-relative discovery from import.meta.url (fixed candidates + upward walk)
 *   3. existence-gated ~/AiAppDeployments/Hydra convenience path
 *   If none resolve, findHydraRoot THROWS — there is no hardcoded absolute fallback.
 *
 * The server is launched as:
 *   python -m mcp_servers.hydra_control
 * with:
 *   cwd = <hydra_root>           (so `mcp_servers` package resolves)
 *   PYTHONPATH = <hydra_root>    (belt-and-braces; server.py also does sys.path.insert)
 *
 * Fixed envelope injected on every call (INVARIANT #1 — server-side only):
 *   actor='hydra-cockpit', project='Hydra'
 * Browser input NEVER touches envelope fields.
 *
 * WRITE surface:
 *   This client is the WRITE transport for the five gate-resume actions and
 *   for live workflow launch. Its typed tool calls are:
 *     - ping()         → hydra.control.ping (liveness probe)
 *     - resume(...)    → hydra.workflow.resume (write)
 *     - launch(...)    → hydra.workflow.launch (write; the engine gates it)
 *     - audit(...)     → hydra.cockpit.audit (audit envelope)
 *   No read tools are accessible through this client — the read/write split
 *   is structural: reads go through HydraMemClient, writes through this client.
 */

import { spawn, type ChildProcess } from 'node:child_process';
import type { Writable, Readable } from 'node:stream';
import { cockpitEnvelope } from './operator.js';
import { findHydraRoot } from './hydra-root.js';

// ---------------------------------------------------------------------------
// Fixed cockpit envelope (injected on every call — browser cannot override)
// ---------------------------------------------------------------------------

function hydraEnvelope(): Record<string, unknown> {
  const env = cockpitEnvelope();
  return { actor: env.actor, project: env.project, traceId: env.traceId };
}

// ---------------------------------------------------------------------------
// Resume result shape (mirrors hydra_control/server.py _launch_resume return)
// ---------------------------------------------------------------------------

export interface ResumeResult {
  ok: boolean;
  launched?: boolean;
  pid?: number;
  workflow_id?: string;
  action?: string;
  log?: string;
  error?: string;
}

// ---------------------------------------------------------------------------
// Launch result shape (mirrors hydra_control/server.py _launch_run return)
// ---------------------------------------------------------------------------

export interface LaunchToolResult {
  ok: boolean;
  launched?: boolean;
  pid?: number;
  workflow_id?: string;
  log?: string;
  error?: string;
  reason?: string;
  detail?: string;
  remediation?: string;
}

// ---------------------------------------------------------------------------
// C5: Audit result shape (hydra.cockpit.audit return)
// ---------------------------------------------------------------------------

export interface AuditResult {
  /** true always — audit must not block the operator action */
  ok: boolean;
  /** true when TheEights was offline and the payload was spooled locally */
  spooled?: boolean;
  /** populated when ok:false (validation failure) or spooled:true with a reason */
  reason?: string;
  error?: string;
}

// ---------------------------------------------------------------------------
// C5: Audit envelope args — mirrors hydra.cockpit.audit inputSchema
// ---------------------------------------------------------------------------

export interface AuditArgs {
  action: string;
  workflow_id?: string;
  option?: string;
  detail?: string;
}

// ---------------------------------------------------------------------------
// Transport errors
// ---------------------------------------------------------------------------

/**
 * The tool request was never written to the child, so the engine cannot have
 * acted on it. Any OTHER error from call() leaves the outcome unknown.
 */
export class HydraControlNotSentError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'HydraControlNotSentError';
  }
}

// ---------------------------------------------------------------------------
// HydraControlClient — stdio MCP child client
// ---------------------------------------------------------------------------

const CALL_TIMEOUT_MS = 15_000;
const BUSY_RETRY_DELAY_MS = 150;
const LAUNCH_TOOL = 'hydra.workflow.launch';
/** The only tools a busy reply may resend. Add a tool only if it has no side effects. */
const READ_ONLY_RETRY_TOOLS: ReadonlySet<string> = new Set(['hydra.control.ping']);

export class HydraControlClient {
  private proc: (ChildProcess & { stdin: Writable; stdout: Readable }) | null = null;
  private nextId = 1;
  private buffer = '';
  private pending = new Map<
    number,
    { resolve: (v: unknown) => void; reject: (e: Error) => void; timer: ReturnType<typeof setTimeout> }
  >();

  // Single-flight serialization mutex (matches single-flight constraint on python side)
  private callChain: Promise<unknown> = Promise.resolve();

  // Handshake gate (C1 connect-race fix — carried forward verbatim)
  // -----------------------------------------------------------------------
  // `handshakeComplete` is only set to true AFTER notifications/initialized
  // is sent — the final step of the MCP initialize exchange. No tools/call
  // message is sent before this flag is true.
  //
  // `connectPromise` serialises concurrent first calls: the second caller
  // awaits the same in-flight handshake rather than spawning a second child.
  // It is cleared on failure so a subsequent call can attempt a fresh connect.
  private handshakeComplete = false;
  private connectPromise: Promise<void> | null = null;

  /** True iff the child is spawned AND the MCP handshake is complete. */
  get connected(): boolean {
    return this.proc !== null && this.handshakeComplete;
  }

  private hydraRoot(): string {
    return findHydraRoot();
  }

  async connect(): Promise<void> {
    const root = this.hydraRoot();
    const pythonPath = root;

    // Use 'python' on Windows (python3 may not exist); fall back to python3
    const pythonExe = process.platform === 'win32' ? 'python' : 'python3';

    const p = spawn(pythonExe, ['-m', 'mcp_servers.hydra_control'], {
      cwd: root,
      stdio: ['pipe', 'pipe', 'inherit'],
      env: {
        ...process.env,
        PYTHONPATH: pythonPath,
        HYDRA_ROOT: root,
      },
    });

    if (!p.stdin || !p.stdout) {
      throw new Error('failed to attach stdio to hydra_control child process');
    }

    // Assign proc early so send() can write to stdin, but do NOT set
    // handshakeComplete yet — ensureConnected() blocks until that flag is set.
    const proc = p as ChildProcess & { stdin: Writable; stdout: Readable };
    this.proc = proc;
    this.handshakeComplete = false;

    this.proc.stdout.setEncoding('utf8');
    this.proc.stdout.on('data', (chunk: string) => this.onChunk(chunk));
    this.proc.on('exit', (code) => {
      this.proc = null;
      this.handshakeComplete = false;
      this.connectPromise = null;
      const exitErr = new Error(
        `hydra_control child exited${code != null ? ` with code ${code}` : ''}`,
      );
      for (const { reject, timer } of this.pending.values()) {
        clearTimeout(timer);
        reject(exitErr);
      }
      this.pending.clear();
    });

    // MCP initialize handshake — must complete before any tools/call is sent
    await this.send('initialize', {
      protocolVersion: '2024-11-05',
      capabilities: {},
      clientInfo: { name: 'hydra-cockpit', version: '0.1.0' },
    });
    this.notify('notifications/initialized', {});

    // Only after handshake + notifications/initialized: mark ready
    this.handshakeComplete = true;
  }

  /**
   * Call a hydra_control tool.
   * Args are merged with the fixed cockpit envelope — browser cannot override envelope fields.
   *
   * A busy reply is retried once ONLY for tools in READ_ONLY_RETRY_TOOLS (#270).
   * Every other tool (resume, launch, audit, anything new) is sent exactly once:
   * a resend could repeat a side effect, and a failed resend
   * (HydraControlNotSentError) would hide the first dispatch.
   */
  async call<T = unknown>(tool: string, args: Record<string, unknown> = {}): Promise<T> {
    try {
      await this.ensureConnected();
    } catch (e) {
      // Child start or handshake failed: no tools/call has been written.
      throw new HydraControlNotSentError(e instanceof Error ? e.message : String(e));
    }
    return this.serialize<T>(async () => {
      try {
        return await this._callRaw<T>(tool, args);
      } catch (e) {
        if (isBusy(e) && READ_ONLY_RETRY_TOOLS.has(tool)) {
          await sleep(BUSY_RETRY_DELAY_MS);
          return this._callRaw<T>(tool, args);
        }
        throw e;
      }
    });
  }

  /**
   * Liveness probe — calls hydra.control.ping.
   * Returns the ping result or throws on failure.
   */
  async ping(): Promise<Record<string, unknown>> {
    return this.call<Record<string, unknown>>('hydra.control.ping', {});
  }

  /**
   * Typed resume helper — calls hydra.workflow.resume with the validated args.
   * The fixed cockpit envelope is injected server-side; browser never sets it.
   *
   * @param workflow_id - validated against WORKFLOW_ID_RE before calling
   * @param action      - one of the 5 resume actions
   * @param option      - optional argument (e.g. budget amount, squad list)
   */
  async resume(
    workflow_id: string,
    action: string,
    option?: string,
  ): Promise<ResumeResult> {
    const args: Record<string, unknown> = { workflow_id, action };
    if (option !== undefined && option !== '') {
      args['option'] = option;
    }
    return this.call<ResumeResult>('hydra.workflow.resume', args);
  }

  /**
   * Typed launch helper — calls hydra.workflow.launch. The engine decides
   * whether a detached launch is allowed; callers must check the result.
   *
   * @param args - goal, server-minted workflow_id, optional squad and budget
   */
  async launch(args: {
    goal: string;
    workflow_id: string;
    squad?: string;
    budget?: number;
  }): Promise<LaunchToolResult> {
    return this.call<LaunchToolResult>(LAUNCH_TOOL, args);
  }

  /**
   * C5: File a cockpit_write audit envelope to TheEights via hydra.cockpit.audit.
   *
   * SPOOL-SAFE: if TheEights is offline, the Python tool spools the payload
   * locally and returns {ok:true, spooled:true}. This method propagates that
   * result faithfully so the bridge can surface audit:"spooled" to the operator.
   *
   * NEVER THROWS in a way that blocks the caller: any hard failure (child crash,
   * timeout, parse error) is caught, logged, and returns {ok:false}. The caller
   * must proceed with the action even on {ok:false} — the audit is an obligation,
   * not a gate. See COCKPIT-DESIGN.md §2.6 degraded-mode doctrine.
   *
   * The fixed cockpit envelope fields (actor, project, traceId) are supplied
   * by the caller from cockpitEnvelope() — injected server-side, never from
   * browser input (INVARIANT #1).
   *
   * @param envelope  - the fixed server-side cockpit envelope (actor/project/traceId)
   * @param action    - the cockpit write action (e.g. 'launch', 'approve')
   * @param opts      - optional workflow_id, option, detail
   */
  async audit(
    envelope: { actor: string; project: string; traceId: string },
    action: string,
    opts: { workflow_id?: string; option?: string; detail?: string } = {},
  ): Promise<AuditResult> {
    const args: Record<string, unknown> = {
      action,
      actor: envelope.actor,
      project: envelope.project,
      trace_id: envelope.traceId,
    };
    if (opts.workflow_id) args['workflow_id'] = opts.workflow_id;
    if (opts.option) args['option'] = opts.option;
    if (opts.detail) args['detail'] = opts.detail;

    try {
      return await this.call<AuditResult>('hydra.cockpit.audit', args);
    } catch (e) {
      // Child crash, timeout, or parse error — log server-side, return degraded.
      // The caller MUST proceed with the action regardless (audit is not a gate).
      process.stderr.write(
        `[cockpit-bridge] audit degraded: ${String(e instanceof Error ? e.message : e)}\n`,
      );
      return { ok: false, reason: 'audit_client_error' };
    }
  }

  async close(): Promise<void> {
    if (!this.proc) return;
    try {
      this.proc.stdin.end();
      this.proc.kill();
    } catch {
      // ignore errors during shutdown
    }
    this.proc = null;
    this.handshakeComplete = false;
    this.connectPromise = null;
  }

  // --------------------------------------------------------------------------
  // Private helpers (mirror hydra-mem-client.ts exactly)
  // --------------------------------------------------------------------------

  /**
   * ensureConnected — serialises concurrent first calls behind a single
   * in-flight connect promise so no two callers race the handshake.
   *
   * Invariant: when this returns, `this.connected` is true (proc assigned
   * AND handshakeComplete). If connect() throws, connectPromise is cleared so
   * the next call can attempt a fresh connect rather than inheriting the
   * failed promise.
   */
  private async ensureConnected(): Promise<void> {
    if (this.connected) return;
    if (this.connectPromise === null) {
      this.connectPromise = this.connect().catch((err) => {
        // Clear on failure so a subsequent call can retry
        this.connectPromise = null;
        throw err;
      });
    }
    await this.connectPromise;
  }

  private serialize<T>(fn: () => Promise<T>): Promise<T> {
    const run = this.callChain.then(fn, fn) as Promise<T>;
    this.callChain = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  private send(method: string, params: Record<string, unknown>): Promise<unknown> {
    if (!this.proc) {
      return Promise.reject(new HydraControlNotSentError('hydra-control client not connected'));
    }
    const id = this.nextId++;
    const payload = { jsonrpc: '2.0', id, method, params };
    return new Promise((resolve, reject) => {
      this.pending.set(id, {
        resolve,
        reject,
        timer: setTimeout(() => {
          this.pending.delete(id);
          reject(new Error(`hydra-control: timeout waiting for response to ${method} (id=${id})`));
        }, CALL_TIMEOUT_MS),
      });
      this.proc!.stdin.write(JSON.stringify(payload) + '\n');
    });
  }

  private sendWithTimeout(method: string, params: Record<string, unknown>): Promise<unknown> {
    // send() already installs a timeout; this is an alias for clarity
    return this.send(method, params);
  }

  private notify(method: string, params: Record<string, unknown>): void {
    if (!this.proc) return;
    const payload = { jsonrpc: '2.0', method, params };
    this.proc.stdin.write(JSON.stringify(payload) + '\n');
  }

  private _callRaw<T>(tool: string, args: Record<string, unknown>): Promise<T> {
    return this.sendWithTimeout('tools/call', {
      name: tool,
      arguments: { ...args, envelope: hydraEnvelope() },
    }).then((result) => {
      const r = result as { content?: Array<{ text?: string }>; isError?: boolean };
      const text = r.content?.[0]?.text ?? '{}';
      const parsed = JSON.parse(text) as unknown;
      if (r.isError) {
        throw new Error(
          typeof (parsed as { error?: string }).error === 'string'
            ? (parsed as { error: string }).error
            : JSON.stringify(parsed),
        );
      }
      return parsed as T;
    });
  }

  private onChunk(chunk: string): void {
    this.buffer += chunk;
    let idx: number;
    while ((idx = this.buffer.indexOf('\n')) !== -1) {
      const line = this.buffer.slice(0, idx);
      this.buffer = this.buffer.slice(idx + 1);
      if (!line.trim()) continue;
      try {
        const msg = JSON.parse(line) as {
          id?: number;
          result?: unknown;
          error?: { message: string };
        };
        if (typeof msg.id === 'number' && this.pending.has(msg.id)) {
          const handler = this.pending.get(msg.id)!;
          clearTimeout(handler.timer);
          this.pending.delete(msg.id);
          if (msg.error) handler.reject(new Error(msg.error.message));
          else handler.resolve(msg.result);
        }
      } catch {
        /* non-JSON line (e.g. python logging) — skip */
      }
    }
  }
}

/** The bridge's one control-server client (resume, audit and live launch). */
export const sharedHydraControlClient = new HydraControlClient();

const isBusy = (e: unknown): boolean =>
  e instanceof Error && /busy executing a query/i.test(e.message);

const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

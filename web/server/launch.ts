/**
 * web/server/launch.ts
 *
 * Launcher for Hydra workflow runs from the cockpit.
 *
 * LIVE launches (live === true) never spawn a process here. They call
 * hydra.workflow.launch on hydra_control, so the engine's detached-launch gate
 * decides. The result is 'started' only for a complete engine success. It is
 * 'unknown' when the request may have reached the engine but no reply arrived
 * (timeout, child death): the workflow may be running. Everything else is
 * 'refused'. There is no fallback spawn.
 *
 * DRY-RUN launches spawn `python -m hydra_core.cli run` locally, without the
 * live flag. This path is UNGATED because a dry run dispatches nothing:
 *   - Windows: DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP creation flags.
 *   - Fixed argv array — no shell:true, no string interpolation.
 *   - stdin: DEVNULL; stdout+stderr piped to per-workflow log file.
 *
 * SECURITY INVARIANTS:
 *   1. workflow_id is minted SERVER-SIDE (uuid v4). The browser NEVER supplies it.
 *   2. User-supplied values are passed as separate MCP arguments or argv tokens,
 *      never interpolated into a shell string. shell:false is the only mode.
 *   3. Each value is validated against the appropriate alphabet before use:
 *        goal     — non-empty, ≤ 2000 chars, no null bytes.
 *        squads   — comma-separated [a-z0-9-]+ slugs, 1–10 per call.
 *        budgetUsd — positive finite number.
 *      Validation rejects before dispatch; no partial-execution on bad input.
 *   4. Dry-run only: the log directory (~/.hydra/<workflow_id>/) is created
 *      before spawn so output is captured even if the process dies immediately.
 *      A live launch reports the engine's log path verbatim.
 *
 * The caller (index.ts POST /api/launch) has already verified CSRF + nonce.
 * This module does not check CSRF — that is the route handler's responsibility.
 */

import { spawn } from 'node:child_process';
import { mkdirSync, openSync, constants as fsConstants } from 'node:fs';
import { join } from 'node:path';
import { homedir } from 'node:os';
import { randomUUID } from 'node:crypto';
import { findHydraRoot } from './hydra-root.js';
import {
  sharedHydraControlClient,
  HydraControlNotSentError,
  type HydraControlClient,
} from './hydra-control-client.js';

// ---------------------------------------------------------------------------
// Validation alphabets — BYTE-IDENTICAL to hydra_control/server.py
// ---------------------------------------------------------------------------

/**
 * Workflow-id alphabet (identical to _WORKFLOW_ID_RE in server.py and cli.py).
 * The bridge mints the id with randomUUID() (standard uuid4 hyphenated format),
 * which always matches this pattern. The regex is kept here for double-check.
 */
export const WORKFLOW_ID_RE = /^[A-Za-z0-9][A-Za-z0-9\-_]{0,63}$/;

/**
 * Squad slug alphabet: lowercase alphanumeric + hyphen.
 * Squads are internal names like 'engineering', 'creative-ds', 'executive'.
 */
const SQUAD_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;

// ---------------------------------------------------------------------------
// Detach-options builder (exported for unit tests)
// ---------------------------------------------------------------------------

/**
 * Windows creation flags that detach the child from the bridge process group.
 * Numeric constants mirror subprocess.DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
 * in hydra_control/server.py, and are stable across Node versions.
 */
export const DETACHED_PROCESS        = 0x00000008;
export const CREATE_NEW_PROCESS_GROUP = 0x00000200;
export const WINDOWS_DETACH_FLAGS    = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP;

/**
 * Spawn options for a correctly detached child process.
 * Exported so tests can assert the exact options without starting a real process.
 *
 * On win32:
 *   - detached: true  — Node sets the creation flags via its internal path
 *   - windowsHide: true — no console window flickers
 *   - windowsCreationFlags: DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
 *     — ensures the child survives bridge exit and cannot Ctrl-C back to
 *       the parent's console (mirrors _launch_resume in hydra_control/server.py)
 *
 * On POSIX:
 *   - detached: true — puts the child in its own process group / session so it
 *     is not killed when the bridge exits.
 *
 * Both platforms: stdin=ignore, stdout/stderr→logFd (append; survives detach).
 */
export interface DetachOptions {
  cwd: string;
  env: Record<string, string | undefined>;
  stdio: ['ignore', number, number];
  detached: true;
  windowsHide: boolean;
  windowsCreationFlags?: number;
}

export function buildSpawnOptions(
  cwd: string,
  env: Record<string, string | undefined>,
  logFd: number,
): DetachOptions {
  const base: DetachOptions = {
    cwd,
    env,
    stdio: ['ignore', logFd, logFd],
    detached: true,        // true on BOTH platforms — key fix
    windowsHide: true,
  };
  if (process.platform === 'win32') {
    base.windowsCreationFlags = WINDOWS_DETACH_FLAGS;
  }
  return base;
}

// ---------------------------------------------------------------------------
// Spawner injection for tests (production code uses the real spawn)
// ---------------------------------------------------------------------------

export interface SpawnResult {
  pid: number;
}

export type SpawnFn = (
  cmd: string,
  args: string[],
  options: DetachOptions,
) => SpawnResult;

let _spawnerOverride: SpawnFn | null = null;

/** For testing only — inject a fake spawner so no real process is started. */
export function _setSpawnerForTest(fn: SpawnFn | null): void {
  _spawnerOverride = fn;
}

// ---------------------------------------------------------------------------
// Live launcher injection for tests (production uses the shared control client)
// ---------------------------------------------------------------------------

export type LaunchClient = Pick<HydraControlClient, 'launch'>;

let _launchClientOverride: LaunchClient | null = null;

/** For testing only — inject a fake live launcher. */
export function _setLaunchClientForTest(c: LaunchClient | null): void {
  _launchClientOverride = c;
}

// ---------------------------------------------------------------------------
// Input validation
// ---------------------------------------------------------------------------

/** Validation error shape. Thrown on bad input; never after spawn. */
export class LaunchValidationError extends Error {
  constructor(
    message: string,
    public readonly code: string,
  ) {
    super(message);
    this.name = 'LaunchValidationError';
  }
}

function validateGoal(goal: unknown): string {
  if (typeof goal !== 'string' || goal.trim().length === 0) {
    throw new LaunchValidationError('goal must be a non-empty string', 'INVALID_GOAL');
  }
  if (goal.length > 2000) {
    throw new LaunchValidationError('goal must be ≤ 2000 characters', 'INVALID_GOAL');
  }
  if (goal.includes('\0')) {
    throw new LaunchValidationError('goal must not contain null bytes', 'INVALID_GOAL');
  }
  return goal.trim();
}

function validateSquads(squads: unknown): string[] | null {
  if (squads === undefined || squads === null || squads === '') return null;
  if (typeof squads !== 'string') {
    throw new LaunchValidationError('squads must be a comma-separated string of slugs', 'INVALID_SQUADS');
  }
  const parts = squads.split(',').map((s) => s.trim()).filter(Boolean);
  if (parts.length === 0) return null;
  if (parts.length > 10) {
    throw new LaunchValidationError('squads: at most 10 squad slugs per launch', 'INVALID_SQUADS');
  }
  for (const s of parts) {
    if (!SQUAD_SLUG_RE.test(s)) {
      throw new LaunchValidationError(
        `squad slug ${JSON.stringify(s)} is invalid — must match [a-z0-9][a-z0-9-]{0,63}`,
        'INVALID_SQUADS',
      );
    }
  }
  return parts;
}

function validateBudgetUsd(budgetUsd: unknown): number | null {
  if (budgetUsd === undefined || budgetUsd === null) return null;
  const n = typeof budgetUsd === 'number' ? budgetUsd : Number(budgetUsd);
  if (!Number.isFinite(n) || n <= 0) {
    throw new LaunchValidationError(
      'budgetUsd must be a positive finite number',
      'INVALID_BUDGET',
    );
  }
  return n;
}

// ---------------------------------------------------------------------------
// Launch
// ---------------------------------------------------------------------------

export interface LaunchInput {
  goal: unknown;
  squads?: unknown;
  budgetUsd?: unknown;
  live?: unknown;
}

export interface LaunchStarted {
  status: 'started';
  workflow_id: string;
  pid: number;
  log: string;
}

export interface LaunchRefused {
  status: 'refused';
  workflow_id: string;
  error: string;
  reason?: string;
  detail?: string;
  remediation?: string;
}

/** No reply to a request that may have been delivered. Not a refusal. */
export interface LaunchUnknown {
  status: 'unknown';
  workflow_id: string;
  error: 'launch_transport_error';
  detail: string;
}

export type LaunchResult = LaunchStarted | LaunchRefused | LaunchUnknown;

function malformed(workflowId: string, detail: string): LaunchRefused {
  return { status: 'refused', workflow_id: workflowId, error: 'malformed_launch_result', detail };
}

/**
 * Turn the engine's reply into a LaunchResult. 'started' requires every
 * success field to be present and well-formed.
 */
function readLaunchReply(reply: unknown, workflowId: string): LaunchResult {
  if (typeof reply !== 'object' || reply === null) {
    return malformed(workflowId, 'reply is not an object');
  }
  const r = reply as Record<string, unknown>;

  if (r['ok'] === false) {
    if (typeof r['error'] !== 'string') {
      return malformed(workflowId, "field 'error' is missing on an ok:false reply");
    }
    const refused: LaunchRefused = { status: 'refused', workflow_id: workflowId, error: r['error'] };
    for (const key of ['reason', 'detail', 'remediation'] as const) {
      if (r[key] !== undefined) refused[key] = r[key] as string;
    }
    return refused;
  }

  if (r['ok'] !== true) return malformed(workflowId, "field 'ok' is not true");
  if (r['launched'] !== true) return malformed(workflowId, "field 'launched' is not true");
  const pid = r['pid'];
  if (typeof pid !== 'number' || !Number.isInteger(pid) || pid <= 0) {
    return malformed(workflowId, "field 'pid' is not a positive integer");
  }
  const log = r['log'];
  if (typeof log !== 'string' || log.trim() === '') {
    return malformed(workflowId, "field 'log' is not a non-blank string");
  }
  if (r['workflow_id'] !== workflowId) {
    return malformed(workflowId, "field 'workflow_id' does not match the requested id");
  }
  return { status: 'started', workflow_id: workflowId, pid, log };
}

/**
 * Launch a workflow. The workflow_id is minted server-side (uuid v4); the
 * browser never supplies it.
 *
 * Live: asks hydra_control to launch; returns 'started', 'refused' or 'unknown'.
 * Dry-run: spawns a local detached `python -m hydra_core.cli run`.
 *
 * Throws LaunchValidationError on bad input (before any dispatch).
 */
export async function launchWorkflow(input: LaunchInput): Promise<LaunchResult> {
  // --- validate inputs ---
  const goal = validateGoal(input.goal);
  const squads = validateSquads(input.squads);
  const budgetUsd = validateBudgetUsd(input.budgetUsd);
  const live = input.live === true;

  // --- mint workflow id server-side (NEVER from browser) ---
  const workflowId = randomUUID();

  // Validate it satisfies the parity regex (randomUUID always produces standard
  // 8-4-4-4-12 format which matches; this is a belt-and-braces assertion).
  if (!WORKFLOW_ID_RE.test(workflowId)) {
    // Should never happen — randomUUID() always produces a valid uuid4.
    throw new LaunchValidationError(`minted workflow_id ${workflowId} failed validation`, 'INTERNAL');
  }

  // --- live: the engine launches (and gates); this path never spawns ---
  if (live) {
    const client = _launchClientOverride ?? sharedHydraControlClient;
    let reply: unknown;
    try {
      reply = await client.launch({
        goal,
        workflow_id: workflowId,
        ...(squads !== null ? { squad: squads.join(',') } : {}),
        ...(budgetUsd !== null ? { budget: budgetUsd } : {}),
      });
    } catch (e) {
      const cause = e instanceof Error ? e.message : String(e);
      if (e instanceof HydraControlNotSentError) {
        return {
          status: 'refused',
          workflow_id: workflowId,
          error: 'launch_transport_error',
          detail: cause,
        };
      }
      return {
        status: 'unknown',
        workflow_id: workflowId,
        error: 'launch_transport_error',
        detail:
          `launch outcome unknown: the engine may have started workflow ${workflowId}; ` +
          `check its status before retrying (${cause})`,
      };
    }
    return readLaunchReply(reply, workflowId);
  }

  // --- dry-run: prepare log directory ---
  const hydraRoot = findHydraRoot();
  const logDir = join(homedir(), '.hydra', workflowId);
  mkdirSync(logDir, { recursive: true });
  const logPath = join(logDir, 'run.log');

  // Open log file for append (create if not exists); the child inherits the fd.
  const logFd = openSync(logPath, fsConstants.O_WRONLY | fsConstants.O_CREAT | fsConstants.O_APPEND);

  // --- build argv (no shell, no interpolation) ---
  const pythonExe = process.platform === 'win32' ? 'python' : 'python3';
  const argv: string[] = [
    '-m', 'hydra_core.cli',
    'run', goal,
    '--workflow-id', workflowId,
  ];

  if (squads !== null) {
    argv.push('--squad', squads.join(','));
  }

  // budgetUsd is not passed here: a dry run spends nothing.

  const env: Record<string, string | undefined> = {
    ...process.env,
    PYTHONPATH: process.env['PYTHONPATH'] ?? hydraRoot,
    HYDRA_ROOT: hydraRoot,
  };

  // Build the platform-correct detach options once; both the production
  // spawner and any test-injected spawner receive the same options object.
  const spawnOpts = buildSpawnOptions(hydraRoot, env, logFd);

  // Production spawner: uses Node's real spawn() with the detach options.
  // Injected test spawner: receives the same options for assertion.
  const spawner: SpawnFn = _spawnerOverride ?? ((cmd, args, opts) => {
    const child = spawn(cmd, args, opts as Parameters<typeof spawn>[2]);
    // unref() so the bridge's Node event-loop does not wait for the child.
    child.unref();
    return { pid: child.pid ?? 0 };
  });

  const result = spawner(pythonExe, argv, spawnOpts);

  return {
    status: 'started',
    workflow_id: workflowId,
    pid: result.pid,
    log: logPath,
  };
}

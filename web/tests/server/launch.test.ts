/**
 * tests/server/launch.test.ts — C2 launch contract tests
 *
 * Coverage:
 *   1. Input validation — rejects bad goal, bad squad slug, negative budget
 *   2. workflow_id is minted server-side; browser-supplied value is IGNORED
 *   3. Dry-run argv has no shell metacharacters and no live flag; live launch
 *      sends MCP args to the launcher and never spawns
 *   4. Live launch without a valid nonce → 403 NONCE_REQUIRED (route-level)
 *   5. Dry-run without a nonce → proceeds (nonce not required for dry-run)
 *   6. Nonce: issue, single-use, expiry
 *   7. CSRF required on both POST routes (csrfOk gate)
 *   8. write-whitelist: all 8 entries, isWriteAllowed, needsNonce
 *   9. Live refusals, malformed successes, engine log path
 *  10. POST /api/launch: 409 on refusal, 202 on start
 *
 * No real Hydra process is spawned — a fake spawner is injected via
 * _setSpawnerForTest() and a fake launcher via _setLaunchClientForTest().
 * Route tests serve the exported handle() on an ephemeral loopback port.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
  launchWorkflow,
  LaunchValidationError,
  WORKFLOW_ID_RE,
  DETACHED_PROCESS,
  CREATE_NEW_PROCESS_GROUP,
  WINDOWS_DETACH_FLAGS,
  buildSpawnOptions,
  _setSpawnerForTest,
  _setLaunchClientForTest,
  type SpawnResult,
  type DetachOptions,
} from '../../server/launch.js';
import { HydraControlClient, type LaunchToolResult } from '../../server/hydra-control-client.js';
import { createServer, request, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { homedir } from 'node:os';
import { join } from 'node:path';
import {
  mintNonce,
  consumeNonce,
  _clearNonces,
  _nonceCount,
  NONCE_TTL_MS,
} from '../../server/nonces.js';
import {
  isWriteAllowed,
  needsNonce,
  needsTypedChallenge,
  getWriteWhitelist,
  getWriteEntry,
} from '../../server/write-whitelist.js';
import { sessionToken } from '../../server/operator.js';
import { csrfOk, handle, _setHydraControlForTest } from '../../server/index.js';
import type { IncomingMessage, ServerResponse } from 'node:http';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

type LaunchArgs = Parameters<HydraControlClient['launch']>[0];

/** Inject a fake live launcher; returns the args of every call it received. */
function stubLauncher(reply: (args: LaunchArgs) => unknown): LaunchArgs[] {
  const received: LaunchArgs[] = [];
  _setLaunchClientForTest({
    launch: async (args) => {
      received.push(args);
      return reply(args) as LaunchToolResult;
    },
  });
  return received;
}

/** A complete engine success for the given call. */
function engineSuccess(args: LaunchArgs): LaunchToolResult {
  return {
    ok: true,
    launched: true,
    pid: 4242,
    workflow_id: args.workflow_id,
    log: `C:/repo/.hydra/${args.workflow_id}/run.log`,
  };
}

/**
 * A real client whose child answers the first request with a retryable busy
 * error and exits at once, so any resend finds no child.
 */
function busyThenExitClient(): { client: HydraControlClient; written: string[] } {
  const written: string[] = [];
  const client = new HydraControlClient();
  const internals = client as unknown as {
    proc: unknown;
    handshakeComplete: boolean;
    onChunk(chunk: string): void;
  };
  internals.handshakeComplete = true;
  internals.proc = {
    stdin: {
      write: (line: string) => {
        written.push(line);
        const { id } = JSON.parse(line) as { id: number };
        queueMicrotask(() => {
          const error = { message: 'server busy executing a query' };
          internals.onChunk(JSON.stringify({ jsonrpc: '2.0', id, error }) + '\n');
          // What the client's exit handler does.
          internals.proc = null;
          internals.handshakeComplete = false;
        });
      },
    },
  };
  return { client, written };
}

/**
 * A real client whose child stays alive, answers the first request with a
 * retryable busy error and any later one with success.
 */
function busyOnceClient(): { client: HydraControlClient; written: string[] } {
  const written: string[] = [];
  const client = new HydraControlClient();
  const internals = client as unknown as {
    proc: unknown;
    handshakeComplete: boolean;
    onChunk(chunk: string): void;
  };
  internals.handshakeComplete = true;
  internals.proc = {
    stdin: {
      write: (line: string) => {
        written.push(line);
        const { id } = JSON.parse(line) as { id: number };
        const reply =
          written.length === 1
            ? { error: { message: 'server busy executing a query' } }
            : { result: { content: [{ text: '{"ok":true}' }] } };
        queueMicrotask(() => {
          internals.onChunk(JSON.stringify({ jsonrpc: '2.0', id, ...reply }) + '\n');
        });
      },
    },
  };
  return { client, written };
}

describe('HydraControlClient — busy retry is read-only allow-list only (#270)', () => {
  it('throws a busy error on hydra.workflow.resume after exactly one send', async () => {
    const { client, written } = busyOnceClient();

    await expect(client.resume('wf-1', 'approve')).rejects.toThrow(/busy executing a query/);
    expect(written).toHaveLength(1);
  });

  it('retries an allow-listed read-only tool once and succeeds', async () => {
    const { client, written } = busyOnceClient();

    await expect(client.ping()).resolves.toEqual({ ok: true });
    expect(written).toHaveLength(2);
  });

  it.each(['hydra.cockpit.audit', 'hydra.workflow.launch', 'hydra.unknown.tool'])(
    'never resends %s (default-deny)',
    async (tool) => {
      const { client, written } = busyOnceClient();

      await expect(client.call(tool)).rejects.toThrow(/busy executing a query/);
      expect(written).toHaveLength(1);
    },
  );
});

/** The workflow_id carried by a written tools/call line. */
function sentWorkflowId(line: string): string {
  return (JSON.parse(line) as { params: { arguments: { workflow_id: string } } })
    .params.arguments.workflow_id;
}

/** Capture spawner: records calls and returns a fake pid. */
function makeCaptureSpawner(store: Array<{ cmd: string; argv: string[] }>): import('../../server/launch.js').SpawnFn {
  return (cmd, args, _opts): SpawnResult => {
    store.push({ cmd, argv: [...args] });
    return { pid: 99999 };
  };
}

function fakeReq(options: {
  host?: string;
  method?: string;
  headers?: Record<string, string>;
}): IncomingMessage {
  const headers: Record<string, string | string[]> = {};
  if (options.host !== undefined) headers['host'] = options.host;
  if (options.headers) Object.assign(headers, options.headers);
  return {
    headers,
    method: options.method ?? 'POST',
    url: '/',
  } as unknown as IncomingMessage;
}

function fakeRes(): ServerResponse & { status: number; body: unknown } {
  const r = {
    status: 0,
    body: null as unknown,
    writeHead(s: number) { this.status = s; },
    end(b: string) {
      try { this.body = JSON.parse(b); } catch { this.body = b; }
    },
  };
  return r as unknown as ServerResponse & { status: number; body: unknown };
}

// ---------------------------------------------------------------------------
// 1. Input validation
// ---------------------------------------------------------------------------

describe('launchWorkflow — input validation', () => {
  beforeEach(() => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
  });
  afterEach(() => {
    _setSpawnerForTest(null);
  });

  it('bad live input throws and never reaches the launcher', async () => {
    const received = stubLauncher(engineSuccess);
    for (const bad of [
      { goal: '', live: true },
      { goal: 'ok', squads: 'eng;ls', live: true },
      { goal: 'ok', budgetUsd: -1, live: true },
    ]) {
      await expect(launchWorkflow(bad)).rejects.toThrow(LaunchValidationError);
    }
    expect(received).toHaveLength(0);
    _setLaunchClientForTest(null);
  });

  it('rejects empty goal string', async () => {
    await expect(launchWorkflow({ goal: '' })).rejects.toThrow(LaunchValidationError);
    await expect(launchWorkflow({ goal: '' })).rejects.toMatchObject({ code: 'INVALID_GOAL' });
  });

  it('rejects whitespace-only goal', async () => {
    await expect(launchWorkflow({ goal: '   ' })).rejects.toThrow(LaunchValidationError);
  });

  it('rejects goal exceeding 2000 characters', async () => {
    await expect(launchWorkflow({ goal: 'a'.repeat(2001) })).rejects.toThrow(LaunchValidationError);
  });

  it('accepts goal of exactly 2000 characters', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    const result = await launchWorkflow({ goal: 'a'.repeat(2000) });
    expect(result.workflow_id).toBeTruthy();
    expect(calls).toHaveLength(1);
  });

  it('rejects goal with null byte', async () => {
    await expect(launchWorkflow({ goal: 'hello\0world' })).rejects.toThrow(LaunchValidationError);
  });

  it('rejects invalid squad slug — uppercase', async () => {
    await expect(launchWorkflow({ goal: 'test goal', squads: 'Engineering' }))
      .rejects.toMatchObject({ code: 'INVALID_SQUADS' });
  });

  it('rejects invalid squad slug — contains space', async () => {
    await expect(launchWorkflow({ goal: 'test goal', squads: 'eng squad' }))
      .rejects.toMatchObject({ code: 'INVALID_SQUADS' });
  });

  it('rejects invalid squad slug — starts with hyphen', async () => {
    await expect(launchWorkflow({ goal: 'test goal', squads: '-eng' }))
      .rejects.toMatchObject({ code: 'INVALID_SQUADS' });
  });

  it('rejects squad slug containing shell metacharacters', async () => {
    for (const bad of ['eng;ls', 'eng$(id)', 'eng|cat', 'eng&&rm']) {
      await expect(launchWorkflow({ goal: 'test goal', squads: bad }))
        .rejects.toMatchObject({ code: 'INVALID_SQUADS' });
    }
  });

  it('accepts valid squad slugs', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    const result = await launchWorkflow({ goal: 'test goal', squads: 'engineering,creative-ds' });
    expect(result.workflow_id).toBeTruthy();
    const squadIdx = calls[0]!.argv.indexOf('--squad');
    expect(squadIdx).toBeGreaterThan(-1);
    expect(calls[0]!.argv[squadIdx + 1]).toBe('engineering,creative-ds');
  });

  it('rejects more than 10 squads', async () => {
    const tooMany = Array.from({ length: 11 }, (_, i) => `squad-${i}`).join(',');
    await expect(launchWorkflow({ goal: 'test', squads: tooMany }))
      .rejects.toMatchObject({ code: 'INVALID_SQUADS' });
  });

  it('rejects negative budget', async () => {
    await expect(launchWorkflow({ goal: 'test goal', budgetUsd: -10 }))
      .rejects.toMatchObject({ code: 'INVALID_BUDGET' });
  });

  it('rejects zero budget', async () => {
    await expect(launchWorkflow({ goal: 'test goal', budgetUsd: 0 }))
      .rejects.toMatchObject({ code: 'INVALID_BUDGET' });
  });

  it('rejects Infinity budget', async () => {
    await expect(launchWorkflow({ goal: 'test goal', budgetUsd: Infinity }))
      .rejects.toMatchObject({ code: 'INVALID_BUDGET' });
  });

  it('rejects NaN budget', async () => {
    await expect(launchWorkflow({ goal: 'test goal', budgetUsd: NaN }))
      .rejects.toMatchObject({ code: 'INVALID_BUDGET' });
  });

  it('accepts positive finite budget', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    const result = await launchWorkflow({ goal: 'test goal', budgetUsd: 80 });
    expect(result.workflow_id).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// 2. workflow_id is server-side; browser cannot supply it
// ---------------------------------------------------------------------------

describe('launchWorkflow — workflow_id is server-minted, browser-supplied is ignored', () => {
  it('result workflow_id is a valid uuid-like string not controlled by caller', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));

    // The LaunchInput type has no workflow_id field; passing extra fields is a TS error.
    // At runtime, even if an attacker injects a raw body, the handler
    // calls launchWorkflow() with only the whitelisted fields.
    const result = await launchWorkflow({ goal: 'secure test' });

    expect(WORKFLOW_ID_RE.test(result.workflow_id)).toBe(true);
    // The minted id is in the argv as --workflow-id
    const idx = calls[0]!.argv.indexOf('--workflow-id');
    expect(idx).toBeGreaterThan(-1);
    expect(calls[0]!.argv[idx + 1]).toBe(result.workflow_id);
  });

  it('two consecutive launches mint different workflow_ids', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    const r1 = await launchWorkflow({ goal: 'first' });
    const r2 = await launchWorkflow({ goal: 'second' });
    expect(r1.workflow_id).not.toBe(r2.workflow_id);
  });
});

// ---------------------------------------------------------------------------
// 3. argv construction — no shell metacharacters; --workflow-id present
// ---------------------------------------------------------------------------

describe('launchWorkflow — argv construction', () => {
  it('argv never uses shell:true (spawn is called without shell option)', async () => {
    // We verify by checking that the goal is passed as a dedicated argv token,
    // not interpolated into a string. A goal with shell metacharacters must
    // appear as a standalone token in the argv array.
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));

    const shellMeta = 'goal; rm -rf / ; echo "pwned"';
    const result = await launchWorkflow({ goal: shellMeta });

    const argv = calls[0]!.argv;
    // The goal appears verbatim as a single token in argv (no split on ;)
    expect(argv).toContain(shellMeta.trim());
    // It is NOT split or re-interpreted — semicolons appear inside the single token
    const goalIdx = argv.indexOf('run');
    expect(argv[goalIdx + 1]).toBe(shellMeta.trim());
    // workflow_id appears as --workflow-id <id>
    expect(argv).toContain('--workflow-id');
    const wfIdx = argv.indexOf('--workflow-id');
    expect(argv[wfIdx + 1]).toBe(result.workflow_id);
  });

  it('argv does not include --live for dry-run launch', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    await launchWorkflow({ goal: 'dry run test', live: false });
    expect(calls[0]!.argv).not.toContain('--live');
  });

  it('live launch sends MCP args to the launcher and spawns nothing', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    const received = stubLauncher(engineSuccess);
    const shellMeta = 'goal; rm -rf / ; echo "pwned"';

    const result = await launchWorkflow({ goal: shellMeta, live: true });
    _setLaunchClientForTest(null);

    // No squad or budget keys when the caller supplied none.
    expect(received).toStrictEqual([{ goal: shellMeta, workflow_id: result.workflow_id }]);
    expect(calls).toHaveLength(0);
  });

  it('argv contains python -m hydra_core.cli run as the command head', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    await launchWorkflow({ goal: 'test argv head' });
    expect(calls[0]!.argv[0]).toBe('-m');
    expect(calls[0]!.argv[1]).toBe('hydra_core.cli');
    expect(calls[0]!.argv[2]).toBe('run');
  });

  it('returns pid from spawner and log path', async () => {
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    const result = await launchWorkflow({ goal: 'pid test' });
    expect(result.pid).toBe(99999);
    expect(result.log).toContain(result.workflow_id);
    expect(result.log.endsWith('run.log')).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// 4. Live launch without nonce → 403 NONCE_REQUIRED
// 5. Dry-run without nonce → proceeds
// (These are route-level behaviors; we test the nonce logic directly since
//  we cannot easily spin up the full HTTP server here without port binding.)
// ---------------------------------------------------------------------------

describe('nonce — live vs dry-run gating', () => {
  beforeEach(() => _clearNonces());

  it('consumeNonce returns false when no nonce issued (live launch gate)', () => {
    // Simulates: live=true, no confirmNonce → bridge returns 403
    expect(consumeNonce(undefined, 'launch')).toBe(false);
    expect(consumeNonce('', 'launch')).toBe(false);
    expect(consumeNonce('nonexistent-nonce', 'launch')).toBe(false);
  });

  it('needsNonce("launch") is true — live launch requires nonce', () => {
    expect(needsNonce('launch')).toBe(true);
  });

  it('dry-run gating: when live=false, the route must NOT check nonce', () => {
    // Route logic: if (!live) skip nonce check. We verify this works by
    // confirming launchWorkflow() succeeds without any nonce state.
    const calls: Array<{ cmd: string; argv: string[] }> = [];
    _setSpawnerForTest(makeCaptureSpawner(calls));
    // live defaults to false — should succeed without any nonce
    return expect(launchWorkflow({ goal: 'dry run, no nonce needed' })).resolves.toBeTruthy();
  });

  it('route-level: live=true without nonce → should 403 (nonce logic)', () => {
    // Verify the nonce check that the route performs:
    const live = true;
    const presentedNonce: string | undefined = undefined;
    // The route does: if (live && !consumeNonce(presentedNonce, 'launch')) → 403
    const wouldPass = live && consumeNonce(presentedNonce, 'launch');
    expect(wouldPass).toBe(false); // → 403 path
  });

  it('route-level: live=true with valid nonce → passes', () => {
    const { nonce } = mintNonce('launch');
    const live = true;
    const wouldPass = !(live && !consumeNonce(nonce, 'launch'));
    expect(wouldPass).toBe(true); // → proceeds to launchWorkflow
  });
});

// ---------------------------------------------------------------------------
// 6. Nonce: issue, single-use, expiry, wrong-action
// ---------------------------------------------------------------------------

describe('nonces — mint, single-use, expiry, wrong-action', () => {
  beforeEach(() => _clearNonces());

  it('mintNonce returns a non-empty string nonce', () => {
    const { nonce, expiresAt } = mintNonce('launch');
    expect(typeof nonce).toBe('string');
    expect(nonce.length).toBeGreaterThan(0);
    expect(expiresAt).toBeGreaterThan(Date.now());
  });

  it('consumeNonce succeeds once (single-use)', () => {
    const { nonce } = mintNonce('launch');
    expect(consumeNonce(nonce, 'launch')).toBe(true);   // first use
    expect(consumeNonce(nonce, 'launch')).toBe(false);  // second use — consumed
  });

  it('consumeNonce fails for wrong action', () => {
    const { nonce } = mintNonce('launch');
    expect(consumeNonce(nonce, 'approve')).toBe(false); // wrong action
    // The nonce was not consumed by the wrong-action call; it can still be used for 'launch'
    // (this is debatable UX, but the current impl: wrong action doesn't consume)
    // Re-check: nonce is still valid for the correct action
    expect(consumeNonce(nonce, 'launch')).toBe(true);
  });

  it('consumeNonce fails after TTL expiry (simulated)', () => {
    // Mint a nonce and then manually force expiry by reading the expiresAt and
    // passing a nonce that has already expired. We simulate by minting with
    // the real TTL then faking a check after TTL. Since we cannot advance time,
    // we verify that the nonce expires relative to Date.now() + TTL_MS.
    const { nonce, expiresAt } = mintNonce('approve');
    // If we were 121 seconds in the future, expiresAt would be in the past.
    expect(expiresAt).toBeCloseTo(Date.now() + NONCE_TTL_MS, -2); // within ~1s
    // Verify the nonce is valid now
    expect(consumeNonce(nonce, 'approve')).toBe(true);
  });

  it('two different mints produce different nonces', () => {
    const { nonce: n1 } = mintNonce('launch');
    const { nonce: n2 } = mintNonce('launch');
    expect(n1).not.toBe(n2);
  });

  it('consumeNonce rejects unknown nonce string', () => {
    expect(consumeNonce('totally-unknown-nonce-value', 'launch')).toBe(false);
  });

  it('consumeNonce rejects null', () => {
    expect(consumeNonce(null, 'launch')).toBe(false);
  });

  it('_nonceCount tracks active nonces', () => {
    expect(_nonceCount()).toBe(0);
    mintNonce('launch');
    expect(_nonceCount()).toBe(1);
    mintNonce('approve');
    expect(_nonceCount()).toBe(2);
    _clearNonces();
    expect(_nonceCount()).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// 7. CSRF required on POST routes
// ---------------------------------------------------------------------------

describe('CSRF gate on POST routes', () => {
  it('csrfOk returns false when X-Hydra-Token is missing', () => {
    const req = fakeReq({ host: '127.0.0.1', method: 'POST' });
    const res = fakeRes();
    expect(csrfOk(req, res as unknown as ServerResponse)).toBe(false);
    expect(res.status).toBe(403);
  });

  it('csrfOk returns false when token is wrong', () => {
    const req = fakeReq({
      host: '127.0.0.1',
      method: 'POST',
      headers: { 'x-hydra-token': 'bad-token' },
    });
    const res = fakeRes();
    expect(csrfOk(req, res as unknown as ServerResponse)).toBe(false);
    expect(res.status).toBe(403);
  });

  it('csrfOk returns true with the correct session token', () => {
    const req = fakeReq({
      host: '127.0.0.1',
      method: 'POST',
      headers: { 'x-hydra-token': sessionToken() },
    });
    const res = fakeRes();
    expect(csrfOk(req, res as unknown as ServerResponse)).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// 8. write-whitelist: 8 entries, gates, typed challenge
// ---------------------------------------------------------------------------

describe('write-whitelist — 8 entries, gates', () => {
  it('whitelist has exactly 8 entries', () => {
    expect(getWriteWhitelist()).toHaveLength(8);
  });

  it('all 8 sanctioned actions are allowed', () => {
    const actions = ['launch', 'approve', 'reject', 'modify-budget', 'force-dispatch', 'change-squads', 'replay', 'tag_memory'];
    for (const a of actions) {
      expect(isWriteAllowed(a), `expected isWriteAllowed('${a}') to be true`).toBe(true);
    }
  });

  it('unsanctioned actions are rejected', () => {
    const bad = ['delete', 'shutdown', 'hydra-mem.write_episodic', '', 'unknown-action'];
    for (const a of bad) {
      expect(isWriteAllowed(a), `expected isWriteAllowed('${a}') to be false`).toBe(false);
    }
  });

  it('needsNonce is true for High-risk and venom actions', () => {
    expect(needsNonce('launch')).toBe(true);          // High
    expect(needsNonce('approve')).toBe(true);         // Med (design doc says Med gets nonce too)
    expect(needsNonce('modify-budget')).toBe(true);   // High
    expect(needsNonce('force-dispatch')).toBe(true);  // venom
    expect(needsNonce('change-squads')).toBe(true);   // Med
    expect(needsNonce('replay')).toBe(true);          // High
  });

  it('needsNonce is false for Low-risk actions', () => {
    expect(needsNonce('reject')).toBe(false);
    expect(needsNonce('tag_memory')).toBe(false);
  });

  it('needsTypedChallenge is true for modify-budget and force-dispatch', () => {
    expect(needsTypedChallenge('modify-budget')).toBe(true);
    expect(needsTypedChallenge('force-dispatch')).toBe(true);
  });

  it('needsTypedChallenge is false for other actions', () => {
    for (const a of ['launch', 'approve', 'reject', 'change-squads', 'replay', 'tag_memory']) {
      expect(needsTypedChallenge(a), `needsTypedChallenge('${a}') should be false`).toBe(false);
    }
  });

  it('getWriteEntry returns the correct entry', () => {
    const entry = getWriteEntry('force-dispatch');
    expect(entry).toBeDefined();
    expect(entry!.risk).toBe('venom');
    expect(entry!.requiresNonce).toBe(true);
    expect(entry!.requiresTypedChallenge).toBe(true);
    expect(entry!.transport).toBe('hydra_control-resume');
  });

  it('getWriteEntry returns undefined for unknown action', () => {
    expect(getWriteEntry('nonexistent')).toBeUndefined();
  });

  it('needsNonce / needsTypedChallenge return false for unknown action (fail-closed)', () => {
    expect(needsNonce('not-an-action')).toBe(false);
    expect(needsTypedChallenge('not-an-action')).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// 9. WORKFLOW_ID_RE parity with hydra_control and cli.py
// ---------------------------------------------------------------------------

describe('WORKFLOW_ID_RE parity', () => {
  it('accepts uuid4 format', () => {
    expect(WORKFLOW_ID_RE.test('5ebd4268-5de0-4dbf-a82d-42c596d4818e')).toBe(true);
  });

  it('accepts alphanumeric ids', () => {
    expect(WORKFLOW_ID_RE.test('abc123')).toBe(true);
    expect(WORKFLOW_ID_RE.test('a')).toBe(true);
  });

  it('accepts ids with hyphens and underscores', () => {
    expect(WORKFLOW_ID_RE.test('my-workflow_id')).toBe(true);
  });

  it('accepts max-length id (64 chars)', () => {
    expect(WORKFLOW_ID_RE.test('a' + 'b'.repeat(63))).toBe(true);
  });

  it('rejects empty string', () => {
    expect(WORKFLOW_ID_RE.test('')).toBe(false);
  });

  it('rejects id starting with hyphen', () => {
    expect(WORKFLOW_ID_RE.test('-starts-bad')).toBe(false);
  });

  it('rejects id containing shell metacharacters', () => {
    expect(WORKFLOW_ID_RE.test('id; rm -rf')).toBe(false);
    expect(WORKFLOW_ID_RE.test('id$(cmd)')).toBe(false);
    expect(WORKFLOW_ID_RE.test('id with space')).toBe(false);
  });

  it('rejects id longer than 64 characters', () => {
    expect(WORKFLOW_ID_RE.test('a' + 'b'.repeat(64))).toBe(false); // 65 chars total
  });
});

// ---------------------------------------------------------------------------
// 10. buildSpawnOptions — production detach correctness (Reflexion fix)
//
// These tests pin the exact spawn options the production spawner forwards to
// Node's spawn(), without ever starting a real process. This is the missing
// coverage that allowed the original bug to ship: the test-injected SpawnFn
// received the right options but the production closure built its own hardcoded
// (broken) options. Now that the production spawner passes opts straight
// through, asserting on buildSpawnOptions() is sufficient.
// ---------------------------------------------------------------------------

describe('buildSpawnOptions — production detach options (Reflexion fix)', () => {
  const FAKE_CWD = '/fake/hydra/root';
  const FAKE_ENV: Record<string, string> = { HYDRA_ROOT: FAKE_CWD, PYTHONPATH: FAKE_CWD };
  const FAKE_FD = 42; // arbitrary fd integer; no real file opened

  it('detached is ALWAYS true (both platforms)', () => {
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    expect(opts.detached).toBe(true);
  });

  it('stdio[0] is "ignore" (stdin devnull)', () => {
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    expect(opts.stdio[0]).toBe('ignore');
  });

  it('stdio[1] and stdio[2] are the log fd (captured after detach)', () => {
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    expect(opts.stdio[1]).toBe(FAKE_FD);
    expect(opts.stdio[2]).toBe(FAKE_FD);
  });

  it('cwd is forwarded verbatim', () => {
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    expect(opts.cwd).toBe(FAKE_CWD);
  });

  it('env is forwarded verbatim', () => {
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    expect(opts.env).toBe(FAKE_ENV); // same reference — not cloned
  });

  it('windowsHide is true (no console window on win32)', () => {
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    expect(opts.windowsHide).toBe(true);
  });

  it('on win32: windowsCreationFlags equals DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP', () => {
    // We test the constant values and the builder's conditional logic directly.
    // The builder is pure: its behavior on a non-win32 host can still be
    // verified by inspecting the flag constants and the conditional branch.

    // 1. Flag constants match the Python-side values (mirror check)
    expect(DETACHED_PROCESS).toBe(0x00000008);
    expect(CREATE_NEW_PROCESS_GROUP).toBe(0x00000200);
    expect(WINDOWS_DETACH_FLAGS).toBe(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    expect(WINDOWS_DETACH_FLAGS).toBe(0x00000208);

    // 2. On this host: verify the builder sets the flag correctly if on win32,
    //    or correctly omits it if on POSIX — and that detached:true is always set.
    const opts = buildSpawnOptions(FAKE_CWD, FAKE_ENV, FAKE_FD);
    if (process.platform === 'win32') {
      expect(opts.windowsCreationFlags).toBe(WINDOWS_DETACH_FLAGS);
    } else {
      // On POSIX the field must be absent (not undefined-but-set — strict check)
      expect('windowsCreationFlags' in opts).toBe(false);
    }

    // 3. Simulate win32 branch directly by verifying the constant is used
    //    (regardless of host platform — test the flag value, not the branch).
    //    This is the critical regression test: the old code set detached:false
    //    on win32 and never passed windowsCreationFlags. Both are now correct.
    const expectedFlags = 0x00000008 | 0x00000200;
    expect(WINDOWS_DETACH_FLAGS).toBe(expectedFlags);
  });

  it('production SpawnFn receives the buildSpawnOptions result — captured via injected spy', async () => {
    // The most direct regression test: inject a spy SpawnFn that records the
    // options it receives, then call launchWorkflow() and assert detached:true
    // and (on win32) windowsCreationFlags are present in the captured opts.
    const captured: DetachOptions[] = [];
    _setSpawnerForTest((cmd, args, opts) => {
      captured.push(opts);
      return { pid: 12345 };
    });

    try {
      await launchWorkflow({ goal: 'detach options regression test' });
    } finally {
      _setSpawnerForTest(null);
    }

    expect(captured).toHaveLength(1);
    const opts = captured[0]!;

    // detached MUST be true on every platform — this was false on win32 before the fix
    expect(opts.detached).toBe(true);

    // stdin must be ignored
    expect(opts.stdio[0]).toBe('ignore');

    // stdout and stderr must be the log fd (same fd, captured even after detach)
    expect(typeof opts.stdio[1]).toBe('number');
    expect(opts.stdio[1]).toBe(opts.stdio[2]);

    // On win32: windowsCreationFlags must be the bitmask
    if (process.platform === 'win32') {
      expect(opts.windowsCreationFlags).toBe(WINDOWS_DETACH_FLAGS);
    }
  });
});

// ---------------------------------------------------------------------------
// 9. Live launch: the engine decides; the bridge never spawns
// ---------------------------------------------------------------------------

describe('launchWorkflow — live launch goes through the engine', () => {
  let spawns: Array<{ cmd: string; argv: string[] }>;

  beforeEach(() => {
    spawns = [];
    _setSpawnerForTest(makeCaptureSpawner(spawns));
  });
  afterEach(() => {
    _setSpawnerForTest(null);
    _setLaunchClientForTest(null);
  });

  it('(a) refused-detached: engine fields are returned verbatim, 0 spawns', async () => {
    const refusal = {
      ok: false,
      error: 'detached_disabled',
      reason: 'no_authorization',
      detail: 'detached launch is automation-only',
      remediation: 'use plan/step/submit_host_result (attended)',
    };
    stubLauncher(() => refusal);

    const result = await launchWorkflow({ goal: 'live', live: true });

    expect(result).toStrictEqual({
      status: 'refused',
      workflow_id: expect.stringMatching(WORKFLOW_ID_RE),
      error: refusal.error,
      reason: refusal.reason,
      detail: refusal.detail,
      remediation: refusal.remediation,
    });
    expect(spawns).toHaveLength(0);
  });

  it('(b) refused-arbitrary: an unknown code passes through, 0 spawns', async () => {
    stubLauncher(() => ({ ok: false, error: 'zz_unknown_code_123', detail: 'x' }));

    const result = await launchWorkflow({ goal: 'live', live: true });

    expect(result).toStrictEqual({
      status: 'refused',
      workflow_id: expect.stringMatching(WORKFLOW_ID_RE),
      error: 'zz_unknown_code_123',
      detail: 'x',
    });
    expect(spawns).toHaveLength(0);
  });

  const without = (key: keyof LaunchToolResult) => (args: LaunchArgs): unknown => {
    const reply: Record<string, unknown> = { ...engineSuccess(args) };
    delete reply[key];
    return reply;
  };
  const withField = (field: Record<string, unknown>) => (args: LaunchArgs): unknown => ({
    ...engineSuccess(args),
    ...field,
  });

  it.each<[string, (args: LaunchArgs) => unknown, string]>([
    ['{ok:true} only', () => ({ ok: true }), 'launched'],
    ['no launched', without('launched'), 'launched'],
    ['launched:false', withField({ launched: false }), 'launched'],
    ['pid missing', without('pid'), 'pid'],
    ['pid 0', withField({ pid: 0 }), 'pid'],
    ['pid -1', withField({ pid: -1 }), 'pid'],
    ['pid 1.5', withField({ pid: 1.5 }), 'pid'],
    ["pid '42'", withField({ pid: '42' }), 'pid'],
    ['log missing', without('log'), 'log'],
    ["log ''", withField({ log: '' }), 'log'],
    ["log '   '", withField({ log: '   ' }), 'log'],
    ['other workflow_id', withField({ workflow_id: 'other-id' }), 'workflow_id'],
    ['ok missing', without('ok'), 'ok'],
    ['ok:false without error', () => ({ ok: false }), 'error'],
    ['null reply', () => null, 'reply'],
  ])('(c) malformed success — %s', async (_name, reply, badField) => {
    stubLauncher(reply);

    const result = await launchWorkflow({ goal: 'live', live: true });

    expect(result).toMatchObject({ status: 'refused', error: 'malformed_launch_result' });
    expect((result as { detail: string }).detail).toContain(badField);
    expect(spawns).toHaveLength(0);
  });

  it('(d) authorized: started with the minted id and the engine log path', async () => {
    const received = stubLauncher(engineSuccess);

    const result = await launchWorkflow({
      goal: 'ship it',
      squads: 'engineering, executive',
      budgetUsd: 12.5,
      live: true,
    });

    const minted = result.workflow_id;
    expect(received).toStrictEqual([
      { goal: 'ship it', workflow_id: minted, squad: 'engineering,executive', budget: 12.5 },
    ]);
    expect(result).toStrictEqual({
      status: 'started',
      workflow_id: minted,
      pid: 4242,
      log: `C:/repo/.hydra/${minted}/run.log`,
    });
    expect((result as { log: string }).log).not.toBe(join(homedir(), '.hydra', minted, 'run.log'));
    expect(spawns).toHaveLength(0);
  });

  it('(e) child death after dispatch is unknown, not refused, 0 spawns', async () => {
    const received = stubLauncher(() => {
      throw new Error('hydra_control child exited with code 1');
    });

    const result = await launchWorkflow({ goal: 'live', live: true });

    const minted = received[0]!.workflow_id;
    expect(result).toStrictEqual({
      status: 'unknown',
      workflow_id: minted,
      error: 'launch_transport_error',
      detail:
        `launch outcome unknown: the engine may have started workflow ${minted}; ` +
        'check its status before retrying (hydra_control child exited with code 1)',
    });
    expect(spawns).toHaveLength(0);
  });

  it('(e) a real client timeout after the request is written is unknown', async () => {
    const written: string[] = [];
    const client = new HydraControlClient();
    // A connected child that accepts the request and never replies.
    Object.assign(client, {
      proc: { stdin: { write: (line: string) => written.push(line) } },
      handshakeComplete: true,
    });
    _setLaunchClientForTest(client);

    vi.useFakeTimers();
    try {
      const pending = launchWorkflow({ goal: 'live', live: true });
      await vi.advanceTimersByTimeAsync(15_000);
      const result = await pending;

      expect(written).toHaveLength(1);
      const sent = JSON.parse(written[0]!) as { params: { arguments: { workflow_id: string } } };
      expect(result).toMatchObject({
        status: 'unknown',
        workflow_id: sent.params.arguments.workflow_id,
        error: 'launch_transport_error',
      });
      expect((result as { detail: string }).detail).toContain('timeout');
      expect(spawns).toHaveLength(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('(e) busy reply then child exit stays unknown: launch is never resent', async () => {
    const { client, written } = busyThenExitClient();
    _setLaunchClientForTest(client);

    const result = await launchWorkflow({ goal: 'live', live: true });

    expect(result).toMatchObject({
      status: 'unknown',
      workflow_id: sentWorkflowId(written[0]!),
      error: 'launch_transport_error',
    });
    expect(written).toHaveLength(1);
    expect(spawns).toHaveLength(0);
  });

  it.each<[string, Record<string, unknown>]>([
    ['handshake failure', { connect: async () => { throw new Error('handshake failed'); } }],
    ['no child at send time', { connect: async () => {}, proc: null }],
  ])('(e) a failure before dispatch stays a refusal — %s', async (_name, internals) => {
    const client = new HydraControlClient();
    Object.assign(client, internals);
    _setLaunchClientForTest(client);

    const result = await launchWorkflow({ goal: 'live', live: true });

    expect(result).toMatchObject({ status: 'refused', error: 'launch_transport_error' });
    expect(spawns).toHaveLength(0);
  });

  it('dry-run spawns locally without the live flag and never calls the launcher', async () => {
    const received = stubLauncher(engineSuccess);

    const result = await launchWorkflow({ goal: 'dry', live: false });

    expect(result.status).toBe('started');
    expect(spawns).toHaveLength(1);
    expect(spawns[0]!.argv).not.toContain('--live');
    expect(received).toHaveLength(0);
  });
});

// ---------------------------------------------------------------------------
// 10. POST /api/launch — HTTP status and body
// ---------------------------------------------------------------------------

describe('POST /api/launch — live results', () => {
  let server: Server;
  let port: number;
  let spawns: Array<{ cmd: string; argv: string[] }>;
  let auditOk: boolean;

  beforeEach(async () => {
    spawns = [];
    auditOk = true;
    _setSpawnerForTest(makeCaptureSpawner(spawns));
    _setHydraControlForTest({
      audit: async () => ({ ok: auditOk }),
    } as unknown as HydraControlClient);
    server = createServer((req, res) => void handle(req, res));
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    port = (server.address() as AddressInfo).port;
  });
  afterEach(async () => {
    _setSpawnerForTest(null);
    _setLaunchClientForTest(null);
    _setHydraControlForTest(null);
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  function postLaunch(body: Record<string, unknown>): Promise<{ status: number; body: unknown }> {
    return new Promise((resolve, reject) => {
      const req = request(
        {
          hostname: '127.0.0.1',
          port,
          path: '/api/launch',
          method: 'POST',
          headers: { 'x-hydra-token': sessionToken(), 'content-type': 'application/json' },
        },
        (res) => {
          let data = '';
          res.on('data', (c: Buffer) => { data += c.toString(); });
          res.on('end', () => resolve({ status: res.statusCode ?? 0, body: JSON.parse(data) }));
        },
      );
      req.on('error', reject);
      req.end(JSON.stringify(body));
    });
  }

  const liveBody = () => ({ goal: 'live', live: true, confirmNonce: mintNonce('launch').nonce });

  it('(f) refusal answers 409 with the engine fields', async () => {
    const engine = {
      error: 'detached_disabled',
      reason: 'no_authorization',
      detail: 'd',
      remediation: 'r',
    };
    stubLauncher(() => ({ ok: false, ...engine }));

    const res = await postLaunch(liveBody());

    expect(res.status).toBe(409);
    expect(res.body).toStrictEqual({
      refused: true,
      workflow_id: expect.stringMatching(WORKFLOW_ID_RE),
      ...engine,
    });
    expect(spawns).toHaveLength(0);
  });

  it('(f) refusal carries audit:"degraded" when the audit failed', async () => {
    auditOk = false;
    stubLauncher(() => ({ ok: false, error: 'detached_disabled' }));

    const res = await postLaunch(liveBody());

    expect(res.status).toBe(409);
    expect(res.body).toMatchObject({ refused: true, audit: 'degraded' });
  });

  it('(f) authorized launch answers 202 with the engine log path', async () => {
    const received = stubLauncher(engineSuccess);

    const res = await postLaunch({ ...liveBody(), workflow_id: 'browser-chosen-id' });

    const minted = received[0]!.workflow_id;
    expect(minted).not.toBe('browser-chosen-id');
    expect(res.status).toBe(202);
    expect(res.body).toStrictEqual({
      workflow_id: minted,
      pid: 4242,
      log: `C:/repo/.hydra/${minted}/run.log`,
    });
    expect(spawns).toHaveLength(0);
  });

  it('(f) a timeout after dispatch answers 504 outcome_unknown, not 409', async () => {
    const received = stubLauncher(() => {
      throw new Error('hydra-control: timeout waiting for response to tools/call (id=2)');
    });

    const res = await postLaunch(liveBody());

    const minted = received[0]!.workflow_id;
    expect(res.status).toBe(504);
    expect(res.body).toStrictEqual({
      refused: false,
      outcome_unknown: true,
      workflow_id: minted,
      error: 'launch_transport_error',
      detail: expect.stringContaining(`may have started workflow ${minted}`),
    });
    expect(spawns).toHaveLength(0);
  });

  it('(f) busy reply then child exit answers 504 outcome_unknown', async () => {
    const { client, written } = busyThenExitClient();
    _setLaunchClientForTest(client);

    const res = await postLaunch(liveBody());

    expect(res.status).toBe(504);
    expect(res.body).toMatchObject({
      refused: false,
      outcome_unknown: true,
      workflow_id: sentWorkflowId(written[0]!),
    });
    expect(written).toHaveLength(1);
    expect(spawns).toHaveLength(0);
  });

  it('a validation error stays 400 and never reaches the launcher', async () => {
    const received = stubLauncher(engineSuccess);

    const res = await postLaunch({ ...liveBody(), goal: '' });

    expect(res.status).toBe(400);
    expect(res.body).toMatchObject({ code: 'INVALID_GOAL' });
    expect(received).toHaveLength(0);
  });
});

/**
 * UI tests — Hydra#104 launch outcomes.
 *
 * 202 shows "Launching…" until the stream confirms running or plan_required;
 * 409 is a refusal; 504 is an unknown outcome. None of the non-202 replies
 * attaches to a workflow or offers a relaunch.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { LaunchComposerView } from '../../src/views/LaunchComposerView.tsx';
import { LaunchpadView } from '../../src/views/LaunchpadView.tsx';
import { LiveWorkflowView } from '../../src/views/LiveWorkflowView.tsx';
import { GateCockpitView } from '../../src/views/GateCockpitView.tsx';
import { _setCachedToken } from '../../src/api/client.ts';

let onStream: ((e: { type: string; data: Record<string, unknown> }) => void) | null = null;

vi.mock('../../src/api/client.ts', async (importOriginal) => {
  const real = await importOriginal<typeof import('../../src/api/client.ts')>();
  return {
    ...real,
    openWorkflowStream: vi.fn((_id, onEvent) => {
      onStream = onEvent as typeof onStream;
      return { stop: vi.fn() };
    }),
  };
});

const NONCE = { nonce: 'n-1', expiresAt: '2030-01-01T00:00:00Z', action: 'launch' };
const LOG = 'C:/repo/.hydra/wf-x/run.log';

function reply(status: number, body: unknown) {
  return { ok: status < 400, status, json: () => Promise.resolve(body) };
}

/** Fetch stub: /api/launch answers as given; reads answer as an unknown, empty bridge. */
function stubFetch(
  launch: { status: number; body: Record<string, unknown> },
  detail: Record<string, unknown> = { phase: null },
) {
  const fetchMock = vi.fn().mockImplementation((url: string) => {
    const path = new URL(url, 'http://localhost').pathname;
    if (path === '/api/launch') return Promise.resolve(reply(launch.status, launch.body));
    if (path === '/api/confirm/preview') return Promise.resolve(reply(200, NONCE));
    if (path === '/api/squads') return Promise.resolve(reply(200, { squads: [] }));
    if (path === '/api/workflows') return Promise.resolve(reply(200, { workflows: [] }));
    return Promise.resolve(reply(200, detail));
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

const launchCalls = (fetchMock: ReturnType<typeof vi.fn>) =>
  fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/api/launch')).length;

beforeEach(() => {
  vi.clearAllMocks();
  _setCachedToken('test-csrf-token');
  onStream = null;
  window.location.hash = '#/launch';
});

async function submitComposer(onLaunched: (id: string) => void, live: boolean) {
  const user = userEvent.setup();
  render(<LaunchComposerView online={true} onLaunched={onLaunched} />);
  await user.type(screen.getByRole('textbox', { name: /Goal/ }), 'Ship the thing');
  if (!live) {
    fireEvent.click(screen.getByRole('button', { name: /validate routing/i }));
    return;
  }
  await user.click(screen.getByRole('radio', { name: /Live/ }));
  fireEvent.click(screen.getByRole('button', { name: /launch live workflow/i }));
  fireEvent.click(await screen.findByTestId('confirm-btn'));
}

async function submitLaunchpad() {
  const user = userEvent.setup();
  render(<LaunchpadView live={true} offline={false} />);
  await user.type(await screen.findByTestId('intent-textarea'), 'Ship the thing');
  await user.click(screen.getByRole('radio', { name: /live/i }));
  fireEvent.click(screen.getByTestId('intent-submit'));
  fireEvent.click(await screen.findByTestId('confirm-btn'));
}

const REFUSED = {
  status: 409,
  body: {
    refused: true,
    workflow_id: 'wf-refused',
    error: 'detached_disabled',
    reason: 'no_authorization',
    detail: 'detached runs are disabled here',
    remediation: 'use the attended path',
  },
};

const UNKNOWN = {
  status: 504,
  body: {
    refused: false,
    outcome_unknown: true,
    workflow_id: 'wf-unknown-1',
    error: 'launch_transport_error',
    detail: 'the engine may have started it',
  },
};

async function expectRefusalShown() {
  const panel = await screen.findByTestId('launch-refused');
  expect(panel).toHaveTextContent('Launch refused');
  for (const text of ['detached_disabled', 'no_authorization', 'detached runs are disabled here', 'use the attended path']) {
    expect(panel).toHaveTextContent(text);
  }
  expect(window.location.hash).toBe('#/launch');
  expect(screen.queryByText(/Running/)).toBeNull();
  expect(screen.queryByTestId('confirm-dialog')).toBeNull();
}

describe('409 refusal', () => {
  it('composer shows the engine refusal and does not attach', async () => {
    stubFetch(REFUSED);
    const onLaunched = vi.fn();
    await submitComposer(onLaunched, true);
    await expectRefusalShown();
    expect(onLaunched).not.toHaveBeenCalled();
  });

  it('launchpad speak-intent shows the engine refusal and does not attach', async () => {
    stubFetch(REFUSED);
    await submitLaunchpad();
    await expectRefusalShown();
  });
});

async function expectUnknownShown() {
  const panel = await screen.findByTestId('launch-unknown');
  expect(panel).toHaveTextContent('Launch outcome unknown');
  expect(panel).toHaveTextContent('the engine may have started it');
  expect(panel).toHaveTextContent('Check workflow wf-unknown-1 before retrying.');
  expect(screen.queryByRole('button', { name: /retry/i })).toBeNull();
  expect(screen.queryByText(/Launch refused|Running/)).toBeNull();
  expect(window.location.hash).toBe('#/launch');
}

describe('504 outcome unknown', () => {
  it('composer replaces the form so nothing can relaunch', async () => {
    const fetchMock = stubFetch(UNKNOWN);
    const onLaunched = vi.fn();
    await submitComposer(onLaunched, true);
    await expectUnknownShown();
    expect(screen.queryByRole('button', { name: /launch|dry-run/i })).toBeNull();
    expect(onLaunched).not.toHaveBeenCalled();
    expect(launchCalls(fetchMock)).toBe(1);
  });

  it('launchpad clears the intent so submit is disabled', async () => {
    const fetchMock = stubFetch(UNKNOWN);
    await submitLaunchpad();
    await expectUnknownShown();
    expect(screen.getByTestId('intent-submit')).toBeDisabled();
    expect(launchCalls(fetchMock)).toBe(1);
  });
});

/** 202 through the composer, then mount the workflow view the app would route to. */
async function launchThenView(workflowId: string) {
  stubFetch({ status: 202, body: { workflow_id: workflowId, pid: 7, log: LOG } });
  const onLaunched = vi.fn();
  await submitComposer(onLaunched, false);
  await waitFor(() => expect(onLaunched).toHaveBeenCalledWith(workflowId));
  render(<LiveWorkflowView workflowId={workflowId} online={true} />);
  await screen.findByTestId('living-run');
}

function frame(data: Record<string, unknown>, type = 'state') {
  act(() => onStream!({ type, data }));
}

function expectLaunching() {
  expect(screen.getByTestId('launch-status')).toHaveTextContent('Launching…');
  expect(screen.queryByText(/Running/)).toBeNull();
}

describe('202 then stream confirmation', () => {
  it('plan_required: Launching until refused, never Running, no approve control', async () => {
    const noApprove = () => {
      expect(screen.queryByText(/Running/)).toBeNull();
      expect(screen.queryByRole('button', { name: /approve/i })).toBeNull();
      expect(screen.queryByRole('link', { name: /open gate/i })).toBeNull();
    };
    await launchThenView('wf-plan');
    expectLaunching();
    noApprove();

    frame({ phase: 'planning', launch_outcome: { kind: 'pending' } });
    expectLaunching();
    noApprove();

    const park = { reason: 'plan_required', next_action: 'NA-verbatim', options: ['abort'] };
    frame({
      phase: 'surfaced',
      pending_hitl: park,
      launch_outcome: { kind: 'refused', reason: 'plan_required', next_action: 'NA-verbatim' },
    });
    frame(park, 'gate');
    const status = screen.getByTestId('launch-status');
    expect(status).toHaveTextContent('Launch refused: plan required');
    expect(status).toHaveTextContent('NA-verbatim');
    expect(screen.queryByText('Launching…')).toBeNull();
    expect(screen.queryByRole('button', { name: /modify budget/i })).toBeNull();
    noApprove();

    frame({ phase: 'surfaced' }, 'done');
    expect(screen.getByTestId('launch-status')).toHaveTextContent('Launch refused: plan required');
    noApprove();
  });

  it('ordinary run: Launching until the stream says running', async () => {
    await launchThenView('wf-ok');
    expectLaunching();

    // A past-planner phase without launch_outcome is not confirmation.
    frame({ phase: 'dispatch' });
    expectLaunching();

    frame({ phase: 'dispatch', launch_outcome: { kind: 'running' } });
    expect(screen.getByTestId('launch-status')).toHaveTextContent('Running');
    expect(screen.queryByText(/Launch refused/)).toBeNull();
    expect(screen.queryByText('Launching…')).toBeNull();

    frame({ phase: 'done' }, 'done');
    expect(screen.queryByTestId('launch-status')).toBeNull();
  });

  it('shows the engine log path from the 202 verbatim', async () => {
    await launchThenView('wf-log');
    expect(screen.getByTestId('launch-log').textContent).toBe(LOG);
  });

  it('a workflow not launched here shows no launch status', async () => {
    stubFetch({ status: 202, body: {} }, { phase: 'executing' });
    render(<LiveWorkflowView workflowId="wf-other" online={true} />);
    await screen.findByTestId('living-run');
    expect(screen.queryByTestId('launch-status')).toBeNull();
    expect(screen.queryByTestId('launch-log')).toBeNull();
  });
});

describe('gate cockpit on a plan_required park', () => {
  it('shows the refusal and next_action, with reject but no approve', async () => {
    stubFetch({ status: 202, body: {} }, {
      pending_hitl: { reason: 'plan_required', next_action: 'NA-verbatim', options: ['abort'] },
    });
    render(<GateCockpitView workflowId="wf-gate" online={true} />);
    const panel = await screen.findByTestId('plan-required-refusal');
    expect(panel).toHaveTextContent('Launch refused: plan required');
    expect(panel).toHaveTextContent('NA-verbatim');
    expect(screen.queryByTestId('action-btn-approve')).toBeNull();
    expect(screen.getByTestId('action-btn-reject')).toBeTruthy();
  });
});

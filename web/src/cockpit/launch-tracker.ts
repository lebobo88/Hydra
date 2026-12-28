/**
 * Launches accepted (202) in this browser session, keyed by workflow id.
 * The workflow view uses it to show "Launching…" until the stream confirms an
 * outcome, and to show the engine's own log path.
 */

export interface TrackedLaunch {
  log?: string | undefined;
}

const launches = new Map<string, TrackedLaunch>();

export function trackLaunch(workflowId: string, launch: TrackedLaunch): void {
  launches.set(workflowId, launch);
}

export function trackedLaunch(workflowId: string): TrackedLaunch | undefined {
  return launches.get(workflowId);
}

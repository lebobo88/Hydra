/**
 * The launch replies that did not start a workflow: a refusal (409) and an
 * unknown outcome (504). Engine text is shown verbatim. Neither offers a retry.
 */

import type { LaunchRefused, LaunchUnknown } from '../api/client.ts';

export function LaunchNotice({ result }: { result: LaunchRefused | LaunchUnknown }): JSX.Element {
  if (result.outcome === 'unknown') {
    return (
      <div className="inline-error" role="alert" data-testid="launch-unknown">
        <strong>Launch outcome unknown</strong>
        {result.detail ? <p>{result.detail}</p> : null}
        <p>
          Check workflow{' '}
          <a href={`#/workflow/${encodeURIComponent(result.workflow_id)}`} className="mono">
            {result.workflow_id}
          </a>{' '}
          before retrying.
        </p>
      </div>
    );
  }
  return (
    <div className="inline-error" role="alert" data-testid="launch-refused">
      <strong>Launch refused</strong>
      <dl>
        {([
          ['error', result.error],
          ['reason', result.reason],
          ['detail', result.detail],
          ['remediation', result.remediation],
        ] as const).map(([label, value]) => (value ? (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ) : null))}
      </dl>
    </div>
  );
}

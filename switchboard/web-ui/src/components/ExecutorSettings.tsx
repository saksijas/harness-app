// M5 Task 11: Settings' workflow-executor section (read-only; the setting
// changes in switchboard.yaml and the repair to Python is a CLI). It shows the
// `delivery.executor` setting, what new deliveries get and why, and the last
// acceptance's checks, each failed check with its fix line as text. "Not
// started": no acceptance has run (the table is empty). A server without
// /api/executor (404) shows nothing. Every value is Core's, rendered as text.
import { ApiError } from "../api/client";
import { useExecutorStatus } from "../api/queries";
import { reasonLabel } from "../lib/executor"; // M5 final fix C: the reason "setting" reads delivery.executor
import { ErrorNotice } from "./Notice";

/** A byte count as the operator reads it (the saves file: KiB or MiB). */
function size(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

export function ExecutorSettings() {
  const status = useExecutorStatus();
  if (status.isError) {
    if (status.error instanceof ApiError && status.error.status === 404) return null;
    return <ErrorNotice error={status.error} onRetry={() => void status.refetch()} />;
  }
  if (!status.data) return null;
  const s = status.data;
  const checks = s.acceptance ?? [];
  return (
    <section className="card executor-settings" aria-labelledby="executor-heading">
      <h2 id="executor-heading">Workflow engine</h2>
      <dl className="facts">
        <div>
          <dt>Setting</dt>
          <dd>{s.setting}</dd>
        </div>
        {s.new_admissions && (
          <div>
            <dt>New deliveries get</dt>
            <dd>
              {s.new_admissions}
              {s.reason && <span className="muted small"> ({reasonLabel(s.reason)})</span>}{/* M5 final fix C */}
            </dd>
          </div>
        )}
        {s.saves_bytes != null && (
          <div>
            <dt>Graph saves file</dt>
            <dd>{size(s.saves_bytes)}</dd>
          </div>
        )}
      </dl>
      {checks.length === 0 ? (
        <p className="muted small acceptance-status">Acceptance: not started</p>
      ) : (
        // Explicit roles: on a phone the rows are cards (display: block, the
        // accounts table's rule), which drops the implicit table semantics.
        <table role="table" className="accounts acceptance" aria-label="Acceptance checks">
          <thead role="rowgroup">
            <tr role="row">
              <th role="columnheader">Check</th>
              <th role="columnheader">Result</th>
              <th role="columnheader">Detail</th>
            </tr>
          </thead>
          <tbody role="rowgroup">
            {checks.map((c) => (
              <tr role="row" key={c.name}>
                <td role="cell" data-label="Check">
                  {c.name}
                </td>
                <td role="cell" data-label="Result">
                  <span className={c.ok ? "ok" : "warn"}>{c.ok ? "pass" : "fail"}</span>
                </td>
                <td role="cell" data-label="Detail">
                  {c.detail}
                  {c.fix && <div className="muted small fix">fix: {c.fix}</div>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
// end M5 Task 11

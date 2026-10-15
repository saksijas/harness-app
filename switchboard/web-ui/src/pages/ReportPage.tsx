import { Link, useParams } from "react-router";
import { useTaskReport } from "../api/queries";
import { ErrorNotice } from "../components/Notice";
import { isHttpsUrl } from "../components/PrLink";
import { CardSkeleton } from "../components/Skeleton";

// P1 Task 10: the work report of one task (roadmap 001b), blocked first.

/** `45s`, `12m`, `1h05m` (the same as the Telegram report). */
function duration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h${String(minutes % 60).padStart(2, "0")}m`;
}

/** "Text (/questions/q1)" to its text and the question's link. */
function Blocked({ text }: { text: string }) {
  const m = /^(.*) \((\/questions\/[^)]+)\)$/.exec(text);
  if (!m) return <>{text}</>;
  return (
    <>
      {m[1]} <Link to={m[2] as string}>Answer it</Link>
    </>
  );
}

export function ReportPage() {
  const { taskId = "" } = useParams();
  const report = useTaskReport(taskId);
  if (report.isPending) return <CardSkeleton />;
  if (report.isError) return <ErrorNotice error={report.error} onRetry={() => void report.refetch()} />;
  const r = report.data;
  const slow = r.steps.filter((s) => s.slow);
  return (
    <section aria-labelledby="report-heading">
      <h1 id="report-heading">{r.title}</h1>
      <p>
        <Link to={`/tasks/${r.task_id}`}>Back to the task</Link>
      </p>
      <section className="card" aria-labelledby="report-blocked">
        <h3 id="report-blocked">Blocked</h3>
        {r.blocked.length === 0 ? (
          <p className="muted">Nothing is waiting for you.</p>
        ) : (
          <ul>
            {r.blocked.map((b) => (
              <li key={b}>
                <Blocked text={b} />
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="card" aria-labelledby="report-shipped">
        <h3 id="report-shipped">Shipped</h3>
        {r.pr_url ? (
          <p>
            Pull request ({r.pr_state}):{" "}
            {/* P2e final fix: a recorded URL is a link only when it is https (PrLink's rule) */}
            {isHttpsUrl(r.pr_url) ? (
              <a href={r.pr_url} rel="noreferrer noopener" target="_blank">
                {r.pr_url}
              </a>
            ) : (
              <span>{r.pr_url}</span>
            )}
          </p>
        ) : (
          <p className="muted">No pull request yet.</p>
        )}
        {r.commit_range && (
          <p>
            {r.commits} build(s), <code>{r.commit_range}</code>
          </p>
        )}
        <p>
          Checks: {r.checks_passed} passed, {r.checks_failed} failed. Review:{" "}
          {r.verdicts.length === 0
            ? "none yet"
            : r.verdicts.map((v) => `${v.verdict} (${v.packets})`).join(", ")}
        </p>
      </section>
      <section className="card" aria-labelledby="report-time">
        <h3 id="report-time">Time</h3>
        <p>
          Took {duration(r.wall_seconds)}, {r.corrections} correction(s)
          {r.cost_usd != null && `, $${r.cost_usd.toFixed(2)}`}
        </p>
        {slow.length === 0 ? (
          <p className="muted">No slow steps.</p>
        ) : (
          <ul aria-label="Slow steps">
            {slow.map((s, i) => (
              <li key={i}>
                Slow: {s.step} {duration(s.seconds)}
                {s.usual_seconds ? `, usually ${duration(s.usual_seconds)}` : ""}
                {s.causes.length > 0 && `: ${s.causes.join("; ")}`}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="card" aria-labelledby="report-issues">
        <h3 id="report-issues">Issues</h3>
        {r.issues.length === 0 ? (
          <p className="muted">Nothing went wrong.</p>
        ) : (
          <ul>
            {r.issues.map((i) => (
              <li key={i}>{i}</li>
            ))}
          </ul>
        )}
      </section>
    </section>
  );
}

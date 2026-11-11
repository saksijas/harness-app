// 013 Task 4 (spec 2026-11-04-013 D8): a composed plan's tasks as a small
// list in plan order, indented by dependency depth, each with its state, what
// it stacks on, its builder and its PR; then the run's wall-clock against one
// builder at a time. Read only. Nothing is shown for a plan without tasks.
import { Link } from "react-router";
import { type PlanTask, usePlanGraph } from "../api/plan";

const CHIP: Record<string, string> = {
  pending: "waiting",
  building: "waiting",
  reviewing: "waiting", // 076b: pushed; Core's review runs before its PR
  built: "waiting",
  approved: "done",
  merged: "done",
  failed: "failed",
};

function Row({ t }: { t: PlanTask }) {
  return (
    <li className="plan-task" style={{ paddingInlineStart: `${t.depth * 20}px` }}>
      <span className={`chip ${CHIP[t.state] ?? ""}`}>{t.state}</span> <strong>{t.key}</strong> {t.title}
      {t.depends_on.length > 0 && <span className="muted small"> · after {t.depends_on.join(", ")}</span>}
      {t.agent_id && (
        <span className="small">
          {" · "}
          <Link to={`/agents/${encodeURIComponent(t.agent_id)}`}>builder</Link>
        </span>
      )}
      {t.pr_url && (
        <span className="small">
          {" · "}
          <a href={t.pr_url} target="_blank" rel="noreferrer">
            {t.pr_number != null ? `#${t.pr_number}` : "PR"}
          </a>
        </span>
      )}
      {t.why && <p className="muted small">{t.why}</p>}
    </li>
  );
}

export function PlanGraph({ taskId }: { taskId: string }) {
  const plan = usePlanGraph(taskId);
  const tasks = plan.data?.tasks ?? [];
  if (tasks.length === 0) return null;
  const s = plan.data?.stats;
  return (
    <section className="card plan-graph" aria-label="Plan tasks">
      <h2>Plan tasks</h2>
      <ol className="plan-task-list">
        {tasks.map((t) => (
          <Row key={t.key} t={t} />
        ))}
      </ol>
      {s && (
        <p className="muted small">
          {s.finished ? "Took" : "Running for"} {s.wall_min} min; one builder at a time would take about{" "}
          {s.serial_min} min of builds
          {s.tokens_per_merged_pr != null && ` · ${s.tokens_per_merged_pr.toLocaleString("en")} tokens per merged PR`}
        </p>
      )}
    </section>
  );
}

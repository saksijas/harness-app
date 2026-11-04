import { useState } from "react";
import { Link, useParams } from "react-router";
import { useOutput, useTask } from "../api/queries";
import type { Delivery, GitHubIssueLink, LinearLink } from "../api/types";
import { GitHubIssueBadge } from "../components/GitHubIssueBadge"; // P2b Task 10
import { LinearBadge } from "../components/LinearBadge"; // M4L Task 12
import { Markdown } from "../lib/markdown";
import { ErrorNotice } from "../components/Notice";
import { CardSkeleton } from "../components/Skeleton";
import { Mockups } from "../components/Mockups"; // mockups Task 6
import { ComposedPlan } from "../components/ComposedPlan"; // plan view

/** A delivery's plan versions, read-only (a composed task's: ComposedPlan) (031 Task 14: B replaced Deliver, so
 * its plan gate, the operator's edit and Request changes went with it; a
 * delivery from before is history here). Phone-first: the plan as
 * text-only Markdown, the latest version first, any earlier one a tap away. */
export function PlanPage() {
  const { taskId = "" } = useParams();
  const task = useTask(taskId);
  if (task.isPending) return <CardSkeleton />;
  // P2e final fix: a failed refetch keeps the plan on screen with a notice above it
  if (!task.data) return <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />;
  const stale = task.isError && <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />;
  const delivery = task.data.delivery;
  // plan view: a composed task's plan, the copy Core recorded for the approval
  if (task.data.workflow === "composed") {
    return (
      <>
        {stale}
        <ComposedPlan taskId={taskId} title={task.data.title} />
      </>
    );
  }
  // end plan view
  if (!delivery) {
    return (
      <section>
        <p className="muted">This task is not a delivery.</p>
        <Link to={`/tasks/${taskId}`}>Back to the task</Link>
      </section>
    );
  }
  return (
    <>
      {stale}
      <Plan
        taskId={taskId}
        title={task.data.title}
        delivery={delivery}
        linear={task.data.linear ?? null} // M4L Task 12
        githubIssue={task.data.github_issue ?? null} // P2b Task 10
      />
    </>
  );
}

function Plan({
  taskId,
  title,
  delivery,
  linear,
  githubIssue, // P2b Task 10
}: {
  taskId: string;
  title: string;
  delivery: Delivery;
  linear: LinearLink | null; // M4L Task 12
  githubIssue: GitHubIssueLink | null; // P2b Task 10
}) {
  const [shownId, setShownId] = useState<string | null>(null);
  const shown = shownId ?? delivery.latest_plan_id;
  const plan = useOutput(delivery.id, shown);
  const version = plan.data?.version;
  // mockups Task 6: the shown version's (an operator's edit shows its agent version's)
  const mockups = delivery.plans.find((p) => p.id === shown)?.mockups;
  const others = delivery.plans.filter((p) => p.id !== shown);

  return (
    <div className="plan-page">
      <section aria-labelledby="plan-heading">
        <p className="small">
          <Link to={`/tasks/${taskId}`}>{title}</Link>
        </p>
        <h1 id="plan-heading">{version != null ? `Plan v${version}` : "Plan"}</h1> {/* P2e Task 10: the page title */}
        {plan.data && (
          <p className="muted small">
            by {plan.data.author}
            {plan.data.id === delivery.approved_plan_id && " · Approved"}
            {" · "}
            <code>{plan.data.sha256.slice(0, 12)}</code>
          </p>
        )}
        {/* M4L Task 12: the changed/detached banner, without the ops. */}
        {linear && <LinearBadge link={linear} ops={false} />}
        {githubIssue && <GitHubIssueBadge link={githubIssue} ops={false} />} {/* P2b Task 10 */}
        {!shown && <p className="muted">No plan yet.</p>}
        {plan.isPending && shown && <CardSkeleton label="Loading the plan" />}
        {plan.isError && <ErrorNotice error={plan.error} onRetry={() => void plan.refetch()} />}
        {plan.data && <Mockups mockups={mockups} />} {/* mockups Task 6 */}
        {plan.data && <Markdown text={plan.data.text ?? ""} />}
        {others.length > 0 && (
          <nav aria-label="Other plan versions" className="small">
            {others.map((p) => (
              <button key={p.id} type="button" className="link" onClick={() => setShownId(p.id)}>
                {`Plan v${p.version}`}
              </button>
            ))}
          </nav>
        )}
      </section>
    </div>
  );
}

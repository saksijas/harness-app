// Plan docs PR: the plan a plan-mode run wrote to .switchboard/plan.md, read
// live from its worktree, and Core's "Open docs PR". The text is agent-written:
// it is rendered as plain text in a <pre> (React escapes it), never as
// Markdown or HTML, and nothing in it is followed or executed.
import { useState } from "react";
import { ApiError } from "../api/client";
import { useLivePlan, useOpenDocsPr } from "../api/queries";
import type { TaskDetail } from "../api/types";
import { useConfirm } from "./ConfirmDialog";
import { ErrorNotice, Notice } from "./Notice";
import { PrRow } from "./PrRow";

interface DocsPrRefusal {
  code?: string;
  message?: string;
  findings?: string[];
  findings_digest?: string;
}

/** The plan text, escaped (the run page's Result and the task page). */
export function LivePlanText({ text }: { text: string }) {
  return (
    <pre className="input live-plan-text" aria-label="Plan text">
      {text}
    </pre>
  );
}

/** A plan-mode task's live plan, its docs PR row, and Open (or Update) docs PR. */
export function LivePlan({ task }: { task: TaskDetail }) {
  const isPlan = task.mode === "plan";
  const open = task.status !== "done" && task.status !== "cancelled";
  const plan = useLivePlan(task.id, isPlan && open);
  const publish = useOpenDocsPr(task.id);
  const { confirm, dialog } = useConfirm();
  const [changed, setChanged] = useState(false);
  const pr = task.docs_pr ?? null;
  if (!isPlan || (!plan.data && !pr)) return null;
  const verb = pr ? "Update docs PR" : "Open docs PR";
  // A 409 the operator can act on: the plan changed (reload it), or the
  // pre-PR scan's findings (a second, explicit confirm).
  const send = async (body: { sha256: string; allow_findings?: string }) => {
    setChanged(false);
    try {
      await publish.mutateAsync(body);
    } catch (error) {
      const d = error instanceof ApiError ? (error.detail as DocsPrRefusal | null) : null;
      if (d?.code === "plan_changed") {
        setChanged(true);
        publish.reset();
        void plan.refetch();
      } else if (d?.code === "findings" && d.findings_digest) {
        publish.reset();
        const ok = await confirm({
          title: "The scan flagged this plan",
          consequence: (
            <>
              Publish only if every finding is expected:
              <ul className="findings">
                {(d.findings ?? []).map((f) => (
                  <li key={f}>
                    <code>{f}</code>
                  </li>
                ))}
              </ul>
            </>
          ),
          confirmLabel: "Publish anyway",
        });
        if (ok) await send({ ...body, allow_findings: d.findings_digest }).catch(() => undefined);
      }
    }
  };
  const ask = async () => {
    const seen = plan.data;
    if (!seen) return;
    const ok = await confirm({
      title: pr ? "Update the docs PR?" : "Open a docs PR?",
      consequence: pr
        ? `Switchboard commits this plan to ${pr.path} on ${pr.branch} and pull request #${pr.number} shows the new commit.`
        : "Switchboard commits this plan to the repo's docs folder on a new branch, pushes it and opens a draft pull request on GitHub.",
      confirmLabel: verb,
    });
    if (ok) await send({ sha256: seen.sha256 });
  };
  return (
    <section className="live-plan" aria-labelledby="live-plan-heading">
      <h3 id="live-plan-heading">Plan</h3>
      {changed && <Notice tone="info">The plan changed since you read it. This is the new version; read it, then try again.</Notice>}
      {plan.data && <LivePlanText text={plan.data.text} />}
      {pr && <PrRow number={pr.number} url={pr.url} title={pr.title || pr.path} draft={pr.draft} />}
      {plan.data && (
        <div className="actions">
          {dialog}
          <button type="button" disabled={publish.isPending} onClick={() => void ask()}>
            {publish.isPending ? "Opening…" : verb}
          </button>
        </div>
      )}
      {publish.error && <ErrorNotice error={publish.error} />}
    </section>
  );
}

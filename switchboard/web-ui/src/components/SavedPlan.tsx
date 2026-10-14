// keep-plans: the plan a plan-mode run wrote to .switchboard/plan.md, kept
// by Core when the worktree was removed. The text is agent-written: it is
// rendered as plain text in a <pre> (React escapes it), never as Markdown or
// HTML, and nothing in it is followed or executed.
import { useState } from "react";
import { useTaskPlan, useTaskPlans } from "../api/queries";
import { ErrorNotice } from "./Notice";

export function SavedPlan({ taskId }: { taskId: string }) {
  const plans = useTaskPlans(taskId);
  const [picked, setPicked] = useState<string | null>(null);
  const list = plans.data ?? [];
  const name = picked ?? list[list.length - 1]?.name ?? null; // names sort oldest first
  const text = useTaskPlan(taskId, name);
  if (list.length === 0) return null; // loading, an older server, or nothing saved
  return (
    <section className="saved-plan" aria-labelledby="saved-plan-heading"> {/* P2e Task 4: inside the stage card, not a card in a card */}
      <h3 id="saved-plan-heading">Saved plan</h3>
      {list.length > 1 && (
        <select
          aria-label="Saved plan version"
          value={name ?? ""}
          onChange={(e) => setPicked(e.target.value)}
        >
          {list.map((p) => (
            <option key={p.name} value={p.name}>
              {p.name}
            </option>
          ))}
        </select>
      )}
      {text.isError && <ErrorNotice error={text.error} onRetry={() => void text.refetch()} />}
      {text.data && <pre className="input" aria-busy={text.isPlaceholderData || undefined} data-stale={text.isPlaceholderData || undefined}>{text.data.text}</pre>}
    </section>
  );
}

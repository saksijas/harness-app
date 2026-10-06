// M5 Task 11: which executor runs a delivery, read from `delivery.executor` /
// `StackSnapshotOut.executor` (no extra request). "Python"; or "LangGraph ·
// deliver/1 · at review · waiting: agent working"; "finished" at `__end__`;
// an amber count when the graph save and Core disagreed (`diverged`); red when
// the executor cannot run. Every value is Core's row rendered as text. An
// older server sends no `executor`: nothing renders. The chip wraps (a long
// reason or id never widens a phone page).
import type { Executor } from "../api/types";

const END = "__end__";

export function ExecutorChip({ executor }: { executor: Executor | null | undefined }) {
  if (!executor) return null;
  if (executor.name === "python") {
    return <span className="badge executor-chip">Python</span>;
  }
  const finished = executor.node === END;
  // A finished workflow has nothing left to run: it never reads unavailable.
  if (executor.available === false && !finished) {
    const why = executor.waiting_on?.reason;
    return (
      <span className="badge danger executor-chip">
        {why ? `LangGraph unavailable: ${why}` : "LangGraph unavailable"}
      </span>
    );
  }
  const parts = ["LangGraph"];
  if (executor.version) parts.push(executor.version);
  if (finished) parts.push("finished");
  else {
    if (executor.node) parts.push(`at ${executor.node}`);
    if (executor.waiting_on?.reason) parts.push(`waiting: ${executor.waiting_on.reason}`);
  }
  const diverged = executor.diverged ?? 0;
  return (
    <span className="executor-chips">
      <span className="badge executor-chip">{parts.join(" · ")}</span>
      {diverged > 0 && (
        <span
          className="badge executor-diverged"
          title="The graph save and Core disagreed; Core was followed."
        >
          diverged ×{diverged}
        </span>
      )}
    </span>
  );
}
// end M5 Task 11

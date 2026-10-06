// M5 Task 11: which executor runs a delivery, read from `delivery.executor` /
// `StackSnapshotOut.executor` (no extra request). "Python"; or "LangGraph ·
// deliver/1 · at review"; "finished" at `__end__`; an amber count when the
// graph save and Core disagreed (`diverged`); red when the executor cannot
// run. Every value is Core's row rendered as text. An older server sends no
// `executor`: nothing renders. The chip wraps (a long reason or id never
// widens a phone page).
//
// M5 final fix C: the chip says where the graph is, never what it waits for
// (the timeline's own "Waiting: ..." line is the one place for that), with
// plain words for the two special positions. Unavailable reads "LangGraph
// unavailable" and carries the reason, without its repeated prefix, as its
// title. A Python delivery admitted on Python because LangGraph was
// unavailable reads "Python (fallback)", the admission reason in its title.
import type { Executor } from "../api/types";
import { AWAIT, END, fellBackToPython, nodeLabel, unavailableCause } from "../lib/executor"; // M5 final fix C

export function ExecutorChip({ executor }: { executor: Executor | null | undefined }) {
  if (!executor) return null;
  if (executor.name === "python") {
    // M5 final fix C
    if (fellBackToPython(executor)) {
      const cause = unavailableCause(executor.reason ?? "");
      return (
        <span
          className="badge executor-chip executor-fallback"
          title={`Python (LangGraph unavailable at admission)${cause ? `: ${cause}` : ""}`}
        >
          Python (fallback)
        </span>
      );
    }
    // end M5 final fix C
    return <span className="badge executor-chip">Python</span>;
  }
  const finished = executor.node === END;
  // A finished workflow has nothing left to run: it never reads unavailable.
  if (executor.available === false && !finished) {
    const why = executor.waiting_on?.reason;
    // M5 final fix C: the chip says it once; the reason is the title.
    return (
      <span className="badge danger executor-chip" title={why ? unavailableCause(why) : undefined}>
        LangGraph unavailable
      </span>
    );
  }
  const parts = ["LangGraph"];
  if (executor.version) parts.push(executor.version);
  // M5 final fix C: the position in plain words ("waiting for an outcome",
  // "finished"); a phase reads "at <phase>". The wait itself is not repeated.
  if (finished) parts.push(nodeLabel(END));
  else if (executor.node === AWAIT) parts.push(nodeLabel(AWAIT));
  else if (executor.node) parts.push(`at ${nodeLabel(executor.node)}`);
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

// M5 Task 11: a LangGraph delivery's graph, collapsed under the timeline's
// header. Opening it makes one `GET /api/workflows/{id}/graph`; a Python
// delivery (or an older server that sends no executor) has no panel and
// makes no request. The nodes are one vertical list (phone first): the phases
// in recipe order with the current node marked `aria-current="step"`, then
// `await_outcome` with the link to its question, then the last ten graph saves
// as positions. Everything shown is Core's rows or node names, as text: no
// agent or GitHub text is here.
//
// M5 final fix C: the wait itself ("agent working") is the timeline's line, not
// the panel's: the panel keeps only "Open the question" when the wait has one.
// An executor that cannot run is the exception: its reason stays, with a "see
// switchboard doctor" hint unless the reason already says so. The current node
// is not listed as its own `next`, and a graph save reads node, step id and the
// first eight characters of its save id (the title has the rest).
import { useState } from "react";
import { Link } from "react-router";
import { useWorkflowGraph } from "../api/queries";
import type { Executor, GraphOut, WaitingOn } from "../api/types";
import { AWAIT, END, mentionsDoctor, shortId } from "../lib/executor"; // M5 final fix C
import { ErrorNotice } from "./Notice";
import { ListSkeleton } from "./Skeleton";

const HISTORY_SHOWN = 10;

export function GraphPanel({
  workflowId,
  executor,
}: {
  workflowId: string;
  executor: Executor | null | undefined;
}) {
  const [open, setOpen] = useState(false);
  if (!executor || executor.name !== "langgraph") return null;
  const bodyId = `graph-${workflowId}`;
  return (
    <section className="graph-panel" aria-label="Graph">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={open ? bodyId : undefined}
        onClick={() => setOpen((x) => !x)}
      >
        {open ? "Hide graph" : "Show graph"}
      </button>
      {open && <GraphBody id={bodyId} workflowId={workflowId} />}
    </section>
  );
}

function GraphBody({ id, workflowId }: { id: string; workflowId: string }) {
  const graph = useWorkflowGraph(workflowId);
  if (graph.isPending) {
    return (
      <div id={id}>
        <ListSkeleton rows={2} label="Loading the delivery graph" />
      </div>
    );
  }
  if (graph.isError) {
    return (
      <div id={id}>
        <ErrorNotice error={graph.error} onRetry={() => void graph.refetch()} />
      </div>
    );
  }
  return <Body id={id} graph={graph.data} />;
}

// M5 final fix C: only the link, and only when the wait has a question.
function QuestionLink({ wait }: { wait: WaitingOn }) {
  if (!wait.question_id) return null;
  return (
    <p className="small waiting">
      <Link to={`/questions/${encodeURIComponent(wait.question_id)}`}>Open the question</Link>
    </p>
  );
}

// M5 final fix C: an executor that cannot run says why, and where to look.
function Unavailable({ wait }: { wait: WaitingOn | null }) {
  const reason = wait?.reason ?? "";
  return (
    <p className="small warn unavailable">
      {reason}
      {!mentionsDoctor(reason) && (
        <span className="muted doctor-hint">
          {reason ? " · " : ""}see <code>switchboard doctor</code> (executor)
        </span>
      )}
    </p>
  );
}
// end M5 final fix C

function Body({ id, graph }: { id: string; graph: GraphOut }) {
  const nodes = graph.nodes ?? [];
  const history = (graph.history ?? []).slice(0, HISTORY_SHOWN);
  const position = graph.position;
  const here = position?.node ?? null;
  const wait = position?.waiting_on ?? null;
  // M5 final fix C: the current node is not its own next.
  const next = (position?.next ?? []).filter((n) => n !== here);
  const atAwait = here === AWAIT;
  // M5 final fix C: a finished workflow has nothing left to run.
  const unavailable = position?.available === false && here !== END;
  return (
    <div id={id} className="graph-body">
      {graph.graph && <p className="muted small wrap">{graph.graph}</p>}
      {/* M5 final fix C */}
      {unavailable && <Unavailable wait={wait} />}
      {wait && !atAwait && <QuestionLink wait={wait} />}
      {/* end M5 final fix C */}
      <ol className="graph-nodes stacked" aria-label="Graph nodes">
        {nodes.map((n) => {
          const current = n.name === here;
          return (
            <li
              key={n.name}
              className={current ? "graph-node current" : "graph-node"}
              aria-current={current ? "step" : undefined}
            >
              <span className="node-name wrap">{n.name}</span>
              {current && next.length > 0 && (
                <span className="muted small wrap"> next: {next.join(", ")}</span>
              )}
              {/* M5 final fix C: the link only, not the wait's reason */}
              {n.kind === "await" && atAwait && wait && <QuestionLink wait={wait} />}
            </li>
          );
        })}
        {here === END && (
          <li className="graph-node current" aria-current="step">
            <span className="node-name">finished</span>
          </li>
        )}
      </ol>
      <h4>Recent graph saves</h4>
      {history.length === 0 ? (
        <p className="muted small">No graph saves yet.</p>
      ) : (
        <ol className="graph-history stacked" aria-label="Recent graph saves">
          {history.map((p, i) => (
            // A save id is unique; the index covers a point read without one.
            <li key={`${p.save_id ?? ""}:${i}`} className="small">
              <span className="node-name wrap">{p.node ?? "?"}</span>
              {p.step_id && (
                <>
                  {" · "}
                  <span className="wrap">{p.step_id}</span>
                </>
              )}
              {p.save_id && (
                <>
                  {" · "}
                  {/* M5 final fix C: eight characters; the title keeps the whole id */}
                  <span className="muted wrap" title={p.save_id}>
                    {shortId(p.save_id)}
                  </span>
                </>
              )}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
// end M5 Task 11

// M5 Task 11: a LangGraph delivery's graph, collapsed under the timeline's
// header. Opening it makes one `GET /api/workflows/{id}/graph`; a Python
// delivery (or an older server that sends no executor) has no panel and
// makes no request. The nodes are one vertical list (phone first): the phases
// in recipe order with the current node marked `aria-current="step"`, then
// `await_outcome` with its wait and the link to its question, then the last
// ten graph saves as positions. Everything shown is Core's rows or node names,
// as text: no agent or GitHub text is here.
import { useState } from "react";
import { Link } from "react-router";
import { useWorkflowGraph } from "../api/queries";
import type { Executor, GraphOut, WaitingOn } from "../api/types";

const END = "__end__";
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
      <p id={id} className="muted small">
        Loading…
      </p>
    );
  }
  if (graph.isError) {
    return (
      <p id={id} role="alert" className="small warn">
        {graph.error.message}
      </p>
    );
  }
  return <Body id={id} graph={graph.data} />;
}

function Waiting({ wait }: { wait: WaitingOn }) {
  return (
    <p className="small waiting">
      Waiting: {wait.reason}
      {wait.question_id && (
        <>
          {" · "}
          <Link to={`/questions/${encodeURIComponent(wait.question_id)}`}>Open the question</Link>
        </>
      )}
    </p>
  );
}

function Body({ id, graph }: { id: string; graph: GraphOut }) {
  const nodes = graph.nodes ?? [];
  const history = (graph.history ?? []).slice(0, HISTORY_SHOWN);
  const position = graph.position;
  const here = position?.node ?? null;
  const wait = position?.waiting_on ?? null;
  const next = position?.next ?? [];
  const atAwait = here === "await_outcome";
  return (
    <div id={id} className="graph-body">
      {graph.graph && <p className="muted small wrap">{graph.graph}</p>}
      {wait && !atAwait && <Waiting wait={wait} />}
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
              {n.kind === "await" && atAwait && wait && <Waiting wait={wait} />}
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
                  <span className="muted wrap">{p.save_id}</span>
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

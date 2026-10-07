import type { KeyboardEvent } from "react";
import { useSearchParams } from "react-router";
import { useOverview } from "../api/queries";
import { agentState } from "../lib/plainActivity";
import { Chat } from "./Chat";
import { Overview } from "./Overview";
import "../agents-panel.css";

type Pane = "agents" | "chat";
const PANES: Pane[] = ["agents", "chat"];

/** The home page (agents-panel): agents (with the inbox and queue under
 * them) on the left, the orchestrator chat on the right. Under 900 px the two
 * are tabs; `?pane=chat` selects the chat, no parameter the agents, so Back
 * and links work. `<Chat/>` is composed unchanged. */
export function Dashboard() {
  const [params, setParams] = useSearchParams();
  const pane: Pane = params.get("pane") === "chat" ? "chat" : "agents";
  const overview = useOverview();
  const waiting = (overview.data?.runs ?? []).filter(
    (run) => agentState(run) === "waiting on you",
  ).length;

  const choose = (next: Pane) =>
    setParams(next === "chat" ? { pane: "chat" } : {}, { replace: false });
  const onKey = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
    event.preventDefault();
    const next: Pane = pane === "agents" ? "chat" : "agents";
    choose(next);
    document.getElementById(`tab-${next}`)?.focus();
  };

  return (
    <div className="dashboard" data-pane={pane}>
      <div className="dashboard-tabs" role="tablist" aria-label="Dashboard">
        {PANES.map((name) => (
          <button
            key={name}
            id={`tab-${name}`}
            type="button"
            role="tab"
            aria-selected={pane === name}
            aria-controls={`pane-${name}`}
            aria-label={
              name === "agents" && waiting > 0 ? `Agents, ${waiting} waiting on you` : undefined
            }
            tabIndex={pane === name ? 0 : -1}
            onClick={() => choose(name)}
            onKeyDown={onKey}
          >
            {name === "agents" ? "Agents" : "Chat"}
            {name === "agents" && waiting > 0 && <span className="count">{waiting}</span>}
          </button>
        ))}
      </div>
      <div className="dash-pane dash-agents" id="pane-agents" role="tabpanel" aria-label="Agents">
        <Overview />
      </div>
      <div className="dash-pane dash-chat" id="pane-chat" role="tabpanel" aria-label="Chat">
        <Chat />
      </div>
    </div>
  );
}

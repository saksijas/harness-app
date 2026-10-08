import { useState } from "react";
import { useOverview } from "../api/queries";
import { AgentsDrawer, ChatAgents, useWide } from "../components/ChatAgents";
import { Chat } from "./Chat";
import "../chat-agents.css";

/** /chat (chat-agents): agents on the left (a drawer under 1100px), the
 * chat on the right. */
export function ChatPage() {
  const wide = useWide();
  const [open, setOpen] = useState(false);
  const overview = useOverview();
  const count = overview.data?.runs.length ?? 0;
  const button = wide ? null : (
    <button
      type="button"
      className="agents-toggle"
      aria-haspopup="dialog"
      aria-expanded={open}
      onClick={() => setOpen(true)}
    >
      Agents
      <span className="count">{count}</span>
    </button>
  );
  return (
    <div className="chat-page" data-wide={wide ? "true" : "false"}>
      {wide && (
        <aside className="chat-agents" aria-labelledby="chat-agents-heading">
          <ChatAgents />
        </aside>
      )}
      <Chat headerExtra={button} />
      {!wide && open && <AgentsDrawer onClose={() => setOpen(false)} />}
    </div>
  );
}

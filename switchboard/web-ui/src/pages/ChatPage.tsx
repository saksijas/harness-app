// repolish Task 17: the crew replaces the agents drawer (spec §13.1).
import { useState } from "react";
import { useSearchParams } from "react-router"; // Pair Task 24
import { useIsDesktop } from "../components/AppShell";
import { CrewPanel, CrewRow, readCollapsed } from "../components/CrewRow"; // repolish final fix: one readCollapsed
import { DecisionsList } from "../components/DecisionsList"; // Pair Task 24
import { Chat } from "./Chat";

// Pair Task 24: Chat · Decisions (?tab=decisions)
const TABS = [
  { id: "chat", label: "Chat" },
  { id: "decisions", label: "Decisions" },
] as const;

function ChatTabs({ tab, onPick }: { tab: string; onPick: (id: string) => void }) {
  return (
    <div className="chat-tabs" role="tablist" aria-label="Chat views">
      {TABS.map((t) => (
        <button
          key={t.id}
          type="button"
          role="tab"
          id={`chat-tab-${t.id}`}
          aria-selected={tab === t.id}
          aria-controls={`chat-panel-${t.id}`}
          tabIndex={tab === t.id ? 0 : -1}
          onClick={() => onPick(t.id)}
          onKeyDown={(e) => {
            if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
            const other = TABS.find((x) => x.id !== t.id);
            if (!other) return;
            onPick(other.id);
            document.getElementById(`chat-tab-${other.id}`)?.focus();
          }}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}
// end Pair Task 24

/** /: phones get the crew row above the chat; desktop gets the chat with the
 * crew panel on the right. */
export function ChatPage() {
  const desktop = useIsDesktop();
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const [params, setParams] = useSearchParams(); // Pair Task 24
  const tab = params.get("tab") === "decisions" ? "decisions" : "chat";
  const pick = (id: string) => setParams(id === "chat" ? {} : { tab: id }, { replace: true });
  const chat = !desktop ? (
    <div className="chat-page" data-wide="false">
      <CrewRow />
      <Chat />
    </div>
  ) : (
    <div className="chat-page" data-wide="true" data-crew-collapsed={collapsed ? "true" : "false"}>
      <Chat />
      <CrewPanel onCollapsedChange={setCollapsed} />
    </div>
  );
  return (
    <div className="chat-shell">
      <ChatTabs tab={tab} onPick={pick} />
      <div role="tabpanel" id={`chat-panel-${tab}`} aria-labelledby={`chat-tab-${tab}`} className="chat-panel">
        {tab === "decisions" ? <DecisionsList /> : chat}
      </div>
    </div>
  );
}

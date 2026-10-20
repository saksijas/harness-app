// repolish Task 17: the crew replaces the agents drawer (spec §13.1).
// CLI Chat Task 3: one top bar (tabs and search), the chat edge to edge, and
// the crew in a drawer (the footer, or `c`) in place of the panel and the row.
import { useState } from "react";
import { useSearchParams } from "react-router"; // Pair Task 24
import { CrewDrawer } from "../components/CrewDrawer"; // CLI Chat Task 3
import { DecisionsList } from "../components/DecisionsList"; // Pair Task 24
import { SearchIcon } from "../components/icons"; // CLI Chat Task 3
import { useHotkeys, type HotkeyInfo } from "../lib/hotkeys"; // CLI Chat Task 3
import { Chat } from "./Chat";

const CREW_KEYS: HotkeyInfo = { scope: "chat", labels: { c: "Open the crew" } }; // CLI Chat Task 3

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

// CLI Chat Task 3
/** /chat: one top bar (Chat · Decisions and the search toggle), then the
 * chosen tab. The crew opens in a drawer from Chat's footer or with `c` (the
 * Chat tab only; the dispatcher ignores it while typing or in a dialog). */
export function ChatPage() {
  const [params, setParams] = useSearchParams(); // Pair Task 24
  const tab = params.get("tab") === "decisions" ? "decisions" : "chat";
  const pick = (id: string) => setParams(id === "chat" ? {} : { tab: id }, { replace: true });
  const [searching, setSearching] = useState(false);
  const [crew, setCrew] = useState(false);
  useHotkeys({ c: () => setCrew(true) }, tab === "chat" && !crew, CREW_KEYS);
  return (
    <div className="chat-shell">
      <div className="chat-topbar">
        <ChatTabs tab={tab} onPick={pick} />
        {tab === "chat" && (
          <button
            type="button"
            className="icon-button"
            aria-label="Search chat"
            title="Search chat"
            aria-expanded={searching}
            onClick={() => setSearching((s) => !s)}
          >
            <SearchIcon />
          </button>
        )}
      </div>
      <div role="tabpanel" id={`chat-panel-${tab}`} aria-labelledby={`chat-tab-${tab}`} className="chat-panel">
        {tab === "decisions" ? (
          <DecisionsList />
        ) : (
          <div className="chat-page">
            <Chat searching={searching} onSearching={setSearching} onCrew={() => setCrew(true)} />
          </div>
        )}
      </div>
      <CrewDrawer open={crew} onOpenChange={setCrew} />
    </div>
  );
}
// end CLI Chat Task 3

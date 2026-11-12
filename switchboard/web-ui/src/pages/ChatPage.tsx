// repolish Task 17: the crew replaces the agents drawer (spec §13.1).
// CLI Chat Task 3: one top bar (tabs and search), the chat edge to edge, and
// the crew in a drawer (the footer, or `c`) in place of the panel and the row.
import { useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router"; // Pair Task 24; 051 Task 4
import { type ChatSession, useChatSessions, useNewSession } from "../api/chatSessions"; // 051 Task 4
import { useIsDesktop } from "../components/AppShell"; // 051 Task 4
import { SessionHeader } from "../components/chat/SessionHeader"; // 051 Task 4
import { CrewDrawer } from "../components/CrewDrawer"; // CLI Chat Task 3
import { ErrorNotice } from "../components/Notice"; // 051 Task 4
import { type SideRow, SessionSidebar } from "../components/sessions/SessionSidebar"; // 051 Task 4
import { displayTitle, groupByDay, isCurrentDot } from "../components/sessions/sessionText"; // 051 Task 4
import { Sheet } from "../components/Sheet"; // 051 Task 4
import { ListSkeleton } from "../components/Skeleton"; // 051 Task 4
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

// 051 Task 4 (spec 2026-11-03-051 §8): past sessions on the side
export const chatPath = (id?: string) => (id ? `/chat/${encodeURIComponent(id)}` : "/chat");

function sideRow(s: ChatSession): SideRow {
  return {
    id: s.id,
    to: s.current ? chatPath() : chatPath(s.id),
    title: displayTitle(s.title),
    dot: isCurrentDot(s) ? (
      <span className="session-dot" role="img" aria-label="current: Telegram talks to it" />
    ) : (
      <span className="ss-dot-gap" aria-hidden="true" />
    ),
    line: `${new Date(s.last_at).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })} · ${s.messages}`,
  };
}

function ChatSessions({ rows, selected, onPicked }: { rows: ChatSession[]; selected: string | null; onPicked?: () => void }) {
  const make = useNewSession();
  const navigate = useNavigate();
  return (
    <SessionSidebar
      label="Chat sessions"
      searchLabel="Search sessions"
      selected={selected}
      onPicked={onPicked}
      emptyText={["No sessions yet.", "No session matches."]}
      newAction={
        <>
          <button
            type="button"
            className="button ss-new"
            disabled={make.isPending}
            onClick={() =>
              make.mutate(undefined, {
                onSuccess: () => {
                  onPicked?.();
                  navigate(chatPath());
                },
              })
            }
          >
            {make.isPending ? "Finishing the current reply…" : "New session"}
          </button>
          {make.isError && (
            <ErrorNotice
              error={make.error}
              title="No new session"
              onRetry={() => make.mutate(undefined, { onSuccess: () => { onPicked?.(); navigate(chatPath()); } }) /* 083 T6 */}
            />
          )}
        </>
      }
      group={(query) => {
        const g = groupByDay(rows, new Date(), query);
        return {
          groups: g.groups.map((x) => ({ key: x.label, label: x.label, rows: x.rows.map(sideRow) })),
          archived: g.archived.map(sideRow),
        };
      }}
    />
  );
}
// end 051 Task 4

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
  // 051 Task 4: /chat is the current session, /chat/<id> a past one
  const desktop = useIsDesktop();
  const { sessionId } = useParams();
  const sessions = useChatSessions();
  const [drawer, setDrawer] = useState(false);
  const rows = sessions.data ?? [];
  const current = rows.find((s) => s.current);
  const shown = sessionId ? rows.find((s) => s.id === sessionId) : current;
  const onScreen = sessionId ?? current?.id;
  const side = sessions.isError ? (
    <ErrorNotice error={sessions.error} title="Could not load the sessions" onRetry={() => void sessions.refetch()} />
  ) : sessions.isPending ? (
    <ListSkeleton label="Loading the sessions" />
  ) : (
    <ChatSessions rows={rows} selected={onScreen ?? null} onPicked={() => setDrawer(false)} />
  );
  const missing = sessionId && sessions.isSuccess && !shown;
  // end 051 Task 4
  const shell = (
    <div className="chat-shell">
      <div className="chat-topbar">
        {/* 051 Task 4: the sessions drawer on a phone */}
        {!desktop && tab === "chat" && (
          <button type="button" className="ghost" onClick={() => setDrawer(true)}>
            Sessions
          </button>
        )}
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
            {/* 051 Task 4: the thread of the session on screen */}
            {shown && <SessionHeader session={shown} />}
            {missing ? (
              <p className="muted">
                No such session. <Link to={chatPath()}>Open the current one</Link>.
              </p>
            ) : (
              <Chat
                key={onScreen ?? "current"}
                session={onScreen}
                searching={searching}
                onSearching={setSearching}
                onCrew={() => setCrew(true)}
              />
            )}
          </div>
        )}
      </div>
      <CrewDrawer open={crew} onOpenChange={setCrew} />
    </div>
  );
  // 051 Task 4
  if (tab !== "chat") return shell;
  if (!desktop)
    return (
      <>
        <Sheet open={drawer} onOpenChange={setDrawer} title="Sessions">
          {side}
        </Sheet>
        {shell}
      </>
    );
  return (
    <div className="chat-sessions">
      {side}
      {shell}
    </div>
  );
  // end 051 Task 4
}
// end CLI Chat Task 3

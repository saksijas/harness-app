import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useApprovals, useConversation, useInbox, useOverview } from "../api/queries";
import type {
  ApprovalCardData,
  ApprovalGroupData,
  Approvals,
  Message,
  Overview, // repolish Task 20
  Question,
} from "../api/types";
// chat approvals
import { ApprovalCard, ApprovalGroup, allowAnswer } from "../components/ApprovalCard";
import { ConnectorApprovalCards } from "../components/ConnectorApprovalCards"; // Connectors Task 8
import { McpInstallCards } from "../components/McpInstallCards"; // 049 Task 10
import { ChatQuestionCard } from "../components/QuestionCard"; // repolish Task 19: the chat variant
import { DecisionDock, DockedNote } from "../components/DecisionDock"; // P2e Task 6
import { openDecisions } from "../lib/decisions"; // P2e Task 6; Pair Task 26: dockOf became openDecisions
import { ArrowDownIcon } from "../components/icons"; // CLI Chat Task 3: the pill and the search moved
import { useHotkeys, type HotkeyInfo } from "../lib/hotkeys"; // repolish Task 25
// repolish Task 25
const CHAT_KEYS: HotkeyInfo = { scope: "chat", labels: { a: "Allow the docked decision", d: "Deny the docked decision" } };
// end repolish Task 25
// end chat approvals
import { ChatSearch } from "../components/chat/ChatSearch";
import { ChatFooter } from "../components/chat/ChatFooter"; // CLI Chat Task 3
import { Composer } from "../components/chat/Composer";
import { type MessageView, MessageRow } from "../components/chat/MessageRow";
import { NoticeLine } from "../components/NoticePill"; // repolish Task 18; CLI Chat Task 5: a line, not a pill
import { WorkingIndicator } from "../components/WorkingIndicator"; // repolish Task 20
import { toolLine } from "../components/orchestratorTools"; // repolish Task 20
import { useThreadScroll } from "../components/chat/useThreadScroll";
import { type Entry, buildRows, foldProtected, openingTarget, shouldFold } from "../lib/chatModel";
import { readSeen, writeSeen } from "../lib/chatSeen";
import {
  type Send,
  newSend,
  reconcileSends,
  retrySend,
  sendFailed,
  sendPosted,
} from "../lib/chatSend";
import { dayKey } from "../lib/chatTime";
import type { Attached } from "../lib/attachments"; // attachments Task 5
import { useLiveEvents } from "../live/LiveEvents";
// repolish Task 19
import { useNavigate } from "react-router";
import { DecisionCard, deliveryCards } from "../components/DecisionCard";
import { TaskDraftCard } from "../components/TaskDraftCard"; // repolish Task 24
import { ErrorNotice, plainError } from "../components/Notice";
import { EmptyState } from "../components/EmptyState"; // 083 T6
import { ListSkeleton } from "../components/Skeleton";
// end repolish Task 19

/** The orchestrator conversation (Telegram and dashboard messages alike).
 * Message text is untrusted: your own is React text; the orchestrator's goes
 * through the safe Markdown renderer (text only, no HTML).
 *
 * The page is one full-height column: the scrolling thread, the dock, the
 * composer and the CLI footer (CLI Chat Task 3: the top bar with the tabs
 * and the search toggle is ChatPage's; the footer's counts open the crew).
 * The thread holds the messages (grouped, with local times and day
 * separators) and, in time order, the approval cards (chat
 * approvals): permission questions from Core's data only, the "Always allow"
 * confirmations and the other questions waiting on the operator. `a` / `d`
 * answer the docked (oldest open) card while the composer is empty and not
 * focused. */
// CLI Chat Task 3: the search toggle lives in ChatPage's top bar; onCrew opens
// the crew drawer. The defaults keep a bare <Chat /> working.
export function Chat({
  session, // 051 Task 4: the session on screen (undefined: the current one)
  searching = false,
  onSearching = () => undefined,
  onCrew = () => undefined,
}: {
  session?: string;
  searching?: boolean;
  onSearching?: (open: boolean) => void;
  onCrew?: () => void;
} = {}) {
  // end CLI Chat Task 3
  const client = useQueryClient();
  const conversation = useConversation(session); // 051 Task 4
  const [text, setText] = useState("");
  const [files, setFiles] = useState<Attached[]>([]); // attachments Task 5: the composer's
  // repolish Task 19: delivery cards open a task and fill the composer.
  const navigate = useNavigate();
  const chatRef = useRef<HTMLElement>(null);
  // end repolish Task 19
  // Every message seen, by id, in conversation order: each latest-page
  // refetch and each older page is merged in, so a message that slides out
  // of the latest page (the boundary after "Load older") stays on screen.
  const [thread, setThread] = useState<Thread>(EMPTY);
  const [olderCursor, setOlderCursor] = useState<string | null | undefined>(undefined);
  // repolish Task 20: the latest operator send and what the orchestrator did since.
  const [turn, setTurn] = useState<Turn | null>(null);
  const markRef = useRef(0); // highest live event id seen
  // end repolish Task 20
  // chat approvals: the cards (Core's), other operator questions, notices
  const approvals = useApprovals();
  const inbox = useInbox();
  const overview = useOverview(); // repolish Task 24
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const items = approvalItems(approvals.data, inbox.data?.questions ?? [], expanded);
  // P2e Task 6: the oldest open decision docks above the composer.
  // Pair Task 26: the previous and next arrows pick which open decision docks;
  // none picked (or the pick answered) is the oldest.
  const openList = openDecisions(items.map((item) => ({ key: item.key, at: item.at, open: item.waiting > 0 && !item.notice })));
  const [pickedKey, setPickedKey] = useState<string | null>(null);
  const pickedAt = Math.max(0, openList.findIndex((e) => e.key === pickedKey));
  const dock = { current: openList[pickedAt] ?? null, total: openList.length, position: pickedAt + 1 };
  const stepDock = (delta: number) => {
    const next = openList[(pickedAt + delta + openList.length) % openList.length];
    if (next) setPickedKey(next.key);
  };
  const docked = dock.current ? items.find((item) => item.key === dock.current!.key) ?? null : null;
  // end Pair Task 26
  const everDocked = useRef(false);
  if (docked) everDocked.current = true;
  // end P2e Task 6
  const hotkey = useMutation({
    mutationFn: async ({ target, allow }: { target: Pending; allow: boolean }) => {
      if (target.ids.length === 1) {
        return unwrap(
          api.POST("/api/questions/{question_id}/answer", {
            params: { path: { question_id: target.ids[0]! } },
            body: { answer: allowAnswer(allow) },
          }),
        );
      }
      return unwrap(
        api.POST("/api/approvals/answer", { body: { question_ids: target.ids, allow } }),
      );
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: keys.approvals });
      void client.invalidateQueries({ queryKey: keys.inbox });
    },
  });
  const press = (allow: boolean) => {
    const target = docked?.pending; // P2e Task 6: the oldest open one, the one shown in the dock
    if (!target) return;
    // Pair Task 26 fix 2: a one-line row that hides part of what it asks (a cut
    // command, a collapsed group) is opened by the key, never answered by it.
    const row = document.querySelector('.decision-dock [data-hotkey-safe="false"]');
    if (row) {
      row.querySelector<HTMLElement>(".compact-toggle")?.click();
      return;
    }
    // end Pair Task 26
    if (!hotkey.isPending) hotkey.mutate({ target, allow });
  };
  // useHotkeys ignores keys typed into the composer (or any field).
  useHotkeys({ a: () => press(true), d: () => press(false) }, text === "" && docked?.pending != null, CHAT_KEYS); // repolish Task 25
  // end chat approvals
  const head = conversation.data?.messages;
  useEffect(() => {
    if (head) setThread((current) => merge(current, head, "newer"));
  }, [head]);

  // repolish Task 20: this turn's steps are the orchestrator.tool events since
  // the send. Its reply ends the turn; the reply_to_user tool event lands
  // after the reply's message and is not a step.
  useLiveEvents((event) => {
    if (event.kind === "orchestrator.tool" && event.data.tool !== "reply_to_user") {
      const line = toolLine(event.data.tool); // ruling C19: fixed sentences, no ids
      const id = event.id;
      // only this turn's steps: ids above the high-water mark taken at the send
      // (server ids, so a skewed browser clock cannot matter)
      setTurn((t) =>
        t && t.replyAt === null && id > t.mark
          ? { ...t, lines: [...t.lines, line], lastEventAt: Date.now() }
          : t,
      );
    }
    markRef.current = Math.max(markRef.current, event.id);
  });
  // end repolish Task 20

  const loadOlder = useMutation({
    mutationFn: (before: string) =>
      unwrap(api.GET("/api/conversation", { params: { query: { before, limit: 50, session } } })), // 051 Task 4
    onSuccess: (page) => {
      scroll.keepPlace(); // before the older messages are merged in
      setThread((current) => merge(current, page.messages, "older"));
      setOlderCursor(page.next_before ?? null);
    },
  });

  const page = conversation.data;
  // Until the first merge lands (one effect later) show the page itself.
  const shown = useMemo(
    () => (thread.order.length ? thread.order.map((id) => thread.byId.get(id)!) : (page?.messages ?? [])),
    [thread, page?.messages],
  );

  // repolish Task 20: a refetch that shows a reply newer than the send ends the
  // turn even when the stream missed its message.recorded.
  // Server data only: the operator's own message (not seen at send) gives the
  // start; the reply is an orchestrator message not seen at send, created at or
  // after it. "Worked for" is the difference of those two server timestamps.
  useEffect(() => {
    setTurn((t) => {
      if (!t || t.replyAt !== null) return t;
      const mine = shown.find(
        (m) => m.direction === "user_to_orch" && !t.seen.has(m.id) && m.text === t.text,
      );
      const sentAt = mine ? Date.parse(mine.created_at) : t.serverSentAt;
      // repolish final fix (B-I2): a notice is not a reply, and no reply is
      // taken before the operator's own copy gives the start (the 60 s
      // "No reply yet" exit covers a missed copy).
      const reply =
        sentAt === null
          ? undefined
          : shown.find(
              (m) =>
                m.direction === "orch_to_user" &&
                m.kind !== "notice" &&
                !t.seen.has(m.id) &&
                Date.parse(m.created_at) >= sentAt,
            );
      // end repolish final fix
      if (reply) return { ...t, serverSentAt: sentAt, replyAt: Date.parse(reply.created_at) };
      return sentAt === t.serverSentAt ? t : { ...t, serverSentAt: sentAt };
    });
  }, [shown]);
  // end repolish Task 20

  // Optimistic sends: a message shows the moment it is sent, with Retry if it
  // fails, and goes when the server's own copy arrives.
  const [sends, setSends] = useState<Send[]>([]);
  const counter = useRef(0);
  const dispatch = async (send: Send) => {
    try {
      // attachments Task 5: with the files it sends
      const ids = send.attachments.map((f) => f.id);
      // 051 Task 4: sent in the session on screen (made current first, spec §4)
      await unwrap(api.POST("/api/chat", { body: { text: send.text, attachment_ids: ids, session } }));
      setSends((cur) => cur.map((s) => (s.id === send.id ? sendPosted(s, Date.now()) : s)));
    } catch (error) {
      const reason = plainError(error);
      setTurn((t) => (t?.id === send.id ? null : t)); // repolish Task 20: only its own turn
      setSends((cur) => cur.map((s) => (s.id === send.id ? sendFailed(s, reason) : s)));
    } finally {
      void client.invalidateQueries({ queryKey: keys.conversation });
    }
  };
  // The newest event id the client knows: the live stream's, or the overview's.
  const markNow = () =>
    Math.max(markRef.current, client.getQueryData<Overview>(keys.overview)?.last_event_id ?? 0);
  const submit = () => {
    const body = text.trim();
    // attachments Task 5: the uploaded files go with it (never while one is
    // still uploading); a failed upload stays in the composer.
    const ready = files.filter((f) => f.state === "ready" && f.id);
    if ((!body && !ready.length) || files.some((f) => f.state === "uploading")) return;
    if (!page?.orchestrator_on) return;
    counter.current += 1;
    const sent = ready.map((f) => ({ id: f.id!, name: f.name }));
    const send = newSend(`s${counter.current}`, body, new Date().toISOString(), [...shown, ...sends], sent);
    for (const f of ready) if (f.preview) URL.revokeObjectURL?.(f.preview);
    setFiles((cur) => cur.filter((f) => !ready.includes(f)));
    // end attachments Task 5
    setSends((cur) => [...cur, send]);
    setTurn(newTurn(send, shown, markNow())); // repolish Task 20: shows at once
    setText("");
    void dispatch(send);
  };
  const retry = (id: string) => {
    const failed = sends.find((s) => s.id === id);
    if (!failed) return;
    const again = retrySend(failed);
    setSends((cur) => cur.map((s) => (s.id === id ? again : s)));
    setTurn(newTurn(again, shown, markNow())); // repolish Task 20
    void dispatch(again);
  };
  useEffect(() => {
    setSends((cur) => {
      const next = reconcileSends(cur, shown, Date.now());
      return next.length === cur.length ? cur : next;
    });
  }, [shown]);
  const anyPosted = sends.some((s) => s.status === "posted");
  useEffect(() => {
    if (!anyPosted) return;
    const timer = setTimeout(
      () => setSends((cur) => reconcileSends(cur, shown, Date.now() + 1)),
      61_000,
    );
    return () => clearTimeout(timer);
  }, [anyPosted, shown]);

  // What the reader had seen when the chat opened, and the messages loaded
  // at that moment: replies newer than that are "unread", the opening
  // position is their divider, and the day they sit in stays open.
  const [seenAtOpen] = useState<number | null>(readSeen);
  const opening = useRef<Set<string> | null>(null);
  if (opening.current === null && shown.length) {
    opening.current = new Set(shown.map((m) => `m:${m.id}`));
  }

  const views = new Map<string, MessageView>();
  const entries: Entry[] = [];
  const notices = new Map<string, { text: string; at: string }>(); // repolish Task 18
  for (const m of shown) {
    const key = `m:${m.id}`;
    // repolish Task 18: a notice is its own entry, never a reply.
    if (m.kind === "notice") {
      notices.set(key, { text: m.text, at: m.created_at });
      entries.push({ key, at: m.created_at, sender: "notice", text: m.text });
      continue;
    }
    // end repolish Task 18
    const mine = m.direction === "user_to_orch";
    views.set(key, { key, at: m.created_at, mine, text: m.text, channel: m.channel, attachments: m.attachments ?? [] }); // attachments Task 5
    entries.push({
      key,
      at: m.created_at,
      sender: mine ? "mine" : "theirs",
      text: m.text,
      unread:
        !mine &&
        seenAtOpen !== null &&
        (opening.current?.has(key) ?? false) &&
        Date.parse(m.created_at) > seenAtOpen,
    });
  }
  const newestAt = entries.reduce((max, e) => (e.at > max ? e.at : max), "");
  for (const s of sends) {
    const key = `s:${s.id}`;
    const at = newestAt > s.at ? newestAt : s.at; // a pending send is the newest
    views.set(key, { key, at, mine: true, text: s.text, send: s, attachments: s.attachments }); // attachments Task 5
    entries.push({ key, at, sender: "mine", text: s.text, local: true });
  }
  const cards = new Map<string, Item>();
  for (const item of items) {
    // P2e Task 6: the docked card lives below; the thread keeps a note in its place.
    cards.set(item.key, item.key === docked?.key ? { ...item, render: () => <DockedNote /> } : item);
    entries.push({ key: item.key, at: item.at, sender: "card", waiting: item.waiting > 0 });
  }
  // repolish Task 19: one delivery card per delivered task, at delivered_at.
  const delivered = inbox.data?.delivered ?? [];
  // Core closes every delivered task `done` itself (engine.finish_delivered),
  // so `done` is the delivered state: only a cancelled task reads "Closed".
  const closed = new Set(
    delivered
      .filter((d) => d.task_status === "cancelled")
      .map((d) => d.task_id),
  );
  for (const d of deliveryCards(delivered, closed)) {
    cards.set(d.key, {
      key: d.key,
      at: d.at,
      pending: null,
      waiting: 0,
      render: () => (
        <DecisionCard
          kind="delivery"
          avatar={{ role: null, status: d.resolved ? "done" : "ready" }}
          title={d.title}
          resolved={d.resolved}
          choices={[
            { label: "Review", tone: "primary", onChoose: () => navigate(`/tasks/${d.taskId}`) },
            { label: "Open PR", onChoose: () => window.open(d.url, "_blank", "noopener") },
            {
              label: "Ask for changes",
              onChoose: () => {
                setText(`About ${d.shortTitle}: `);
                chatRef.current
                  ?.querySelector<HTMLTextAreaElement>('textarea[aria-label="Message to the orchestrator"]')
                  ?.focus();
              },
            },
          ]}
        />
      ),
    });
    entries.push({ key: d.key, at: d.at, sender: "card", waiting: false });
  }
  // end repolish Task 19
  // repolish Task 24: a card for each draft the orchestrator made, at its
  // created_at; the operator's own dashboard drafts get none.
  for (const t of overview.data?.drafts ?? []) {
    if (t.origin !== "orchestrator") continue;
    const key = `td:${t.id}`;
    cards.set(key, { key, at: t.created_at, pending: null, waiting: 0, render: () => <TaskDraftCard task={t} /> });
    entries.push({ key, at: t.created_at, sender: "card", waiting: false });
  }
  // end repolish Task 24
  const waiting = items.reduce((sum, item) => sum + item.waiting, 0);

  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  const [unfolded, setUnfolded] = useState<Set<string>>(() => new Set());
  const rows = buildRows(entries, { now: new Date().toISOString(), toggled });
  const keep = foldProtected(entries);
  const target = openingTarget(entries);

  const newestTheirs = entries.reduce(
    (max, e) => (e.sender === "theirs" ? Math.max(max, Date.parse(e.at)) : max),
    0,
  );
  const [seenThrough, setSeenThrough] = useState<number | null>(seenAtOpen);
  const scroll = useThreadScroll({
    ready: shown.length > 0,
    opening: target,
    token: `${rows.length}:${rows.at(-1)?.key ?? ""}`,
    onBottom: () => {
      if (newestTheirs > 0) {
        setSeenThrough(newestTheirs);
        writeSeen(newestTheirs);
      }
    },
  });
  const unseen = entries.filter(
    (e) => e.sender === "theirs" && Date.parse(e.at) > (seenThrough ?? newestTheirs),
  ).length;

  // Search over the loaded messages; a tap jumps to the result in context.
  const [query, setQuery] = useState("");
  const [hit, setHit] = useState<string | null>(null);
  const pick = (key: string, at: string) => {
    setToggled((cur) => ({ ...cur, [dayKey(at)]: true }));
    setUnfolded((cur) => new Set(cur).add(key));
    onSearching(false); // CLI Chat Task 3
    setHit(key);
  };
  useEffect(() => {
    if (!hit) return;
    scroll.reveal(hit);
    const timer = setTimeout(() => setHit(null), 2500);
    return () => clearTimeout(timer);
  }, [hit, scroll.reveal]);

  // One polite announcement per new reply (the list itself is not live).
  const [announced, setAnnounced] = useState("");
  const lastReply = useRef<string | null | undefined>(undefined);
  // repolish final fix (B-I2): a notice is not announced as a reply
  const newestReply = [...shown].reverse().find((m) => m.direction === "orch_to_user" && m.kind !== "notice");
  // end repolish final fix
  useEffect(() => {
    if (!shown.length) return;
    const id = newestReply?.id ?? null;
    if (lastReply.current !== undefined && id !== lastReply.current && newestReply) {
      setAnnounced(`Orchestrator: ${newestReply.text.slice(0, 140)}`);
    }
    lastReply.current = id;
  }, [shown, newestReply]);

  if (conversation.isPending) return <ListSkeleton rows={5} />;
  // P2e final fix: a failed refetch keeps the conversation on screen with a notice above it
  if (!page) return <ErrorNotice error={conversation.error} onRetry={() => void conversation.refetch()} />;
  const cursor = olderCursor === undefined ? page!.next_before : olderCursor;
  const off = !page!.orchestrator_on;

  // repolish Task 20: the indicator sits right after the newest operator message.
  const mineKeys = new Set(entries.filter((e) => e.sender === "mine").map((e) => e.key));
  const lastMine = [...rows].reverse().find((r) => "key" in r && mineKeys.has(r.key))?.key;
  const indicator = (key: string): ReactNode =>
    turn && key === lastMine ? (
      <li key={`working:${key}`} className="working-row" data-key="working">
        <WorkingIndicator
          sentAt={turn.serverSentAt ?? turn.replyAt ?? turn.startedAt}
          toolLines={turn.lines}
          replyAt={turn.replyAt}
          lastEventAt={turn.lastEventAt}
        />
      </li>
    ) : null;
  // end repolish Task 20

  const renderRow = (row: (typeof rows)[number]): ReactNode => {
    if (row.type === "day") {
      return (
        <li key={row.key} className="day">
          <button
            type="button"
            aria-expanded={row.open}
            onClick={() => setToggled((cur) => ({ ...cur, [row.dayKey]: !row.open }))}
          >
            {row.label}
            {row.count > 0 && ` · ${row.count} ${row.count === 1 ? "message" : "messages"}`}{" "}
            {row.open ? "▾" : "▸"}
          </button>
        </li>
      );
    }
    if (row.type === "unread") {
      return (
        <li key={row.key} className="unread-divider" data-key="unread">
          {row.count} new
        </li>
      );
    }
    // repolish Task 18
    const notice = notices.get(row.key);
    if (notice) {
      return (
        <li key={row.key} className="notice-row" data-key={row.key}>
          {/* CLI Chat Task 5 */}
          <NoticeLine text={notice.text} at={notice.at} />
          {/* end CLI Chat Task 5 */}
        </li>
      );
    }
    // end repolish Task 18
    const view = views.get(row.key);
    if (view) {
      const foldable = shouldFold(view.text, keep.has(row.key));
      return (
        <MessageRow
          key={row.key}
          message={view}
          first={row.first}
          last={row.last}
          foldable={foldable}
          folded={foldable && !unfolded.has(row.key)}
          onToggleFold={() =>
            setUnfolded((cur) => {
              const next = new Set(cur);
              if (!next.delete(row.key)) next.add(row.key);
              return next;
            })
          }
          hit={hit === row.key}
          onRetry={() => retry(view.send!.id)}
          onDiscard={() => setSends((cur) => cur.filter((s) => s.id !== view.send!.id))}
        />
      );
    }
    const card = cards.get(row.key);
    if (!card) return null;
    return (
      <li
        key={row.key}
        className={card.notice ? "approval-item notice" : "approval-item"}
        data-key={row.key}
        data-waiting={card.waiting > 0 ? "true" : undefined}
      >
        {card.render(setExpanded)}
      </li>
    );
  };

  return (
    <section className="chat" aria-labelledby="chat-heading" ref={chatRef} /* repolish Task 19 */>
      {/* CLI Chat Task 3: one top bar (ChatPage); the heading stays for screen readers */}
      <h1 id="chat-heading" className="sr-only">
        Orchestrator
      </h1>
      {/* end CLI Chat Task 3 */}
      {conversation.isError && <ErrorNotice error={conversation.error} onRetry={() => void conversation.refetch()} />}
      {searching && (
        <ChatSearch
          entries={entries}
          query={query}
          onQuery={setQuery}
          onPick={pick}
          canLoadOlder={cursor != null}
        />
      )}
      {off && (
        <p role="status" className="muted chat-status">
          The orchestrator is off. Questions and runs still work here.
        </p>
      )}
      <ConnectorApprovalCards /> {/* Connectors Task 8 */}
      <McpInstallCards /> {/* 049 Task 10 */}
      <div className="chat-body">
        <div className="chat-scroll" ref={scroll.ref} onScroll={scroll.onScroll}>
          {cursor != null && (
            <button
              type="button"
              disabled={loadOlder.isPending}
              onClick={() => {
                scroll.keepPlace();
                loadOlder.mutate(cursor);
              }}
            >
              Load older
            </button>
          )}
          {/* 083 T6: every error offers Retry */}
          {loadOlder.error && (
            <ErrorNotice
              error={loadOlder.error}
              onRetry={
                cursor != null
                  ? () => {
                      scroll.keepPlace();
                      loadOlder.mutate(cursor);
                    }
                  : undefined
              }
            />
          )}
          {rows.length === 0 && (
            <EmptyState title="No messages yet." body="Ask the orchestrator for something in the box below." />
          )}
          {/* end 083 T6 */}
          <ol className="messages" aria-label="Conversation">
            {rows.map((row) => [renderRow(row), indicator(row.key)] /* repolish Task 20 */)}
          </ol>
        </div>
        {!scroll.atBottom && (
          <div className="jump-wrap">
            <button
              type="button"
              className="jump"
              aria-label={`Latest${unseen > 0 ? ` · ${unseen} new` : ""}`}
              onClick={scroll.jumpToLatest}
            >
              <ArrowDownIcon />
              {unseen > 0 && (
                <span className="jump-count" aria-hidden="true">
                  {unseen}
                </span>
              )}
            </button>
          </div>
        )}
      </div>
      <div className="sr-only" aria-live="polite">
        {announced}
      </div>
      <div className="chat-status">
        {/* chat approvals */}
        {hotkey.error && (
          <ErrorNotice
            error={hotkey.error}
            onRetry={hotkey.variables ? () => hotkey.mutate(hotkey.variables!) : undefined /* 083 T6 */}
          />
        )}
        {/* end chat approvals */}
      </div>
      {/* P2e Task 6 */}
      {(docked || everDocked.current) && (
        <DecisionDock total={dock.total} position={dock.position} onStep={stepDock} focusKey={docked?.key ?? null}>
          {/* keyed: each decision gets its own answer state */}
          {docked && <div key={docked.key}>{docked.render((update) => setExpanded(update), true)}</div>}
        </DecisionDock>
      )}
      {/* end P2e Task 6 */}
      <Composer value={text} onChange={setText} onSend={submit} off={off} files={files} onFilesChange={setFiles} />
      {/* CLI Chat Task 3: the footer's "need you" jumps to the oldest open decision (the old pill's job) */}
      <ChatFooter
        off={off}
        waiting={waiting}
        lastReplyAt={newestReply?.created_at ?? null}
        onNeedYou={() => scroll.revealWaiting()}
        onCrew={onCrew}
      />
      {/* end CLI Chat Task 3 */}
    </section>
  );
}

// repolish Task 20
interface Turn {
  id: string; // the send it belongs to
  text: string;
  mark: number; // event-id high-water mark at the send
  seen: Set<string>; // message ids shown at the send
  serverSentAt: number | null; // the operator message's server created_at
  replyAt: number | null; // the reply's server created_at
  startedAt: number; // browser clock: only local elapsed time
  lastEventAt: number; // browser clock
  lines: string[];
}

function newTurn(send: Send, shown: Message[], mark: number): Turn {
  const now = Date.now();
  return {
    id: send.id,
    text: send.text,
    mark,
    seen: new Set(shown.map((m) => m.id)),
    serverSentAt: null,
    replyAt: null,
    startedAt: now,
    lastEventAt: now,
    lines: [],
  };
}
// end repolish Task 20

interface Thread {
  order: string[]; // message ids, oldest first
  byId: Map<string, Message>;
}

const EMPTY: Thread = { order: [], byId: new Map() };

/** Merge a page (contiguous, oldest first) into the thread. Known messages
 * keep their place (their content is refreshed); unknown ones go next to
 * their neighbour in the page, or, when the page shares nothing with the
 * thread, before it ("older") or after it ("newer"). */
export function merge(thread: Thread, page: Message[], side: "older" | "newer"): Thread {
  const byId = new Map(thread.byId);
  const order = [...thread.order];
  const firstKnown = page.findIndex((m) => byId.has(m.id));
  if (firstKnown === -1) {
    const ids = page.map((m) => m.id);
    for (const m of page) byId.set(m.id, m);
    return { order: side === "older" ? [...ids, ...order] : [...order, ...ids], byId };
  }
  // Before the first known message: insert just ahead of it, in page order.
  const lead = page.slice(0, firstKnown);
  order.splice(order.indexOf(page[firstKnown]!.id), 0, ...lead.map((m) => m.id));
  // From there on: each unknown message goes right after its predecessor.
  for (let i = firstKnown + 1; i < page.length; i++) {
    const m = page[i]!;
    if (!byId.has(m.id)) order.splice(order.indexOf(page[i - 1]!.id) + 1, 0, m.id);
    byId.set(m.id, m);
  }
  for (const m of page.slice(0, firstKnown + 1)) byId.set(m.id, m);
  return { order, byId };
}

// chat approvals ------------------------------------------------------------

/** What `a` / `d` answer: one card's id, or a group's ids. */
export interface Pending {
  at: string;
  ids: string[];
}

type Expand = (update: (current: Set<string>) => Set<string>) => void;

interface Item {
  key: string;
  at: string;
  pending: Pending | null;
  /** How many questions this item asks of the operator (0 for a notice). */
  waiting: number;
  notice?: boolean;
  render: (expand: Expand, docked?: boolean) => ReactNode; // Pair Task 26: docked
}

/** Cards, groups, notices and the other operator questions as thread
 * items. A pending card in a group shows once, as the group, at its newest
 * member's time, unless "Review each" expanded the group. */
export function approvalItems(
  data: Approvals | undefined,
  questions: Question[],
  expanded: Set<string>,
): Item[] {
  const items: Item[] = [];
  const cards = data?.cards ?? [];
  const grouped = new Set<string>();
  for (const g of data?.groups ?? []) {
    if (expanded.has(g.key)) continue;
    for (const id of g.question_ids) grouped.add(id);
    items.push(groupItem(g, cards));
  }
  for (const c of cards) {
    if (!grouped.has(c.question_id)) items.push(cardItem(c));
  }
  for (const n of data?.notices ?? []) {
    items.push({
      key: `n:${n.id}`,
      at: n.at,
      pending: null,
      waiting: 0,
      notice: true,
      render: () => (
        <p className="muted small" role="status">
          {n.text}
        </p>
      ),
    });
  }
  // The other questions waiting on the operator (gates, decisions,
  // failures, escalated routine questions), each with its own card.
  const cardIds = new Set(cards.map((c) => c.question_id));
  for (const q of questions) {
    if (cardIds.has(q.id) || (q.kind === "permission" && q.run_id)) continue;
    if (q.kind === "routine" && q.body.escalated !== true) continue;
    items.push({
      key: `q:${q.id}`,
      at: q.created_at,
      pending: null,
      waiting: 1,
      render: () => <ChatQuestionCard question={q} compact />, // repolish Task 19; Pair Task 26: one row
    });
  }
  return items;
}

function groupItem(g: ApprovalGroupData, cards: ApprovalCardData[]): Item {
  return {
    key: `g:${g.key}`,
    at: g.created_at,
    pending: { at: g.created_at, ids: g.question_ids },
    waiting: g.question_ids.length,
    render: (expand) => (
      <ApprovalGroup
        compact // Pair Task 26
        group={g}
        cards={cards}
        expanded={false}
        onExpand={() => expand((s) => new Set(s).add(g.key))}
      />
    ),
  };
}

function cardItem(c: ApprovalCardData): Item {
  const pending = c.status === "pending";
  return {
    key: `c:${c.question_id}`,
    at: c.created_at,
    pending: pending ? { at: c.created_at, ids: [c.question_id] } : null,
    waiting: pending ? 1 : 0,
    render: (_expand, docked) => <ApprovalCard card={c} compact keys={docked} />, // Pair Task 26: one row; the dock shows the a/d hint
  };
}

/** The newest pending card or group. */
export function newestPending(items: Item[]): Pending | null {
  let best: Pending | null = null;
  for (const item of items) {
    if (item.pending && (!best || item.pending.at >= best.at)) best = item.pending;
  }
  return best;
}
// end chat approvals

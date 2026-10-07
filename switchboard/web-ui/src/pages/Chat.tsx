import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useApprovals, useConversation, useInbox } from "../api/queries";
import type {
  ApprovalCardData,
  ApprovalGroupData,
  Approvals,
  Message,
  Question,
} from "../api/types";
// chat approvals
import { ApprovalCard, ApprovalGroup, allowAnswer } from "../components/ApprovalCard";
import { QuestionCard } from "../components/QuestionCard";
import { useHotkeys } from "../lib/hotkeys";
// end chat approvals
import { describeEvent } from "../lib/format";
import { useLiveEvents } from "../live/LiveEvents";

/** The orchestrator conversation (Telegram and dashboard messages alike).
 * Message text is untrusted: React text only.
 *
 * chat approvals: the thread also holds the approval cards (permission
 * questions, from Core's data only), the "Always allow" confirmations and
 * the other questions waiting on the operator, in time order. `a` / `d`
 * answer the newest pending card while the composer is empty and not
 * focused. */
export function Chat() {
  const client = useQueryClient();
  const conversation = useConversation();
  const [text, setText] = useState("");
  // Every message seen, by id, in conversation order: each latest-page
  // refetch and each older page is merged in, so a message that slides out
  // of the latest page (the boundary after "Load older") stays on screen.
  const [thread, setThread] = useState<Thread>(EMPTY);
  const [olderCursor, setOlderCursor] = useState<string | null | undefined>(undefined);
  const [working, setWorking] = useState<string | null>(null);
  // chat approvals: the cards (Core's), other operator questions, notices
  const approvals = useApprovals();
  const inbox = useInbox();
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const items = approvalItems(approvals.data, inbox.data?.questions ?? [], expanded);
  const newest = newestPending(items);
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
    if (newest && !hotkey.isPending) hotkey.mutate({ target: newest, allow });
  };
  // useHotkeys ignores keys typed into the composer (or any field).
  useHotkeys({ a: () => press(true), d: () => press(false) }, text === "" && newest !== null);
  // end chat approvals
  const head = conversation.data?.messages;
  useEffect(() => {
    if (head) setThread((current) => merge(current, head, "newer"));
  }, [head]);

  // "Working: <tool>" while the orchestrator acts. Its reply ends the turn;
  // the reply_to_user tool event lands after the reply's message, so it must
  // clear the line too, and a silent turn clears it after a minute.
  useLiveEvents((event) => {
    if (event.kind === "orchestrator.tool") {
      setWorking(event.data.tool === "reply_to_user" ? null : describeEvent(event));
    }
    if (event.kind === "message.recorded" && event.data.direction === "orch_to_user") {
      setWorking(null);
    }
  });
  useEffect(() => {
    if (working === null) return;
    const timer = setTimeout(() => setWorking(null), 60_000);
    return () => clearTimeout(timer);
  }, [working]);

  const post = useMutation({
    mutationFn: (message: string) => unwrap(api.POST("/api/chat", { body: { text: message } })),
    // The composer is locked while sending, so the text is still the sent one.
    onSuccess: () => setText(""),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.conversation }),
  });
  const loadOlder = useMutation({
    mutationFn: (before: string) =>
      unwrap(api.GET("/api/conversation", { params: { query: { before, limit: 50 } } })),
    onSuccess: (page) => {
      setThread((current) => merge(current, page.messages, "older"));
      setOlderCursor(page.next_before ?? null);
    },
  });

  if (conversation.isPending) return <p className="muted">Loading…</p>;
  if (conversation.isError) return <p role="alert">{conversation.error.message}</p>;
  const page = conversation.data;
  const cursor = olderCursor === undefined ? page.next_before : olderCursor;
  // Until the first merge lands (one effect later) show the page itself.
  const shown = thread.order.length
    ? thread.order.map((id) => thread.byId.get(id)!)
    : page.messages;
  // chat approvals: messages and cards in one thread, in time order (a
  // message and a card at the same second: the message first).
  const entries: { at: string; rank: number; node: ReactNode }[] = [
    ...shown.map((m) => ({
      at: m.created_at,
      rank: 0,
      node: (
        <li key={m.id} className={m.direction === "user_to_orch" ? "mine" : "theirs"}>
          <p>{m.text}</p>
          <span className="muted small">
            {m.channel} · {m.created_at.slice(11, 16)}
          </span>
        </li>
      ),
    })),
    ...items.map((item) => ({ at: item.at, rank: 1, node: item.render(setExpanded) })),
  ];
  entries.sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : a.rank - b.rank));
  // end chat approvals
  const submit = () => {
    if (text.trim() && !post.isPending) post.mutate(text.trim());
  };

  return (
    <section className="chat" aria-labelledby="chat-heading">
      <h2 id="chat-heading">Orchestrator</h2>
      {!page.orchestrator_on && (
        <p role="status" className="muted">
          The orchestrator is off. Questions and runs still work here.
        </p>
      )}
      {cursor != null && (
        <button type="button" disabled={loadOlder.isPending} onClick={() => loadOlder.mutate(cursor)}>
          Load older
        </button>
      )}
      {loadOlder.error && <p role="alert">{loadOlder.error.message}</p>}
      <ol className="messages" aria-label="Conversation">
        {entries.map((e) => e.node)}
      </ol>
      {/* chat approvals */}
      {newest && (
        <p className="muted small hint">
          <kbd>a</kbd> allow · <kbd>d</kbd> deny the newest request (while the message box is empty)
        </p>
      )}
      {hotkey.error && <p role="alert">{hotkey.error.message}</p>}
      {/* end chat approvals */}
      {working && (
        <p className="muted small" role="status">
          Working: {working}
        </p>
      )}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <textarea
          aria-label="Message to the orchestrator"
          rows={3}
          maxLength={32000}
          value={text}
          disabled={!page.orchestrator_on || post.isPending}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            // Enter sends; Shift+Enter is a new line. An IME composing (for
            // example Japanese input) uses Enter to confirm, never to send.
            if (event.key !== "Enter" || event.shiftKey) return;
            if (event.nativeEvent.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            submit();
          }}
        />
        <button
          type="submit"
          className="primary"
          disabled={!page.orchestrator_on || !text.trim() || post.isPending}
        >
          Send
        </button>
      </form>
      {post.error && <p role="alert">{post.error.message}</p>}
    </section>
  );
}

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
  at: string;
  pending: Pending | null;
  render: (expand: Expand) => ReactNode;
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
      at: n.at,
      pending: null,
      render: () => (
        <li key={`n:${n.id}`} className="approval-item notice">
          <p className="muted small" role="status">
            {n.text}
          </p>
        </li>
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
      at: q.created_at,
      pending: null,
      render: () => (
        <li key={`q:${q.id}`} className="approval-item">
          <QuestionCard question={q} />
        </li>
      ),
    });
  }
  return items;
}

function groupItem(g: ApprovalGroupData, cards: ApprovalCardData[]): Item {
  return {
    at: g.created_at,
    pending: { at: g.created_at, ids: g.question_ids },
    render: (expand) => (
      <li key={`g:${g.key}`} className="approval-item">
        <ApprovalGroup
          group={g}
          cards={cards}
          expanded={false}
          onExpand={() => expand((s) => new Set(s).add(g.key))}
        />
      </li>
    ),
  };
}

function cardItem(c: ApprovalCardData): Item {
  return {
    at: c.created_at,
    pending: c.status === "pending" ? { at: c.created_at, ids: [c.question_id] } : null,
    render: () => (
      <li key={`c:${c.question_id}`} className="approval-item">
        <ApprovalCard card={c} />
      </li>
    ),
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

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useConversation } from "../api/queries";
import type { Message } from "../api/types";
import { describeEvent } from "../lib/format";
import { useLiveEvents } from "../live/LiveEvents";

/** The orchestrator conversation (Telegram and dashboard messages alike).
 * Message text is untrusted: React text only. */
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
        {shown.map((m) => (
          <li key={m.id} className={m.direction === "user_to_orch" ? "mine" : "theirs"}>
            <p>{m.text}</p>
            <span className="muted small">
              {m.channel} · {m.created_at.slice(11, 16)}
            </span>
          </li>
        ))}
      </ol>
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

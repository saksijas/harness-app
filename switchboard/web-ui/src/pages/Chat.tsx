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
  const [older, setOlder] = useState<Message[]>([]);
  const [olderCursor, setOlderCursor] = useState<string | null | undefined>(undefined);
  const [working, setWorking] = useState<string | null>(null);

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
    onSuccess: () => setText(""),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.conversation }),
  });
  const loadOlder = useMutation({
    mutationFn: (before: string) =>
      unwrap(api.GET("/api/conversation", { params: { query: { before, limit: 50 } } })),
    onSuccess: (page) => {
      setOlder((messages) => [...page.messages, ...messages]);
      setOlderCursor(page.next_before ?? null);
    },
  });

  if (conversation.isPending) return <p className="muted">Loading…</p>;
  if (conversation.isError) return <p role="alert">{conversation.error.message}</p>;
  const page = conversation.data;
  const cursor = olderCursor === undefined ? page.next_before : olderCursor;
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
        {uniqueById([...older, ...page.messages]).map((m) => (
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
          value={text}
          disabled={!page.orchestrator_on}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
              event.preventDefault();
              submit();
            }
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

function uniqueById(messages: Message[]): Message[] {
  const seen = new Set<string>();
  return messages.filter((m) => !seen.has(m.id) && Boolean(seen.add(m.id)));
}

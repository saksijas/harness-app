import { useEffect, useRef, useState } from "react";
import type { Send } from "../../lib/chatSend";
import { clock, fullStamp } from "../../lib/chatTime";
import { Markdown } from "../../lib/markdown";
import { humanSize } from "../../lib/attachments"; // attachments Task 5
import { CopyIcon, FileIcon } from "../icons"; // CLI Chat Task 4: no SparkleIcon avatar

/** One message in the thread, in look B (CLI Chat Task 4, spec §3.3): every
 * row is left-aligned and full width, a time gutter, a marker and the body.
 * Your lines are plain text on a faint tint; the orchestrator's render light,
 * safe Markdown (text only: no raw HTML, https links with rel=noopener
 * noreferrer, see lib/markdown.tsx). A group's first row shows the local time
 * and the marker (`›` yours, `●` the orchestrator's); grouped rows leave both
 * empty. No avatar and no visible name: the sender is sr-only on every row. */
export interface MessageView {
  key: string;
  at: string;
  mine: boolean;
  text: string;
  channel?: string;
  send?: Send;
  /** attachments Task 5: the message's files (a pending send knows only
   * ids and names). */
  attachments?: FileView[];
}

// attachments Task 5
export interface FileView {
  id: string;
  name: string;
  kind?: string;
  size?: number;
}

/** A sent message's files: an image is a lazy thumbnail that opens full
 * size in a new tab; any other file is a chip that downloads it. The bytes
 * come from Core (`/api/attachments/{id}`, served nosniff and sandboxed). */
export function MessageFiles({ files }: { files: FileView[] }) {
  return (
    <ul className="msg-files" aria-label="Attachments">
      {files.map((f) => {
        const href = `/api/attachments/${encodeURIComponent(f.id)}`;
        const size = f.size == null ? "" : humanSize(f.size);
        if (f.kind === "image") {
          return (
            <li key={f.id} className="msg-file image">
              <a href={href} target="_blank" rel="noopener noreferrer" title={f.name}>
                <img className="msg-thumb" src={href} alt={f.name} loading="lazy" />
              </a>
            </li>
          );
        }
        return (
          <li key={f.id} className="msg-file">
            <a className="file-chip" href={href} download={f.name} title={`Download ${f.name}`}>
              <FileIcon size={18} />
              <span className="file-chip-text">
                <span className="file-chip-name">{f.name}</span>
                {size && <span className="file-chip-meta">{size}</span>}
              </span>
            </a>
          </li>
        );
      })}
    </ul>
  );
}
// end attachments Task 5

/** Copies the reply's text (exactly `text`: no sender label, no time). */
export function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = () => {
    void navigator.clipboard?.writeText(text).then(
      () => {
        setCopied(true);
        clearTimeout(timer.current);
        timer.current = setTimeout(() => setCopied(false), 1500);
      },
      () => undefined,
    );
  };
  return (
    <button type="button" className="copy ghost" title="Copy" onClick={copy}>
      <CopyIcon />
      <span className="sr-only" aria-live="polite">
        {copied ? "Copied" : "Copy"}
      </span>
    </button>
  );
}

export function MessageRow({
  message,
  first,
  last,
  foldable,
  folded,
  onToggleFold,
  hit,
  onRetry,
  onDiscard,
}: {
  message: MessageView;
  first: boolean;
  last: boolean;
  foldable: boolean;
  folded: boolean;
  onToggleFold: () => void;
  hit: boolean;
  onRetry: () => void;
  onDiscard: () => void;
}) {
  const who = message.mine ? "You" : "Orchestrator";
  const send = message.send;
  const classes = [
    "msg",
    message.mine ? "mine" : "theirs",
    first ? "first" : "",
    last ? "last" : "",
    send ? send.status : "",
    hit ? "hit" : "",
  ]
    .filter(Boolean)
    .join(" ");
  // CLI Chat Task 4: look B (spec §3.3): a time gutter and a marker on a
  // group's first row, the body beside them; no avatar, no name label.
  const telegram = message.channel === "telegram";
  return (
    <li className={classes} data-key={message.key} data-role={message.mine ? "you" : "agent"} /* 048 Task 8: the terminal look's marker */>
      {first ? (
        <time className="msg-gutter" dateTime={message.at} title={fullStamp(message.at)}>
          {clock(message.at)}
        </time>
      ) : (
        <span className="msg-gutter" />
      )}
      <span className="msg-mark" aria-hidden="true">
        {first ? (message.mine ? "›" : "●") : ""}
      </span>
      <div className="msg-body">
      <span className="sr-only">{who}: </span>
      {/* attachments Task 5 */}
      {message.attachments && message.attachments.length > 0 && <MessageFiles files={message.attachments} />}
      {(message.text || !message.attachments?.length) && (
        <div className={folded ? "msg-text folded" : "msg-text"}>
          {message.mine ? message.text : <Markdown text={message.text} />}
        </div>
      )}
      {/* end attachments Task 5 */}
      {foldable && (
        <button type="button" className="msg-fold" aria-expanded={!folded} onClick={onToggleFold}>
          {folded ? "Show more" : "Show less"}
        </button>
      )}
      {first && telegram && <p className="msg-dim">via Telegram</p>}
      {/* end CLI Chat Task 4 */}
      {send && send.status !== "failed" && <p className="msg-state">Sending…</p>}
      {send?.status === "failed" && (
        <div className="msg-state">
          <p role="alert">Not sent: {send.error}</p>
          <div className="actions">
            <button type="button" onClick={onRetry}>
              Retry
            </button>
            <button type="button" onClick={onDiscard}>
              Discard
            </button>
          </div>
        </div>
      )}
      {!message.mine && !send && (
        <span className="msg-copy">
          <CopyButton text={message.text} />
        </span>
      )}
      </div>
    </li>
  );
}

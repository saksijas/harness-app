// 047 Task 8: the jam's `❯` composer. Enter sends, Shift+Enter is a new line.
import { useState, type KeyboardEvent, type ReactNode } from "react";

export function JamComposer({
  onSend,
  disabled,
  busy,
  placeholder,
  above,
}: {
  onSend: (text: string) => Promise<unknown>;
  disabled?: string | null; // why it cannot send now
  busy?: boolean;
  placeholder: string;
  above?: ReactNode;
}) {
  const [text, setText] = useState("");
  const send = async () => {
    const t = text.trim();
    if (!t || disabled || busy) return;
    try {
      await onSend(t);
      setText("");
    } catch {
      // the caller shows the error; the draft stays
    }
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send();
    }
  };
  return (
    <div className="jam-composer">
      {above}
      <div className="jam-prompt">
        <span className="jam-caret" aria-hidden="true">
          ❯
        </span>
        <textarea
          aria-label={placeholder}
          placeholder={disabled ?? placeholder}
          value={text}
          rows={Math.min(8, Math.max(1, text.split("\n").length))}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKey}
          disabled={Boolean(disabled)}
        />
        <button type="button" onClick={() => void send()} disabled={Boolean(disabled) || busy || !text.trim()}>
          Send
        </button>
      </div>
    </div>
  );
}

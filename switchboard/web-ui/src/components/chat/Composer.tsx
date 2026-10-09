import { useLayoutEffect, useRef } from "react";
import { ArrowUpIcon } from "../icons";
import { useNewTask } from "../NewTaskSheet"; // repolish Task 6

/** The docked composer. It grows with the text up to six lines (the CSS caps
 * the height), then scrolls inside itself. Enter sends; Shift+Enter is a new
 * line; an IME composing (for example Japanese input) uses Enter to confirm,
 * never to send. */
export function Composer({
  value,
  onChange,
  onSend,
  off,
}: {
  value: string;
  onChange: (value: string) => void;
  onSend: () => void;
  off: boolean;
}) {
  const newTask = useNewTask(); // repolish Task 6
  const box = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || !el.scrollHeight) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [value]);
  return (
    <form
      className="composer"
      onSubmit={(event) => {
        event.preventDefault();
        onSend();
      }}
    >
      {/* repolish Task 6 */}
      <button type="button" className="composer-plus" aria-label="New task" onClick={() => newTask.open()}> {/* repolish Task 24: open takes a prefill */}
        +
      </button>
      {/* end repolish Task 6 */}
      <textarea
        ref={box}
        aria-label="Message to the orchestrator"
        placeholder="Message the orchestrator…"
        rows={1}
        maxLength={32000}
        value={value}
        disabled={off}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.shiftKey) return;
          if (event.nativeEvent.isComposing || event.keyCode === 229) return;
          event.preventDefault();
          onSend();
        }}
      />
      <button type="submit" className="send" data-state={off || !value.trim() ? "idle" : "ready"} aria-label="Send" disabled={off || !value.trim()}>
        <ArrowUpIcon />
      </button>
    </form>
  );
}

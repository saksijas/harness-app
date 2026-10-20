import { NamedIcon } from "./icons";
import { relativeTime } from "../lib/chatTime"; // repolish Task 7

/** repolish Task 18: a notice is a centred pill, never an orchestrator
 * bubble. The text is React text, so markup in it stays text. */
export function NoticePill({ text, at }: { text: string; at: string }) {
  return (
    <div className={text.includes("\n") ? "notice-pill multiline" : "notice-pill"} role="note">
      <NamedIcon name="alert" />
      <span className="notice-text">{text}</span>
      <time dateTime={at} title={new Date(at).toLocaleString()}>
        {relativeTime(at)}
      </time>
    </div>
  );
}

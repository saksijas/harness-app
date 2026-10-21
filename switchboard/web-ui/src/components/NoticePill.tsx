import { relativeTime } from "../lib/chatTime"; // repolish Task 7

// CLI Chat Task 5: in the thread a notice is one dim monospace line (spec
// §3.3), never an orchestrator reply; it replaced repolish Task 18's centred
// pill. The text is React text, so markup in it stays text, and a multi-line
// notice (a settings change's diff) keeps every line (pre-wrap in the CSS).
export function NoticeLine({ text, at }: { text: string; at: string }) {
  return (
    <p className={text.includes("\n") ? "notice-line multiline" : "notice-line"} role="note">
      <span aria-hidden="true">ⓘ </span>
      <span className="notice-text">{text}</span>
      {" · "}
      <time dateTime={at} title={new Date(at).toLocaleString()}>
        {relativeTime(at)}
      </time>
    </p>
  );
}
// end CLI Chat Task 5

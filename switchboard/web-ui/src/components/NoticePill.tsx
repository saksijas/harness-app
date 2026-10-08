import { NamedIcon } from "./icons";
import { ago } from "../lib/format";

/** repolish Task 18: a notice is a centred pill, never an orchestrator
 * bubble. The text is React text, so markup in it stays text. */
export function NoticePill({ text, at }: { text: string; at: string }) {
  return (
    <div className="notice-pill" role="note">
      <NamedIcon name="alert" />
      <span className="notice-text">{text}</span>
      <time dateTime={at} title={new Date(at).toLocaleString()}>
        {ago(at)}
      </time>
    </div>
  );
}

// P2e Task 3: the one status pill (UI review U1, U15). Ring + icon + word,
// never colour alone; the word comes from lib/status.ts. `showWord={false}`
// is the ring alone (rows, avatars), its word the accessible name.
import { ringFor, type Pill } from "../lib/status";
import { NamedIcon } from "./icons";

export function StatusPill({
  status,
  size = "sm",
  showWord = true,
}: {
  status: Pill;
  size?: "sm" | "md";
  showWord?: boolean;
}) {
  const motion = status.pulse ? ringFor(status.key).motion : "none";
  const classes = ["status", `status-${status.tone}`, `status-${motion}`, `status-${size}`];
  if (showWord) classes.unshift("status-pill");
  return (
    <span
      className={classes.join(" ")}
      data-status={status.key}
      role={showWord ? undefined : "img"}
      aria-label={showWord ? undefined : status.word}
    >
      <span className="status-ring" aria-hidden="true">
        <NamedIcon name={status.icon} size={size === "md" ? 16 : 12} />
      </span>
      {showWord && <span className="status-label">{status.word}</span>}
    </span>
  );
}

import { NamedIcon } from "./icons";
import { ringFor, statusLabel, type Status } from "../lib/status";

/** repolish Task 2: a status is never colour alone: ring + icon + label. */
export function StatusRing({
  status,
  quietMinutes,
  showLabel = true,
  size = "sm",
}: {
  status: Status;
  quietMinutes?: number;
  showLabel?: boolean;
  size?: "sm" | "md";
}) {
  const ring = ringFor(status);
  const label = statusLabel(status, quietMinutes);
  return (
    <span
      className={`status status-${ring.tone} status-${ring.motion} status-${size}`}
      role={showLabel ? undefined : "img"}
      aria-label={showLabel ? undefined : label}
    >
      <span className="status-ring" aria-hidden="true">
        <NamedIcon name={ring.icon} size={size === "md" ? 16 : 12} />
      </span>
      {showLabel && <span className="status-label">{label}</span>}
    </span>
  );
}

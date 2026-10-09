import type { ReactNode } from "react";

// repolish Task 22
/** An account's health in words: Healthy, Not checked yet, Checking… or
 * "Can't reach account — {action}". `action` (the Check now button) follows
 * the dash only when the account cannot be reached. */
export function HealthDot({
  health,
  action,
}: {
  health: string | undefined;
  action?: ReactNode;
}) {
  const state =
    health === "ok"
      ? "ok"
      : health === "checking"
        ? "checking"
        : health === "unknown"
          ? "unchecked"
          : "bad";
  const label =
    state === "ok"
      ? "Healthy"
      : state === "checking"
        ? "Checking…"
        : state === "unchecked"
          ? "Not checked yet"
          : "Can't reach account";
  return (
    <span className="health-dot" data-state={state}>
      <span className="health-dot-mark" aria-hidden="true" />
      {label}
      {state === "bad" && action && <span aria-hidden="true"> — </span>}
      {action}
    </span>
  );
}
// end repolish Task 22

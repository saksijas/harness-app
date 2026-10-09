// repolish Task 22
/** An account's health in words: Healthy, Can't reach account or Checking…. */
export function HealthDot({ health }: { health: string | undefined }) {
  const state =
    health === "ok" ? "ok" : health === "checking" || health === "unknown" ? "checking" : "bad";
  const label =
    state === "ok" ? "Healthy" : state === "checking" ? "Checking…" : "Can't reach account";
  return (
    <span className="health-dot" data-state={state}>
      <span className="health-dot-mark" aria-hidden="true" />
      {label}
    </span>
  );
}
// end repolish Task 22

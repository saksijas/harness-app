// repolish Task 22
const weekday = (iso: string | null | undefined): string | null => {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d.toLocaleDateString([], { weekday: "short" });
};

/** How much of a limit is used. Over 100% fills the track and no more;
 * a missing or unreadable reset time is left out of the text. */
export function UsageMeter({
  percent,
  resetsAt,
  label,
}: {
  percent: number;
  resetsAt?: string | null;
  label: string;
}) {
  const shown = Math.min(100, Math.max(0, Math.round(percent)));
  const day = weekday(resetsAt);
  const text = `${Math.round(percent)}% of ${label} used${day ? ` · resets ${day}` : ""}`;
  return (
    <div className="usage-meter" data-level={shown >= 90 ? "high" : "ok"}>
      <div
        role="meter"
        className="usage-track"
        aria-label={`${label} used`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={shown}
        aria-valuetext={text}
      >
        <div className="usage-fill" style={{ width: `${shown}%` }} />
      </div>
      <span className="small muted">{text}</span>
    </div>
  );
}
// end repolish Task 22

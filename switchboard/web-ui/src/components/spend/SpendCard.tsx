// 056 Task 6 (spec 2026-11-03-056 D10, D12): Home's Spend card. Today's and
// this week's known dollars against the daily and weekly caps, the hold a cap
// put on new starts (with Lift), and the budget mode switch (frugal, normal,
// wild; "Use config" drops the Home override). A failed read shows nothing.
import { Link } from "react-router";
import { type BudgetMode, MODE_TEXT, type SpendControls, usd, useLiftCap, useSetBudgetMode, useSpendControls } from "../../api/spend";
import { plainError } from "../../lib/plainError";

const MODES: BudgetMode[] = ["frugal", "normal", "wild"];
const LABEL: Record<BudgetMode, string> = { frugal: "Frugal", normal: "Normal", wild: "Wild" };

function against(used: number, cap: number): string {
  return cap > 0 ? `${usd(used)} of ${usd(cap)}` : `${usd(used)} · no cap`;
}

// 057 D7: today's task wakes, what each cost on average, and the events
// that were folded into another wake or woke nothing
function wakesLine(w: NonNullable<SpendControls["wakes"]>): string {
  const each = w.avg_usd === null || w.avg_usd === undefined ? "no price" : `${usd(w.avg_usd)} each`;
  return `${w.count} · ${each} · ${w.coalesced} coalesced, ${w.skipped} skipped`;
}

export function SpendCard() {
  const controls = useSpendControls();
  const setMode = useSetBudgetMode();
  const lift = useLiftCap();
  const c = controls.data;
  if (!c) return null;
  const busy = setMode.isPending || lift.isPending;
  const failed = setMode.error ?? lift.error;
  const hold = c.hold;
  const note = lift.data?.note;
  return (
    <section aria-label="Spend" className="home-section spend-card">
      <div className="home-section-head">
        <h2>Spend</h2>
        <Link className="small" to="/agents/spend">
          Who spent it
        </Link>
      </div>
      <div className="spend-card-body">
        {hold && (
          <div className="spend-hold" role="status">
            <p>
              {hold.kind === "daily" ? "Daily" : "Weekly"} spend cap {usd(hold.cap)} reached ({usd(hold.used)}).{" "}
              {hold.drained ? "crew is drained: nothing new starts." : "Nothing new starts."} Work in flight goes on.
            </p>
            <button type="button" disabled={busy} onClick={() => lift.mutate()}>
              Lift
            </button>
          </div>
        )}
        <dl className="scorecard-rows">
          <div>
            <dt>Today</dt>
            <dd>{against(c.today_usd, c.daily_usd)}</dd>
          </div>
          <div>
            <dt>This week</dt>
            <dd>{against(c.week_usd, c.weekly_usd)}</dd>
          </div>
          {c.wakes && (
            <div>
              <dt>Orchestrator wakes</dt>
              <dd>{wakesLine(c.wakes)}</dd>
            </div>
          )}
        </dl>
        <fieldset className="spend-mode">
          <legend>Budget mode</legend>
          <div className="spend-mode-choices">
            {MODES.map((m) => (
              <label key={m}>
                <input
                  type="radio"
                  name="budget-mode"
                  value={m}
                  checked={c.mode === m}
                  disabled={busy}
                  onChange={() => setMode.mutate(m)}
                />
                {LABEL[m]}
              </label>
            ))}
            {c.mode_source === "home" && (
              <button type="button" disabled={busy} onClick={() => setMode.mutate(null)}>
                Use config
              </button>
            )}
          </div>
          <p className="muted small">
            {MODE_TEXT[c.mode]} {c.mode_source === "home" ? "Set on Home." : "From config."}
          </p>
        </fieldset>
        {note && <p className="muted small">{note}</p>}
        {failed && (
          <p className="fleet-error" role="alert">
            {plainError(failed)}
          </p>
        )}
      </div>
    </section>
  );
}

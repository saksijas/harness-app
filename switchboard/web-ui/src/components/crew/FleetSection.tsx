// 052 Task 6 (spec 2026-11-03-052 Controls): Home's Fleet section, shown only
// while crew is enabled. Drain and stop-all as crew reports them, the Drain /
// Undrain / Stop all controls (Lift stop-all while it is on), and the captain
// queue: the PRs crew wants the captain to land, in order, with the reason.
// Stop all asks once more first: it interrupts every running run.
import { useState } from "react";
import { flagText, useCrew, useCrewControl, type CrewAction } from "../../api/crew";
import { plainError } from "../../lib/plainError";

export function FleetSection() {
  const crew = useCrew();
  const control = useCrewControl();
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const c = crew.data;
  if (!c || !c.enabled) return null;
  const act = (action: CrewAction, why?: string) => {
    setConfirming(false);
    control.mutate({ action, reason: why }, { onSuccess: () => setReason("") });
  };
  const busy = control.isPending;
  const captain = c.captain ?? [];
  return (
    <section aria-label="Fleet" className="home-section fleet">
      <div className="home-section-head">
        <h2>Fleet</h2>
        <span className="muted">crew</span>
      </div>
      <div className="fleet-body">
        {!c.available ? (
          <p className="fleet-error" role="status">
            crew unavailable: {c.error}. Nothing starts while crew is on.
          </p>
        ) : (
          <dl className="fleet-flags">
            <div data-on={c.drain ? true : undefined}>
              <dt>Drain</dt>
              <dd>{c.drain ? flagText(c.drain) : "off"}</dd>
            </div>
            <div data-on={c.stop_all ? true : undefined}>
              <dt>Stop-all</dt>
              <dd>{c.stop_all ? flagText(c.stop_all) : "off"}</dd>
            </div>
          </dl>
        )}
        <div className="fleet-actions">
          {!c.drain && (
            <>
              <label className="fleet-field">
                <span>Reason (optional)</span>
                <input value={reason} maxLength={300} onChange={(e) => setReason(e.target.value)} />
              </label>
              <button type="button" disabled={busy} onClick={() => act("drain", reason.trim())}>
                Drain
              </button>
            </>
          )}
          {c.drain && (
            <button type="button" disabled={busy} onClick={() => act("undrain")}>
              Undrain
            </button>
          )}
          {c.stop_all ? (
            <button type="button" disabled={busy} onClick={() => act("stop-all-off")}>
              Lift stop-all
            </button>
          ) : confirming ? (
            <span className="fleet-confirm" role="group" aria-label="Confirm stop all">
              <span>Stop all? Every running run is interrupted.</span>
              <button type="button" className="danger" disabled={busy} onClick={() => act("stop-all")}>
                Yes, stop all
              </button>
              <button type="button" onClick={() => setConfirming(false)}>
                Cancel
              </button>
            </span>
          ) : (
            <button type="button" className="danger" disabled={busy} onClick={() => setConfirming(true)}>
              Stop all
            </button>
          )}
        </div>
        {control.isError && (
          <p className="fleet-error" role="alert">
            {plainError(control.error)}
          </p>
        )}
        <h3 className="fleet-captain-head">Captain queue</h3>
        {captain.length === 0 ? (
          <p className="muted">Captain queue is empty.</p>
        ) : (
          <ol className="fleet-captain" aria-label="Captain queue">
            {captain.map((p) => (
              <li key={`${p.repo}#${p.number}`}>
                <a href={`https://github.com/${p.repo}/pull/${p.number}`} target="_blank" rel="noreferrer">
                  #{p.number}
                </a>{" "}
                <span className="muted">{p.repo}</span>
                <span className="fleet-reason">{p.reason}</span>
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

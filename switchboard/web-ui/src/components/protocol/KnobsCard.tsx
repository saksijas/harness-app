// 054 Task 6 (spec 2026-11-03-054 §2): Settings → Advanced → Knobs. The
// defaults crew may tune within their bounds, read-only: the value in use,
// the config default, crew's value, the bounds and what Switchboard knows of
// the trial. Pin tells crew never to tune that knob (Switchboard registers
// it with its bounds collapsed). Shown only while crew is on.
import { knobBounds, useKnobs, usePinKnob } from "../../api/protocol";
import { plainError } from "../../lib/plainError";

export function KnobsCard() {
  const knobs = useKnobs();
  const pin = usePinKnob();
  const k = knobs.data;
  if (!k || !k.enabled) return null;
  return (
    <section aria-labelledby="knobs-heading" className="knobs-card">
      <h2 id="knobs-heading">Knobs</h2>
      <p className="muted small">
        crew tries one knob at a time for 24 hours and reverts it if the gate or tokens per merged PR get worse.
        Values change in the config file or through crew; pin a knob to keep it at its config value.
      </p>
      {pin.data?.note && <p role="status">{pin.data.note}</p>}
      {pin.isError && <p role="alert">{plainError(pin.error)}</p>}
      <ul className="knobs-list" aria-label="Knobs">
        {(k.knobs ?? []).map((r) => (
          <li key={r.key} className="knob-row" data-state={r.state}>
            <div className="knob-head">
              <strong>{r.label}</strong> <code className="small">{r.key}</code>
            </div>
            <dl className="knob-facts">
              <div>
                <dt>In use</dt>
                <dd>{String(r.effective)}</dd>
              </div>
              <div>
                <dt>Default</dt>
                <dd>{String(r.default)}</dd>
              </div>
              <div>
                <dt>crew</dt>
                <dd>{r.crew_value == null ? "–" : String(r.crew_value)}</dd>
              </div>
              <div>
                <dt>Bounds</dt>
                <dd>{knobBounds(r)}</dd>
              </div>
              <div>
                <dt>State</dt>
                <dd>{r.state}</dd>
              </div>
            </dl>
            <label className="knob-pin">
              <input
                type="checkbox"
                checked={r.pinned}
                disabled={pin.isPending}
                onChange={(e) => pin.mutate({ key: r.key, pinned: e.target.checked })}
              />{" "}
              Pin <span className="sr-only">{r.label}</span>
            </label>
          </li>
        ))}
      </ul>
    </section>
  );
}

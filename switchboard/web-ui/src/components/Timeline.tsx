// repolish Task 10
import { useState } from "react";
import type { ApiEvent } from "../api/types";
import { failedToolIds, groupSteps, stepFailed } from "../lib/steps";
import { NamedIcon, type IconName } from "./icons";

const KEY = "sb.rawLog";
function readRaw(): boolean {
  try {
    return localStorage.getItem(KEY) === "1";
  } catch {
    return false;
  }
}
function writeRaw(on: boolean) {
  try {
    localStorage.setItem(KEY, on ? "1" : "0");
  } catch {
    /* private mode */
  }
}

function text(e: ApiEvent): string {
  const s = e.step!;
  if (s.resets_at) {
    const at = new Date(s.resets_at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    return `${s.text} · Resuming at ${at}`;
  }
  return s.text;
}

function Single({ e, live, failed }: { e: ApiEvent; live: boolean; failed?: boolean }) {
  if (!e.step) {
    return (
      // repolish final fix (B-M3): plain words; the kind stays in the raw log
      <li className="tl tl-raw">
        <NamedIcon name="dot" />
        <span>An update (details in the raw log)</span>
      </li>
      // end repolish final fix
    );
  }
  const k = e.step.kind;
  return (
    <li className={`tl tl-${k}${live ? " tl-live" : ""}${failed ? " tl-failed-step tone-danger" : ""}`}>
      <NamedIcon name={(live ? "spinner" : e.step.icon) as IconName} />
      {k === "narration" ? <strong>{text(e)}</strong> : <span>{text(e)}</span>}
      {/* P2e Task 8 fix round 1: a lone failure says so in words, not only in colour */}
      {failed && <span className="tl-failed"> · failed</span>}
    </li>
  );
}

// repolish Task 11: `label` names the lists (the run page's is "Activity").
export function Timeline({
  events,
  live,
  rawDefault,
  label,
}: {
  events: ApiEvent[];
  live: boolean;
  rawDefault?: boolean;
  label?: string;
}) {
  // end repolish Task 11
  const [raw, setRaw] = useState(() => readRaw() || !!rawDefault);
  const [open, setOpen] = useState<Set<number>>(new Set());
  const { entries, hidden } = groupSteps(events, { live });
  const failedIds = failedToolIds(events);
  const toggleRaw = () => {
    setRaw(!raw);
    writeRaw(!raw);
  };
  return (
    <div className="timeline">
      <label className="raw-toggle">
        <input type="checkbox" role="switch" checked={raw} onChange={toggleRaw} /> Show raw log
      </label>
      {raw ? (
        <ol className="raw-log" aria-label={label} /* repolish Task 11 */>
          {events.map((e) => (
            <li key={e.id}>
              <code>
                {e.at.slice(11, 19)} {e.kind} {JSON.stringify(e.data)}
              </code>
            </li>
          ))}
        </ol>
      ) : (
        <ol className="tl-list" aria-label={label} /* repolish Task 11 */>
          {entries.map((en, i) => {
            const isLast = i === entries.length - 1;
            if (en.type === "single") return <Single key={en.event.id} e={en.event} live={live && isLast} failed={stepFailed(en.event, failedIds)} />;
            const key = en.events[0]!.id;
            const expanded = open.has(key);
            return (
              <li key={key} className="tl tl-group">
                <button
                  type="button"
                  aria-expanded={expanded}
                  onClick={() =>
                    setOpen((s) => {
                      const n = new Set(s);
                      if (expanded) n.delete(key);
                      else n.add(key);
                      return n;
                    })
                  }
                >
                  <NamedIcon name="chevron" /> {en.summary}
                  {/* P2e Task 8: failures stand apart, in the danger tone */}
                  {en.failed > 0 && (
                    <span className="tl-failed tone-danger">
                      {en.summary ? " · " : ""}
                      {en.failed} failed
                    </span>
                  )}
                </button>
                {expanded && (
                  <ol>
                    {en.events.map((e) => (
                      <Single key={e.id} e={e} live={false} failed={stepFailed(e, failedIds)} />
                    ))}
                  </ol>
                )}
              </li>
            );
          })}
        </ol>
      )}
      {!raw && hidden > 0 && (
        <p className="muted tl-hidden">
          {hidden} routine {hidden === 1 ? "event" : "events"} hidden
        </p>
      )}
    </div>
  );
}
// end repolish Task 10

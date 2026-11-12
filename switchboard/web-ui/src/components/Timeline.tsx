// repolish Task 10
import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ApiEvent } from "../api/types";
import { failedToolIds, groupSteps, stepFailed } from "../lib/steps";
import { callText, duration, toolSpans, toolTarget, type Span } from "../lib/toolCalls"; // 083 T6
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

// 083 T6: a tool call is one mono row (what it did, its target, duration and
// status) that opens on tap to show the whole target. Status is a word and an
// icon, never colour alone.
function ToolRow({ e, live, failed, span }: { e: ApiEvent; live: boolean; failed: boolean; span?: Span }) {
  // 083 T6 fix 1: the status is the call's own: its result (failed / done), or
  // open with no result: running while the run works, "no result" after it stopped
  // (`live` here is whether the run is working, not whether this is the newest row).
  const [expanded, setExpanded] = useState(false);
  const full = callText(e);
  const named = toolTarget(e);
  // a target the words already name ("Edited lock.py") is not said twice
  const target = named && text(e).includes(named) ? "" : full;
  const open = !failed && !!span?.open;
  const status = failed ? "failed" : open ? (live ? "running" : "no result") : "done";
  const icon: IconName = failed ? "alert" : open ? (live ? "spinner" : "dot") : "check";
  const time = span?.ms != null ? duration(span.ms) : null;
  return (
    <li className={`tl tl-tool tl-call${status === "running" ? " tl-live" : ""}${failed ? " tl-failed-step tone-danger" : ""}`} data-status={status}>
      <button type="button" className="tl-call-head" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        <NamedIcon name={e.step!.icon as IconName} />
        <span className="tl-call-text">{text(e)}</span>
        <span className="tl-call-target">{target /* empty keeps the duration and status at the end */}</span>
        {time && <span className="tl-call-dur num">{time}</span>}
        <span className={`tl-call-status status-word-${status.replace(" ", "-")}`}>
          <NamedIcon name={icon} size={12} />
          {status}
        </span>
      </button>
      {expanded && (
        <div className="tl-call-body">
          {full && <code className="tl-call-full">{full}</code>}
          <p className="muted small">
            Started {e.at.slice(11, 19)}
            {time ? ` · took ${time}` : ""}
            {failed ? " · the error is in the raw log" : ""}
          </p>
        </div>
      )}
    </li>
  );
}
// end 083 T6

function Single({ e, live, failed, span, runLive = false }: { e: ApiEvent; live: boolean; failed?: boolean; span?: Span; runLive?: boolean }) {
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
  if (k === "tool" && e.kind === "run.tool") return <ToolRow e={e} live={runLive} failed={!!failed} span={span} />; // 083 T6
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
  // 083 T6: only consecutive reads fold into one row; every other tool call is its own row
  const { entries, hidden } = groupSteps(events, { live, groups: ["read"] });
  const failedIds = failedToolIds(events);
  const spans = toolSpans(events);
  const end = useRef<HTMLDivElement>(null);
  const unseen = useFollow(end, events.at(-1)?.id, raw);
  // end 083 T6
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
            if (en.type === "single") return <Single key={en.event.id} e={en.event} live={live && isLast} failed={stepFailed(en.event, failedIds)} span={spans.get(en.event.id)} runLive={live} />;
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
                      <Single key={e.id} e={e} live={false} failed={stepFailed(e, failedIds)} span={spans.get(e.id)} runLive={live} />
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
      {/* 083 T6: the end of the list; new lines follow it only while it is in view */}
      <div ref={end} className="tl-end" aria-hidden="true" />
      {unseen.show && (
        <button type="button" className="tl-jump" onClick={unseen.jump}>
          <NamedIcon name="chevron" size={14} /> Jump to latest
        </button>
      )}
    </div>
  );
}

// 083 T6: follow new lines only when the end of the list is on screen; when the
// reader has scrolled away, say so with a "Jump to latest" pill instead. One
// IntersectionObserver (no scroll listener, no layout reads per line).
function useFollow(end: RefObject<HTMLDivElement | null>, lastId: number | undefined, raw: boolean) {
  const atEnd = useRef(true);
  const seen = useRef(lastId);
  const [show, setShow] = useState(false);
  useEffect(() => {
    const el = end.current;
    if (!el || typeof IntersectionObserver !== "function") return;
    const io = new IntersectionObserver(
      ([entry]) => {
        atEnd.current = !!entry?.isIntersecting;
        if (atEnd.current) setShow(false);
      },
      { rootMargin: "0px 0px 64px 0px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [end, raw]);
  useLayoutEffect(() => {
    if (lastId === seen.current) return;
    const first = seen.current === undefined;
    seen.current = lastId;
    if (first) return; // the first page never scrolls the reader
    if (atEnd.current) end.current?.scrollIntoView?.({ block: "end" });
    else setShow(true);
  }, [end, lastId]);
  const jump = () => {
    end.current?.scrollIntoView?.({ block: "end", behavior: "smooth" });
    setShow(false);
  };
  return { show, jump };
}
// end 083 T6
// end repolish Task 10

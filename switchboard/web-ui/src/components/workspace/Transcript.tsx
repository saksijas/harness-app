// workspace Task 6 (spec §4): the session's transcript, live, as a virtual
// list (@tanstack/react-virtual, rows measured as they render): the DOM
// holds the rows near the view, nothing is dropped. It sticks to the bottom
// while the operator is there; scrolled up, a new row never moves the view
// and a "Jump to latest (n new)" pill shows instead. Near the top it loads
// the older page and keeps the view where it was. Find (`/`) searches the
// loaded data, not the DOM, and scrolls to the hit.
import { useVirtualizer } from "@tanstack/react-virtual";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { isTyping } from "../../lib/hotkeys";
import { keepSizeWhileHidden } from "../../lib/virtualSize"; // workspace Task 10 review fix
import { findItems, toItems } from "../../lib/transcript";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { TranscriptEntry } from "./TranscriptEntry";
import { type TranscriptVia, useTranscript } from "./useTranscript";

const BOTTOM_PX = 48;
const TOP_PX = 400;

export function Transcript({
  runId,
  task,
  active = true, // workspace Task 10: false while a phone shows the Worktree view
  via = "run", // 048 Task 6: "agent" reads /api/agents/{id} (any agent)
  label = "Transcript", // 048 Task 6: an ask thread names its own log
}: {
  runId: string;
  task: string | null;
  active?: boolean;
  via?: TranscriptVia;
  label?: string;
}) {
  const t = useTranscript(runId, via);
  const items = useMemo(() => toItems(t.log?.entries ?? []), [t.log]);
  const scroller = useRef<HTMLDivElement>(null);
  // workspace Task 10 review fix: hidden rows measure 0; keep their sizes
  const shown = useRef(active);
  shown.current = active;
  const measure = useMemo(() => keepSizeWhileHidden(() => shown.current), []);
  const v = useVirtualizer({
    count: items.length,
    getScrollElement: () => scroller.current,
    estimateSize: () => 64,
    overscan: 8,
    getItemKey: (i) => items[i]!.key,
    measureElement: measure,
  });

  // --- stick to the bottom; the pill while reading scrollback ---------------
  const atBottom = useRef(true);
  const [unseen, setUnseen] = useState(0);
  const lastKey = items.at(-1)?.key;
  const prevLast = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    if (lastKey === undefined) return;
    const before = prevLast.current;
    prevLast.current = lastKey;
    if (before === lastKey) return;
    if (before === undefined || atBottom.current) {
      v.scrollToIndex(items.length - 1, { align: "end" });
      return;
    }
    const was = items.findIndex((i) => i.key === before);
    setUnseen((n) => n + (was < 0 ? 1 : items.length - 1 - was));
  }, [lastKey, items, v]);

  const jump = () => {
    atBottom.current = true;
    setUnseen(0);
    v.scrollToIndex(items.length - 1, { align: "end" });
  };

  // --- older pages: keep the row at the top where it was ----------------------
  const anchor = useRef<{ key: string; offset: number } | null>(null);
  const firstKey = items[0]?.key;
  const prevFirst = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    const before = prevFirst.current;
    prevFirst.current = firstKey;
    if (before === undefined || before === firstKey || !anchor.current) return;
    const at = items.findIndex((i) => i.key === anchor.current!.key);
    if (at < 0) return;
    const start = v.getOffsetForIndex(at, "start")?.[0];
    if (start !== undefined) v.scrollToOffset(start + anchor.current.offset);
  }, [firstKey, items, v]);

  // workspace Task 10 review fix: hidden (a phone's Worktree view), the box
  // loses its scroll offset in Chrome and Safari; keep the last one read,
  // and on showing again put it back before paint (or the bottom, when the
  // operator was there). No scroll is read while hidden, so the reset to 0
  // never loads an older page.
  const readTop = useRef(0);
  const wasActive = useRef(active);
  useLayoutEffect(() => {
    const el = scroller.current;
    const showing = active && !wasActive.current;
    wasActive.current = active;
    if (!showing || !el || items.length === 0) return;
    if (atBottom.current) v.scrollToIndex(items.length - 1, { align: "end" });
    else el.scrollTop = readTop.current;
  }, [active, items.length, v]);
  // end workspace Task 10 review fix

  const { loadOlder, loadingOlder } = t;
  const older = t.log?.olderBefore ?? null;
  const onScroll = useCallback(() => {
    const el = scroller.current;
    if (!el || !active) return; // workspace Task 10 review fix
    readTop.current = el.scrollTop; // workspace Task 10 review fix
    atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < BOTTOM_PX;
    if (atBottom.current) setUnseen(0);
    const top = v.getVirtualItems()[0];
    if (top) anchor.current = { key: String(top.key), offset: el.scrollTop - top.start };
    if (el.scrollTop < TOP_PX && older !== null && !loadingOlder) loadOlder();
  }, [v, older, loadingOlder, loadOlder, active]);

  // a tool card stays open while its row scrolls out of the DOM and back
  const [openTools, setOpenTools] = useState<Set<string>>(() => new Set());
  const toggleTool = (key: string) =>
    setOpenTools((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  // --- find --------------------------------------------------------------------
  const [findOpen, setFindOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [hit, setHit] = useState(-1);
  const box = useRef<HTMLInputElement>(null);
  const hits = useMemo(() => findItems(items, query), [items, query]);
  const hitKey = hit >= 0 && hits[hit] !== undefined ? items[hits[hit]!]?.key : undefined;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey || isTyping(e.target)) return;
      e.preventDefault();
      setFindOpen(true);
      requestAnimationFrame(() => box.current?.focus());
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);
  const next = (step: 1 | -1) => {
    if (!hits.length) return;
    const n = hit < 0 ? (step === 1 ? hits.length - 1 : 0) : (hit + step + hits.length) % hits.length;
    setHit(n);
    atBottom.current = false;
    v.scrollToIndex(hits[n]!, { align: "center" });
  };

  if (t.error && !t.log)
    return <ErrorNotice error={t.error} title="Could not load the transcript" onRetry={t.retry} />;
  if (!t.log) return <ListSkeleton label="Loading the transcript" />;

  return (
    <div className="ws-transcript-wrap">
      <div className="ws-find-row">
        {findOpen ? (
          <div className="ws-find" role="search">
            <input
              ref={box}
              type="search"
              aria-label="Find in transcript"
              placeholder="Find in transcript"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setHit(-1);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  next(e.shiftKey ? -1 : 1);
                } else if (e.key === "Escape") {
                  setFindOpen(false);
                  setQuery("");
                  setHit(-1);
                }
              }}
            />
            <span className="muted small" aria-live="polite">
              {query.trim() === "" ? "" : hits.length === 0 ? "No matches" : hit < 0 ? `${hits.length} found` : `${hit + 1} of ${hits.length}`}
            </span>
            <button type="button" onClick={() => next(-1)} disabled={!hits.length} aria-label="Previous match">
              ↑
            </button>
            <button type="button" onClick={() => next(1)} disabled={!hits.length} aria-label="Next match">
              ↓
            </button>
          </div>
        ) : (
          <button type="button" className="ws-find-open" onClick={() => {
            setFindOpen(true);
            requestAnimationFrame(() => box.current?.focus());
          }}>
            Find
          </button>
        )}
      </div>
      {t.log.legacy && <p className="muted small ws-legacy">Tool details were not recorded for this run.</p>}
      <div
        ref={scroller}
        className="ws-transcript"
        role="log"
        aria-label={label}
        aria-busy={loadingOlder}
        tabIndex={0}
        onScroll={onScroll}
      >
        {items.length === 0 ? (
          <p className="muted ws-empty">Nothing yet. What the agent says shows up here.</p>
        ) : (
          <div className="ws-transcript-inner" style={{ height: v.getTotalSize() }}>
            {v.getVirtualItems().map((row) => {
              const item = items[row.index]!;
              return (
                <div
                  key={row.key}
                  ref={v.measureElement}
                  data-index={row.index}
                  data-key={item.key}
                  data-hit={item.key === hitKey ? "true" : undefined}
                  className="ws-transcript-row"
                  style={{ transform: `translateY(${row.start}px)` }}
                >
                  <TranscriptEntry item={item} task={task} open={openTools.has(item.key)} onToggle={() => toggleTool(item.key)} />
                </div>
              );
            })}
          </div>
        )}
      </div>
      {unseen > 0 && (
        <button type="button" className="ws-jump" onClick={jump}>
          Jump to latest ({unseen} new)
        </button>
      )}
    </div>
  );
}

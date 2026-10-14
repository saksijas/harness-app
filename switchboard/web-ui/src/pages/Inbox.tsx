import { useEffect, useRef, useState, type CSSProperties } from "react";
import { Link, useNavigate } from "react-router";
import { toast } from "sonner";
import { ApiError } from "../api/client";
import { useInboxAction, useInboxItems, useOverview } from "../api/queries";
import type { InboxItem } from "../api/types";
import { useIsDesktop } from "../components/AppShell";
import { LinearIssues, useLinearNeedsYou } from "../components/LinearIssues";
import { PrWatchList } from "../components/PrWatchList"; // P2 Task 4
import { StatusRing } from "../components/StatusRing";
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { step, useHotkeys, type HotkeyInfo } from "../lib/hotkeys"; // repolish Task 25
import { roleName, type Status } from "../lib/status";
import { useSwipe } from "../lib/useSwipe";
import { ErrorNotice, plainError } from "../components/Notice";
import { ListSkeleton } from "../components/Skeleton";

// repolish Task 25: what the keyboard map says about this page's keys
const INBOX_KEYS: HotkeyInfo = {
  scope: "inbox",
  labels: {
    j: "Next item",
    k: "Previous item",
    Enter: "Open item",
    e: "Clear item",
    h: "Snooze for an hour",
    u: "Undo",
  },
};
// end repolish Task 25

// repolish Task 15: the one Inbox (spec §12.1, §12.3; R5, R6, R17).
//
// The server builds, orders and hides the items (sb/inbox.py); this page
// groups them by section and acts on one item at a time, always by key. It
// links and never answers: a question is answered on its own page.

const SECTIONS: { id: InboxItem["section"]; label: string }[] = [
  { id: "needs_you", label: "Needs you" },
  { id: "ready", label: "Ready to review" },
  { id: "heads_up", label: "Heads up" },
];

/** Kinds the operator may clear; the rest are owed an answer (409 on the server). */
const CLEARABLE = new Set(["delivery", "stack_review", "finished", "paused"]);
const OWED = "Answer it first.";

/** The ring of an item's avatar (exported for the crew and cards, Task 19). */
export function ringOfKind(kind: string): Status {
  switch (kind) {
    case "approval":
    case "question":
      return "needs_you";
    case "stuck":
      return "stuck";
    case "delivery":
    case "stack_review":
    case "finished":
      return "ready";
    case "paused":
      return "quiet";
    default:
      return "waiting";
  }
}

type Choice = "hour" | "evening" | "tomorrow";

/** The three snooze times, local: in an hour; this evening at 20:00
 * (tomorrow 20:00 once that is past); tomorrow at 08:00. */
export function snoozeChoices(now: Date = new Date()): Record<Choice, Date> {
  const at = (days: number, hour: number) =>
    new Date(now.getFullYear(), now.getMonth(), now.getDate() + days, hour, 0, 0, 0);
  const tonight = at(0, 20);
  return {
    hour: new Date(now.getTime() + 3_600_000),
    evening: tonight > now ? tonight : at(1, 20),
    tomorrow: at(1, 8),
  };
}

/** "8:00 PM", "tomorrow 8:00 AM" or "Sat 8:00 AM". */
function until(when: Date, now: Date = new Date()): string {
  const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const days = Math.round(
    (new Date(when.getFullYear(), when.getMonth(), when.getDate()).getTime() -
      new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()) /
      86_400_000,
  );
  if (days <= 0) return time;
  if (days === 1) return `tomorrow ${time}`;
  return `${when.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

type Note = { role: "status" | "alert"; text: string };

export function Inbox() {
  const [showCleared, setShowCleared] = useState(false);
  const items = useInboxItems();
  const overview = useOverview();
  const linearWaiting = useLinearNeedsYou().length;
  const actions = useInboxAction();
  const desktop = useIsDesktop();
  const navigate = useNavigate();
  const [selected, setSelected] = useState<string | null>(null);
  const [menu, setMenu] = useState<string | null>(null);
  const [notes, setNotes] = useState<Record<string, Note>>({});
  // The last snooze or clear, for U and the toast's Undo (outlives the toast).
  const [last, setLast] = useState<string | null>(null);

  const list = items.data?.items ?? [];
  // The selection is a key: when its item leaves, nothing is selected (the
  // row that slid into its place is never acted on by the next key).
  if (selected !== null && !list.some((i) => i.key === selected)) setSelected(null);

  const note = (key: string, value: Note | null) =>
    setNotes((all) => {
      const next = { ...all };
      if (value) next[key] = value;
      else delete next[key];
      return next;
    });

  /** A 404 means the item went away (another tab, an answer): the refetch
   * already drops it, so nothing is said. A 409 is "answer it first". Other
   * errors show in the row, never as a toast. */
  const failed = (key: string) => (error: unknown) => {
    if (error instanceof ApiError && error.status === 404) return;
    if (error instanceof ApiError && error.status === 409) note(key, { role: "status", text: OWED });
    else note(key, { role: "alert", text: plainError(error) });
  };

  const undo = (key: string) => {
    setLast((current) => (current === key ? null : current));
    note(key, null);
    actions.restore(key).catch(failed(key));
  };

  const snooze = (item: InboxItem, choice: Choice) => {
    setMenu(null);
    note(item.key, null);
    actions.snooze(item.key, snoozeChoices()[choice]).then((out) => {
      setLast(item.key);
      toast(`Snoozed until ${until(new Date(out.until))}`, {
        action: { label: "Undo", onClick: () => undo(item.key) },
      });
    }, failed(item.key));
  };

  const clear = (item: InboxItem) => {
    setMenu(null);
    if (!CLEARABLE.has(item.kind)) {
      note(item.key, { role: "status", text: OWED });
      return;
    }
    note(item.key, null);
    actions.clear(item.key).then(() => {
      setLast(item.key);
      toast("Cleared", { action: { label: "Undo", onClick: () => undo(item.key) } });
    }, failed(item.key));
  };

  const current = list.find((i) => i.key === selected);
  const move = (delta: number) => {
    if (list.length === 0) return;
    const index = list.findIndex((i) => i.key === selected);
    setSelected(list[index === -1 ? 0 : step(index, delta, list.length)]!.key);
  };
  useHotkeys(
    {
      j: () => move(1),
      k: () => move(-1),
      Enter: () => current && void navigate(current.href),
      e: () => current && clear(current),
      h: () => current && snooze(current, "hour"),
      u: () => last && undo(last),
    },
    desktop && !showCleared,
    INBOX_KEYS, // repolish Task 25
  );

  const working = (overview.data?.runs ?? []).filter(
    (r) => r.status === "starting" || r.status === "running",
  ).length;
  const empty = items.isSuccess && list.length === 0 && linearWaiting === 0;
  // An error for an item no longer listed (an Undo that failed) shows on top.
  const orphans = Object.entries(notes).filter(
    ([key, n]) => n.role === "alert" && !list.some((i) => i.key === key),
  );

  return (
    <div className="inbox-page">
      <div className="inbox-head">
        <h2>Inbox</h2>
        <button
          type="button"
          className="inbox-filter"
          aria-pressed={showCleared}
          onClick={() => setShowCleared((on) => !on)}
        >
          Cleared items
        </button>
      </div>
      {showCleared ? (
        <ClearedList onRestore={undo} notes={notes} />
      ) : (
        <>
          {items.isPending && <ListSkeleton rows={4} />}
          {items.isError && <ErrorNotice error={items.error} onRetry={() => void items.refetch()} />}
          {orphans.map(([key, n]) => (
            <p key={key} role="alert">
              {n.text}
            </p>
          ))}
          {empty && (
            <div className="inbox-empty">
              <p>You're all caught up.</p>
              {working > 0 && (
                <p className="muted">
                  {`${working === 1 ? "1 agent is" : `${working} agents are`} working. They'll show up here if they need you.`}
                </p>
              )}
            </div>
          )}
          {SECTIONS.map(({ id, label }) => {
            const rows = list.filter((i) => i.section === id);
            const linear = id === "needs_you" && linearWaiting > 0;
            if (rows.length === 0 && !linear) return null;
            return (
              <section key={id} aria-label={label} className="inbox-section">
                <h3>{label}</h3>
                {rows.length > 0 && (
                  <ul className="inbox-list">
                    {rows.map((item) => (
                      <InboxRow
                        key={item.key}
                        item={item}
                        selected={item.key === selected}
                        menuOpen={menu === item.key}
                        onMenu={(open) =>
                          setMenu((m) => (open ? item.key : m === item.key ? null : m))
                        }
                        note={notes[item.key]}
                        onSnooze={(choice) => snooze(item, choice)}
                        onClear={() => clear(item)}
                      />
                    ))}
                  </ul>
                )}
                {id === "needs_you" && <LinearIssues filter="needs_you" />}
              </section>
            );
          })}
          {/* P2 Task 4 */}
          <PrWatchList />
          {/* end P2 Task 4 */}
          {desktop && (
            <p className="muted small hint">
              <kbd>j</kbd>/<kbd>k</kbd> select · <kbd>Enter</kbd> open · <kbd>e</kbd> clear ·{" "}
              <kbd>h</kbd> snooze 1 hour · <kbd>u</kbd> undo
            </p>
          )}
        </>
      )}
    </div>
  );
}

function Avatar({ item }: { item: InboxItem }) {
  return (
    <span className="inbox-avatar" data-role={item.role ?? undefined}>
      <span className="inbox-initial" aria-hidden="true">
        {roleName(item.role ?? "")[0]}
      </span>
      <span className="inbox-ring">
        <StatusRing status={ringOfKind(item.kind)} showLabel={false} />
      </span>
    </span>
  );
}

function Second({ item }: { item: InboxItem }) {
  return (
    <span className="muted small inbox-detail">
      {item.detail ? `${item.detail} · ` : ""}
      <span title={fullStamp(item.at)}>{relativeTime(item.at)}</span>
    </span>
  );
}

function InboxRow({
  item,
  selected,
  menuOpen,
  onMenu,
  note,
  onSnooze,
  onClear,
}: {
  item: InboxItem;
  selected: boolean;
  menuOpen: boolean;
  onMenu: (open: boolean) => void;
  note: Note | undefined;
  onSnooze: (choice: Choice) => void;
  onClear: () => void;
}) {
  const ref = useRef<HTMLLIElement>(null);
  const navigate = useNavigate();
  const { dx } = useSwipe(ref, {
    onRight: () => void navigate(item.href),
    onLeft: () => onMenu(true),
  });
  // j/k move the focus with the selection: Enter then opens the row even when
  // a link elsewhere (the tab just clicked) had the focus.
  useEffect(() => {
    if (!selected) return;
    ref.current?.scrollIntoView?.({ block: "nearest" });
    ref.current?.querySelector<HTMLElement>(".inbox-title")?.focus({ preventScroll: true });
  }, [selected]);
  // fix round 1: an open menu closes on Escape and on a press outside it.
  const menuRef = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onMenu(false);
    };
    const onDown = (e: PointerEvent) => {
      if (e.target instanceof Node && !menuRef.current?.contains(e.target)) onMenu(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onDown);
    };
  }, [menuOpen, onMenu]);
  const style = dx ? ({ "--dx": `${dx}px` } as CSSProperties) : undefined;
  return (
    <li
      ref={ref}
      data-key={item.key}
      className={`inbox-row${selected ? " selected" : ""}${dx ? " swiping" : ""}`}
      style={style}
    >
      <Avatar item={item} />
      <div className="inbox-text">
        <Link to={item.href} className="inbox-title">
          <strong>{item.title}</strong>
        </Link>
        <Second item={item} />
        {/* fix round 1: the status region is always mounted (empty), so a
            reader announces the words when they arrive */}
        <p role="status" className="small inbox-note">
          {note?.role === "status" ? note.text : ""}
        </p>
        {note?.role === "alert" && (
          <p role="alert" className="small inbox-note">
            {note.text}
          </p>
        )}
      </div>
      {item.primary && (
        <Link to={item.href} className="button primary inbox-primary">
          {item.primary}
        </Link>
      )}
      <details
        ref={menuRef}
        className="inbox-menu"
        open={menuOpen}
        onToggle={(e) => {
          const open = e.currentTarget.open;
          if (open !== menuOpen) onMenu(open);
        }}
        // repolish C33 fix round 1: Escape on the open menu closes it even
        // before its toggle event reached the state (the document listener
        // above is only added once the state says open)
        onKeyDown={(e) => {
          if (e.key !== "Escape" || !e.currentTarget.open) return;
          e.currentTarget.open = false;
          onMenu(false);
        }}
        // end repolish C33 fix round 1
      >
        <summary>
          <span aria-hidden="true">⋯</span>
          <span className="sr-only">More actions</span>
        </summary>
        <div className="inbox-menu-list">
          <Link to={item.href}>Open</Link>
          <button type="button" onClick={() => onSnooze("hour")}>
            Snooze 1 hour
          </button>
          <button type="button" onClick={() => onSnooze("evening")}>
            Snooze until this evening
          </button>
          <button type="button" onClick={() => onSnooze("tomorrow")}>
            Snooze until tomorrow
          </button>
          {CLEARABLE.has(item.kind) && (
            <button type="button" onClick={onClear}>
              Clear
            </button>
          )}
        </div>
      </details>
    </li>
  );
}

/** §12.1: the operator's cleared items of the last 7 days, each with Restore. */
function ClearedList({
  onRestore,
  notes,
}: {
  onRestore: (key: string) => void;
  notes: Record<string, Note>;
}) {
  const cleared = useInboxItems(true);
  const rows = cleared.data?.items ?? [];
  return (
    <section aria-label="Cleared in the last 7 days" className="inbox-section">
      <h3>Cleared in the last 7 days</h3>
      {cleared.isPending && <ListSkeleton rows={3} />}
      {cleared.isError && <ErrorNotice error={cleared.error} onRetry={() => void cleared.refetch()} />}
      {cleared.isSuccess && rows.length === 0 && <p className="muted">Nothing cleared.</p>}
      <ul className="inbox-list" aria-busy={cleared.isPlaceholderData || undefined} data-stale={cleared.isPlaceholderData || undefined}>
        {rows.map((item) => (
          <li key={item.key} data-key={item.key} className="inbox-row">
            <Avatar item={item} />
            <div className="inbox-text">
              <Link to={item.href} className="inbox-title">
                <strong>{item.title}</strong>
              </Link>
              <Second item={item} />
              {notes[item.key] && (
                <p role={notes[item.key]!.role} className="small inbox-note">
                  {notes[item.key]!.text}
                </p>
              )}
            </div>
            <button type="button" onClick={() => onRestore(item.key)}>
              Restore
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

import { useEffect, useRef, useState, type CSSProperties } from "react";
import { Link, useNavigate } from "react-router";
import { toast } from "sonner";
import { useQueryClient } from "@tanstack/react-query"; // Orchestrator push_branch
import { ApiError, api, unwrap } from "../api/client";
import { keys, useInboxAction, useInboxItems, useProposalAction } from "../api/queries"; // P2c Task 7
import type { InboxItem } from "../api/types";
import { StatusRing } from "./StatusRing";
import { DecisionCard, type DecisionKind } from "./DecisionCard"; // P2e Task 5 fix round 1 (R2)
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { step, useHotkeys, type HotkeyInfo } from "../lib/hotkeys"; // repolish Task 25
import { roleName, type Status } from "../lib/status";
import { useSwipe } from "../lib/useSwipe";
import { until } from "../lib/format"; // Pair Task 17
import { useConfirm } from "./ConfirmDialog"; // P2c Task 7
import { ErrorNotice, plainError } from "./Notice";
import { ListSkeleton } from "./Skeleton";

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
// P2e Task 5: the Inbox page became Home; its rows, snooze, clear and keys
// live here. The server builds, orders and hides the items (sb/inbox.py).

/** Kinds the operator may clear; the rest are owed an answer (409 on the server). */
const CLEARABLE = new Set(["delivery", "stack_review", "finished", "paused"]);
const OWED = "Answer it first.";

/** The ring of an item's avatar (exported for the crew and cards, Task 19). */
export function ringOfKind(kind: string): Status {
  switch (kind) {
    case "approval":
    case "question":
    case "proposal": // P2c Task 7
    case "push_ci": // Orchestrator push_branch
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
export type { Choice };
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

// Pair Task 17: `until` moved to lib/format.ts (TaskCard and Tasks use it too)

export type Note = { role: "status" | "alert"; text: string };

export interface InboxRows {
  /** The props of one row (selection, its menu, its note and actions). */
  rowProps: (item: InboxItem) => RowProps;
  /** Errors for items no longer listed (an Undo that failed). */
  orphans: [string, Note][];
  notes: Record<string, Note>;
  undo: (key: string) => void;
}

export type RowProps = {
  item: InboxItem;
  selected: boolean;
  menuOpen: boolean;
  onMenu: (open: boolean) => void;
  note: Note | undefined;
  onSnooze: (choice: Choice) => void;
  onClear: () => void;
};

/**
 * P2e Task 5: the Inbox's row logic, now Home's. Acts on one item at a time,
 * always by key: snooze (with Undo), clear (clearable kinds only) and the
 * desktop keys j/k/Enter/e/h/u over `list` in order. It links and never
 * answers: a question is answered on its own page.
 */
export function useInboxRows(list: InboxItem[], keysOn: boolean): InboxRows {
  const actions = useInboxAction();
  const navigate = useNavigate();
  const [selected, setSelected] = useState<string | null>(null);
  const [menu, setMenu] = useState<string | null>(null);
  const [notes, setNotes] = useState<Record<string, Note>>({});
  // The last snooze or clear, for U and the toast's Undo (outlives the toast).
  const [last, setLast] = useState<string | null>(null);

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
    keysOn,
    INBOX_KEYS, // repolish Task 25
  );

  const orphans = Object.entries(notes).filter(
    ([key, n]) => n.role === "alert" && !list.some((i) => i.key === key),
  );

  return {
    rowProps: (item) => ({
      item,
      selected: item.key === selected,
      menuOpen: menu === item.key,
      onMenu: (open) => setMenu((m) => (open ? item.key : m === item.key ? null : m)),
      note: notes[item.key],
      onSnooze: (choice) => snooze(item, choice),
      onClear: () => clear(item),
    }),
    orphans,
    notes,
    undo,
  };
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

// Orchestrator push_branch: a push_ci item answers its question wherever
// the Inbox lists it (never a link that only opens the task)
export function InboxRow(props: Parameters<typeof InboxRowBody>[0]) {
  if (props.item.kind === "push_ci") return <PushCiCard item={props.item} selected={props.selected} />;
  return <InboxRowBody {...props} />;
}

function InboxRowBody({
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
export function ClearedList({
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


// P2e Task 5 fix round 1 (Ruling R2): Home's Needs-you item as a DecisionCard.
// One primary button (the item's own action), Snooze 1 hour and, when the
// operator may, Clear; the other snoozes under "more". A swipe right opens
// it, a swipe left snoozes for an hour (each also has its button).
const DECISION_KIND: Record<string, DecisionKind> = { approval: "grant", question: "question", stuck: "question" };

export function NeedsYouCard(props: RowProps) {
  if (props.item.kind === "push_ci") return <PushCiCard item={props.item} selected={props.selected} />;
  return <NeedsYouCardBody {...props} />;
}

function NeedsYouCardBody({ item, selected, note, onSnooze, onClear }: RowProps) {
  const ref = useRef<HTMLLIElement>(null);
  const navigate = useNavigate();
  const open = () => void navigate(item.href);
  const { dx } = useSwipe(ref, { onRight: open, onLeft: () => onSnooze("hour") });
  useEffect(() => {
    if (!selected) return;
    ref.current?.scrollIntoView?.({ block: "nearest" });
    ref.current?.querySelector<HTMLElement>(".action-choices button")?.focus({ preventScroll: true });
  }, [selected]);
  const style = dx ? ({ "--dx": `${dx}px` } as CSSProperties) : undefined;
  return (
    <li
      ref={ref}
      data-key={item.key}
      className={`decision-row${selected ? " selected" : ""}${dx ? " swiping" : ""}`}
      style={style}
    >
      <DecisionCard
        kind={DECISION_KIND[item.kind] ?? "question"}
        avatar={{ role: item.role, status: ringOfKind(item.kind) }}
        title={item.title}
        body={
          <>
            <Second item={item} />
            <p role="status" className="small inbox-note">
              {note?.role === "status" ? note.text : ""}
            </p>
            {note?.role === "alert" && (
              <p role="alert" className="small inbox-note">
                {note.text}
              </p>
            )}
          </>
        }
        choices={[
          { label: item.primary ?? "Open", tone: "primary", onChoose: open },
          { label: "Snooze 1 hour", onChoose: () => onSnooze("hour") },
          ...(CLEARABLE.has(item.kind) ? [{ label: "Clear", onChoose: onClear }] : []),
        ]}
        more={[
          { label: "Snooze until this evening", onChoose: () => onSnooze("evening") },
          { label: "Snooze until tomorrow", onChoose: () => onSnooze("tomorrow") },
        ]}
      />
    </li>
  );
}
// end P2e Task 5 fix round 1

// P2c Task 7: an `implement` helper's proposal as a decision. Start runs the
// draft delivery, Dismiss cancels the draft (asked first: it cannot be undone);
// both are the same actions as the Telegram buttons. Start asks first too (R10),
// and selecting the card (j/k) never focuses it. The card never shows the
// agent's brief: the title and detail are Core's words, the draft has the rest.
const helperIdOf = (key: string) => key.slice(key.indexOf(":") + 1);

export function ProposalCard({ item, selected }: Pick<RowProps, "item" | "selected">) {
  const ref = useRef<HTMLLIElement>(null);
  const navigate = useNavigate();
  const actions = useProposalAction();
  const { confirm, dialog } = useConfirm();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!selected) return;
    ref.current?.scrollIntoView?.({ block: "nearest" });
    // Ruling R10: selecting never lands on Start; the card itself takes the focus
    ref.current?.focus({ preventScroll: true });
  }, [selected]);
  const run = (act: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    act()
      .catch((e: unknown) => setError(plainError(e)))
      .finally(() => setBusy(false));
  };
  const id = helperIdOf(item.key);
  return (
    <li ref={ref} tabIndex={-1} data-key={item.key} className={`decision-row${selected ? " selected" : ""}`}>
      <DecisionCard
        kind="task_draft"
        avatar={{ role: item.role, status: ringOfKind(item.kind) }}
        title={item.title}
        body={
          <>
            <Second item={item} />
            <p role="status" className="small inbox-note">
              {busy ? "Working on it…" : ""}
            </p>
            {error && (
              <p role="alert" className="small inbox-note">
                {error}
              </p>
            )}
            {dialog}
          </>
        }
        choices={[
          {
            label: "Start",
            tone: "primary",
            onChoose: () => {
              if (busy) return;
              // Ruling R10: starting work is a deliberate choice, asked first
              void confirm({
                title: "Start this task?",
                consequence: "It begins work now.",
                confirmLabel: "Start",
                cancelLabel: "Not yet",
              }).then((ok) => ok && run(() => actions.start(id)));
            },
          },
          {
            label: "Dismiss",
            onChoose: () => {
              if (busy) return;
              void confirm({
                title: "Dismiss this proposal?",
                consequence: "The draft task is cancelled and cannot be started afterwards.",
                confirmLabel: "Dismiss",
              }).then((ok) => ok && run(() => actions.dismiss(id)));
            },
          },
        ]}
        more={[{ label: "Open the draft", onChoose: () => void navigate(item.href) }]}
      />
    </li>
  );
}
// end P2c Task 7

// Orchestrator push_branch: the agent/CI push question as a decision. Allow
// pushes exactly the asked commit (asked first, as on the board card); Deny
// pushes nothing. Both are the same calls as the Telegram buttons.
export function PushCiCard({ item, selected }: Pick<RowProps, "item" | "selected">) {
  const ref = useRef<HTMLLIElement>(null);
  const navigate = useNavigate();
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!selected) return;
    ref.current?.scrollIntoView?.({ block: "nearest" });
    ref.current?.focus({ preventScroll: true });
  }, [selected]);
  const askId = item.key.slice(item.key.indexOf(":") + 1);
  const answer = (choice: "allow" | "deny") => {
    setBusy(true);
    setError(null);
    const path = { params: { path: { ask_id: askId } } };
    unwrap(
      choice === "allow"
        ? api.POST("/api/ci-gate/{ask_id}/allow", path)
        : api.POST("/api/ci-gate/{ask_id}/deny", path),
    )
      .then((out) => toast(out.detail))
      .catch((e: unknown) => setError(plainError(e)))
      .finally(() => {
        setBusy(false);
        for (const queryKey of [keys.inbox, keys.home, keys.boards, keys.overview])
          void client.invalidateQueries({ queryKey });
      });
  };
  return (
    <li ref={ref} tabIndex={-1} data-key={item.key} className={`decision-row${selected ? " selected" : ""}`}>
      <DecisionCard
        kind="grant"
        avatar={{ role: item.role, status: ringOfKind(item.kind) }}
        title={item.title}
        body={
          <>
            <Second item={item} />
            <p role="status" className="small inbox-note">
              {busy ? "Working on it…" : ""}
            </p>
            {error && (
              <p role="alert" className="small inbox-note">
                {error}
              </p>
            )}
            {dialog}
          </>
        }
        choices={[
          {
            label: "Allow push",
            tone: "primary",
            onChoose: () => {
              if (busy) return;
              void confirm({
                title: "Push these agent or CI files?",
                consequence: "Switchboard pushes exactly this commit to GitHub now.",
                confirmLabel: "Allow push",
              }).then((ok) => ok && answer("allow"));
            },
          },
          { label: "Deny push", onChoose: () => !busy && answer("deny") },
        ]}
        more={[{ label: "Open the task", onChoose: () => void navigate(item.href) }]}
      />
    </li>
  );
}
// end Orchestrator push_branch

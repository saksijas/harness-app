// P2e Task 7 (U9): how much of each account's limit is left.
//
// Reusable pieces (Home's capacity strip uses CapacityStrip):
//
//   <CapacityBar account={row} />      one account: a bar per usage window.
//     account  one row of `GET /api/accounts` -> `capacity[]` (CapacityAccount).
//     now      optional clock, for tests; defaults to the current time.
//     showName false when the card already carries the account name as a heading.
//     The fill is the share LEFT; a hairline marks how much of the window has
//     passed; a pace word compares the two. Resets show in the viewer's local
//     time. A reading older than USAGE_FRESH_S is dimmed and says how old it
//     is. No cost, no prices.
//
//   <CapacityStrip rows={rows} />      one line per account: an account that cannot
//     take work (cooling, needs login, ...) first with its state word, then the
//     tightest. rows: the same `capacity[]` array. Renders nothing when it is empty.
import type { Capacity } from "../api/types";

export type CapacityAccount = Capacity["capacity"][number];
type Win = CapacityAccount["windows"][number];

/** A reading older than this is stale (the server's capacity.USAGE_FRESH, 6 hours). */
export const USAGE_FRESH_S = 6 * 3600;

/** Known window lengths. Other kinds get no hairline and no pace word. */
const WINDOW_MS: Record<string, number> = { session: 5 * 3600_000, weekly: 7 * 86_400_000 };
const KIND_LABEL: Record<string, string> = { session: "Session", weekly: "Weekly" };
/** Used share within this many points of the time share counts as on pace. */
const DEAD_BAND = 5;
/** At or below this share left the bar turns to the attention colour. */
const LOW_LEFT = 15;

const time = (iso: string | null | undefined): number | null => {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  return Number.isNaN(t) ? null : t;
};

export const isStale = (w: Win): boolean => w.age_s != null && w.age_s > USAGE_FRESH_S;

/** Share of the window that has passed (0..1), or null when it cannot be known. */
export function passedShare(w: Pick<Win, "kind" | "resets_at">, now: Date): number | null {
  const length = WINDOW_MS[w.kind];
  const reset = time(w.resets_at);
  if (!length || reset === null || reset <= now.getTime()) return null;
  return Math.min(1, Math.max(0, 1 - (reset - now.getTime()) / length));
}

export type Pace = { word: "Ahead of pace" | "On pace" | "Under pace"; passed: number };

/** Used share against the share of the window that has passed. "Ahead" means
 * burning faster than the clock. */
export function paceOf(w: Pick<Win, "kind" | "used_percent" | "resets_at">, now: Date): Pace | null {
  const passed = passedShare(w, now);
  if (passed === null || w.used_percent === null) return null;
  const gap = w.used_percent - passed * 100;
  const word = gap > DEAD_BAND ? "Ahead of pace" : gap < -DEAD_BAND ? "Under pace" : "On pace";
  return { word, passed };
}

/** "resets 11:00 PM" today, "resets tomorrow 11:00 PM" the next day, "resets Wed 11:00 PM"
 * later, and "has reset" once the time has passed (the reading predates it), in local time. */
export function formatReset(iso: string | null | undefined, now: Date): string | null {
  const t = time(iso);
  if (t === null) return null;
  if (t <= now.getTime()) return "has reset";
  const d = new Date(t);
  const clock = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return `resets ${clock}`;
  const next = new Date(now);
  next.setDate(next.getDate() + 1);
  if (d.toDateString() === next.toDateString()) return `resets tomorrow ${clock}`;
  return `resets ${d.toLocaleDateString([], { weekday: "short" })} ${clock}`;
}

export function ageText(seconds: number): string {
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86_400) return `${Math.floor(seconds / 3600)} h ago`;
  return `${Math.floor(seconds / 86_400)} d ago`;
}

// P2e final fix: the account's state, not only its share left (a cooling account
// with 58% left cannot take work).
/** The account's state in a word or two ("cooling", "needs login"), or null when it can take work. */
export function stateWord(state: string): string | null {
  if (state === "ready" || state === "not checked") return null;
  if (state.startsWith("cooling")) return "cooling"; // the server's "cooling (kind) until <UTC>"
  return state;
}

/** The state word, with a cooldown's end in local time ("cooling until 23:00"). */
export function stateText(a: Pick<CapacityAccount, "state" | "cooldown_until">, now: Date): string | null {
  const word = stateWord(a.state);
  if (word !== "cooling") return word;
  const reset = formatReset(a.cooldown_until, now);
  return reset && reset.startsWith("resets ") ? `cooling until ${reset.slice("resets ".length)}` : word;
}

const left = (w: Win): number | null =>
  w.used_percent === null ? null : Math.min(100, Math.max(0, Math.round(100 - w.used_percent)));

const label = (kind: string) => KIND_LABEL[kind] ?? kind;

function WindowRow({ account, w, stale, now }: { account: string; w: Win; stale: boolean; now: Date }) {
  const share = left(w);
  if (share === null) {
    return (
      <div className="capacity-window" data-kind={w.kind}>
        <span className="capacity-kind">{label(w.kind)}</span>
        <span className="muted small">Usage unknown</span>
      </div>
    );
  }
  const pace = stale ? null : paceOf(w, now);
  const reset = formatReset(w.resets_at, now);
  const passed = pace ? Math.round(pace.passed * 100) : null;
  const text = [`${share}% left`, pace?.word, reset, stale && w.age_s != null ? `updated ${ageText(w.age_s)}` : null]
    .filter(Boolean)
    .join(", ");
  return (
    <div className="capacity-window" data-kind={w.kind} data-level={share <= LOW_LEFT ? "low" : "ok"}>
      <div className="capacity-line">
        <span className="capacity-kind">{label(w.kind)}</span>
        <strong className="capacity-left">{share}% left</strong>
      </div>
      <div
        role="meter"
        className="capacity-track"
        aria-label={`${account} ${w.kind} left`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={share}
        aria-valuetext={text}
      >
        <div className="capacity-fill" data-fill style={{ width: `${share}%` }} />
        {passed !== null && <div className="capacity-passed" data-passed style={{ left: `${passed}%` }} />}
      </div>
      <div className="capacity-meta muted small">
        {pace && <span className="capacity-pace">{pace.word}</span>}
        {reset && <span>{reset}</span>}
      </div>
    </div>
  );
}

/** One account: name, runtime, a bar per usage window. */
export function CapacityBar({
  account,
  now = new Date(),
  showName = true,
}: {
  account: CapacityAccount;
  now?: Date;
  showName?: boolean;
}) {
  const none = account.usage_age_s === null || account.windows.length === 0;
  const stale = !none && account.windows.some(isStale);
  const age = stale ? Math.max(...account.windows.map((w) => w.age_s ?? 0)) : null;
  const lowest = Math.min(100, ...account.windows.map((w) => left(w) ?? 100));
  const state = stateText(account, now); // P2e final fix: a word, with local time
  return (
    <div
      className="capacity-bar"
      data-testid="capacity-bar"
      data-stale={stale ? "true" : "false"}
      data-level={!none && lowest <= LOW_LEFT ? "low" : "ok"}
    >
      <div className="capacity-head">
        {showName && <strong className="nowrap">{account.alias}</strong>}
        <span className="muted small">
          {showName && account.runtime}
          {state && <>{showName && " · "}<span className="capacity-state">{state}</span></>}
        </span>
        {age !== null && <span className="capacity-age small">updated {ageText(age)}</span>}
      </div>
      {none ? (
        <p className="muted small">No usage yet</p>
      ) : (
        <div className="capacity-windows">
          {account.windows.map((w) => (
            <WindowRow key={w.kind} account={account.alias} w={w} stale={isStale(w)} now={now} />
          ))}
        </div>
      )}
    </div>
  );
}

/** The tightest window of an account: the least share left, or null.
 * CLI Chat Task 3: exported for Chat's footer. */
export function tightest(a: CapacityAccount): number | null {
  const shares = a.windows.map(left).filter((s): s is number => s !== null);
  return shares.length ? Math.min(...shares) : null;
}

/** One line per account for Home: accounts that cannot take work first, then the tightest. */
export function CapacityStrip({ rows, now = new Date() }: { rows: CapacityAccount[]; now?: Date }) {
  if (rows.length === 0) return null;
  const blocked = (a: CapacityAccount) => (stateWord(a.state) ? 0 : 1);
  const sorted = [...rows].sort(
    (a, b) => blocked(a) - blocked(b) || (tightest(a) ?? 101) - (tightest(b) ?? 101),
  );
  return (
    <ul className="capacity-strip" aria-label="Account capacity">
      {sorted.map((a) => {
        const share = tightest(a);
        const stale = a.windows.some(isStale);
        const age = stale ? Math.max(...a.windows.map((w) => w.age_s ?? 0)) : null;
        const usage =
          age !== null ? `updated ${ageText(age)}` : share === null ? "no usage yet" : `${share}% left`;
        const state = stateText(a, now);
        const text = state ? `${state} · ${usage}` : usage;
        const low = state !== null || (share !== null && share <= LOW_LEFT && !stale);
        return (
          <li
            key={a.alias}
            data-stale={stale ? "true" : "false"}
            data-state={state ? "blocked" : "ready"}
            data-level={low ? "low" : "ok"}
          >
            <strong className="nowrap">{a.alias}</strong>
            <span className="muted small"> {text}</span>
          </li>
        );
      })}
    </ul>
  );
}
// end P2e Task 7

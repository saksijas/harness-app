// workspace Task 10 (spec 2026-10-28-workspace-ui §5): each screen keeps its
// scroll position, so Back on a phone returns to where the operator was. The
// app's BrowserRouter has no data-router ScrollRestoration, so positions are
// kept here: one sessionStorage item, keyed by path and query (a worktree
// and one of its diffs are two screens), the newest MAX_SCREENS kept.
// Storage that is missing or throws is ignored: a lost position is only a
// lost position.
import { useEffect } from "react";
import { useLocation } from "react-router";

export const MAX_SCREENS = 50;
const ITEM = "sb.scroll";

type Store = Pick<Storage, "getItem" | "setItem"> | null;

const defaultStore = (): Store => {
  try {
    return typeof sessionStorage === "undefined" ? null : sessionStorage;
  } catch {
    return null;
  }
};

export const scrollKey = (pathname: string, search: string) => `${pathname}${search}`;

function load(store: Store): Record<string, unknown> {
  try {
    const raw = store?.getItem(ITEM);
    const got: unknown = raw ? JSON.parse(raw) : {};
    return got && typeof got === "object" && !Array.isArray(got) ? (got as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

export function readScroll(key: string, store: Store = defaultStore()): number | null {
  const y = load(store)[key];
  return typeof y === "number" && Number.isFinite(y) && y >= 0 ? Math.round(y) : null;
}

export function saveScroll(key: string, y: number, store: Store = defaultStore()): void {
  if (!store) return;
  const all = load(store);
  delete all[key]; // re-inserted last: the newest
  all[key] = Math.max(0, Math.round(y));
  const keys = Object.keys(all);
  for (const old of keys.slice(0, Math.max(0, keys.length - MAX_SCREENS))) delete all[old];
  try {
    store.setItem(ITEM, JSON.stringify(all));
  } catch {
    // full or denied: forget it
  }
}

/** Keep the window's scroll position for this screen while it is shown,
 * and put it back when the screen comes back. `ready`: the content is there
 * (restoring before it renders would land short). */
export function useScrollMemory(ready: boolean): void {
  const { pathname, search } = useLocation();
  const key = scrollKey(pathname, search);
  useEffect(() => {
    if (!ready) return;
    // review fix: a screen with no saved place opens at the top
    const y = readScroll(key) ?? 0;
    if (typeof window.scrollTo === "function") window.scrollTo(0, y);
    const onScroll = () => saveScroll(key, window.scrollY);
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, [key, ready]);
}

import { Suspense, lazy, useEffect, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router"; // repolish Task 25
import { registerHotkey, triggerHotkey } from "../lib/hotkeys"; // repolish Task 25
// 083 F1/T1: the palette, the key map and the More sheet load after first paint (or on open)
// 083 T8 fix round 1: the shell owns ⌘K and the open state, so Search works before the chunk loads
const loadPalette = () => import("./CommandPalette");
const CommandPalette = lazy(() => loadPalette().then((m) => ({ default: m.CommandPalette })));
const KeyboardMap = lazy(() => import("./KeyboardMap").then((m) => ({ default: m.KeyboardMap })));
const MoreSheet = lazy(() => import("./MoreSheet").then((m) => ({ default: m.MoreSheet })));
import { useFeedUnread, useOverview } from "../api/queries"; // Pair Task 25
import { useCrewInbox } from "../api/crewDesk"; // 088 T10
import { ChunkErrorBoundary } from "./ChunkErrorBoundary"; // 083 fix wave I2
import { StaleBanner } from "./ui"; // 083 T4
import { useLiveStatus } from "../live/LiveEvents";
import { NamedIcon, type IconName } from "./icons";
import { NewTaskProvider, useNewTask } from "./NewTaskSheet"; // repolish Task 6; 086 T4: useNewTask
import { Toaster } from "sonner"; // repolish Task 15
import { useResolvedTheme } from "../lib/theme"; // P2e Task 1
import { useFocusReporting } from "../lib/focus"; // Pair Task 17
import { NewerBuildBar } from "../lib/newerBuild"; // 075 Task 2
import { NotifyBanner } from "./NotifyBanner"; // 086 T7

/* 086 T4: one `Tab` table for the phone bar and the desktop rail (R25, R26).
   Phone: Inbox, Runs, New, Activity, More (Chat, Jam, Settings). Rail (1024 px
   and up): Inbox, Runs, Activity, Chat, Jam, Settings; New is the page-header
   button there. Active state reads the pathname and the search (R27): Inbox
   owns `/` without `view=activity`, Activity owns `/?view=activity`, and a
   detail page keeps its parent place active. */
export type Tab = {
  to: string;
  label: string;
  icon: IconName;
  owns: (pathname: string, search: string) => boolean;
  phone: boolean; // in the phone's bar
  rail: boolean; // on the desktop rail
  more?: boolean; // in the phone's More sheet
  kind?: "new" | "more"; // a button, not a link
};
const isActivity = (search: string) => new URLSearchParams(search).get("view") === "activity";
export const AGENTS_PATHS = /^\/(agents|tasks|runs|stack-reviews|workspace|worktrees|issues|my-prs)(\/|$)/; // 090 Task 7: my-prs
const never = () => false;
export const TABS: Tab[] = [
  { to: "/", label: "Inbox", icon: "inbox", phone: true, rail: true,
    owns: (p, s) => (p === "/" && !isActivity(s)) || p.startsWith("/questions") || p.startsWith("/tasks/new") },
  { to: "/agents", label: "Runs", icon: "agents", phone: true, rail: true,
    owns: (p) => AGENTS_PATHS.test(p) && !p.startsWith("/tasks/new") },
  { to: "/tasks/new", label: "New", icon: "plus", phone: true, rail: false, kind: "new", owns: never },
  { to: "/?view=activity", label: "Activity", icon: "feed", phone: true, rail: true, owns: (p, s) => p === "/" && isActivity(s) },
  { to: "/chat", label: "Chat", icon: "chat", phone: false, rail: true, more: true, owns: (p) => p.startsWith("/chat") },
  { to: "/jam", label: "Jam", icon: "lightbulb", phone: false, rail: true, more: true, owns: (p) => /^\/jam(\/|$)/.test(p) }, // 047 Task 8
  { to: "/crew", label: "Crew desk", icon: "hand", phone: false, rail: true, more: true, owns: (p) => /^\/crew(\/|$)/.test(p) }, // 088 T10
  { to: "/settings", label: "Settings", icon: "settings", phone: false, rail: true, more: true, owns: (p) => p.startsWith("/settings") },
  { to: "", label: "More", icon: "more", phone: true, rail: false, kind: "more", owns: never },
];
export const MORE_TABS: Tab[] = TABS.filter((t) => t.more);
/* end 086 T4 */

export function useIsDesktop(): boolean {
  const query = "(min-width: 1024px)";
  const read = () => typeof window.matchMedia === "function" && window.matchMedia(query).matches;
  const [desktop, setDesktop] = useState(read);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const on = () => setDesktop(mql.matches);
    on();
    mql.addEventListener("change", on);
    return () => mql.removeEventListener("change", on);
  }, []);
  return desktop;
}

/* 086 T4: the bar and the rail render the one table. New opens the New task
   sheet over the page (no navigation); More opens the sheet of the rest. The
   needs-you badge is Inbox's, the unread badge Activity's (R25). */
function Tabs({ phone = false }: { phone?: boolean }) {
  const { pathname, search } = useLocation();
  const overview = useOverview();
  // repolish Task 15: the badge is the Inbox's Needs you count (R5), not every pending question
  const pending = overview.data?.needs_you ?? 0;
  const unread = useFeedUnread().data?.unread ?? 0; // Pair Task 25
  const crewBadge = useCrewInbox().data?.badge ?? 0; // 088 T10: your T2, past due and alarms
  const newTask = useNewTask();
  const [more, setMore] = useState(false); // Pair Task 25
  const working = (overview.data?.runs ?? []).some((r) => r.status === "starting" || r.status === "running");
  const moreActive = MORE_TABS.some((t) => t.owns(pathname, search));
  return (
    <nav aria-label="Main">
      {TABS.filter((t) => (phone ? t.phone : t.rail)).map((t) => {
        if (t.kind === "new")
          return (
            <button key="new" type="button" className="tab-new" aria-label="New task" aria-haspopup="dialog" onClick={() => newTask.open()}>
              <NamedIcon name={t.icon} size={22} />
              <span>{t.label}</span>
            </button>
          );
        if (t.kind === "more")
          return (
            <button
              key="more"
              type="button"
              className={moreActive ? "active" : undefined}
              aria-haspopup="dialog"
              aria-expanded={more}
              aria-current={moreActive ? "page" : undefined}
              onClick={() => setMore(true)}
            >
              <NamedIcon name={t.icon} size={22} />
              <span>{t.label}</span>
            </button>
          );
        const active = t.owns(pathname, search);
        return (
          <Link key={t.to} to={t.to} aria-current={active ? "page" : undefined} className={active ? "active" : undefined}>
            <NamedIcon name={t.icon} size={22} />
            <span>{t.label}</span>
            {t.to === "/" && pending > 0 && (
              <span className="count" aria-label={`${pending} need you`}>
                {pending}
              </span>
            )}
            {t.to === "/?view=activity" && unread > 0 && (
              <span className="count" aria-label={`${unread} unread`}>
                {unread}
              </span>
            )}
            {/* 088 T10 */}
            {t.to === "/crew" && crewBadge > 0 && (
              <span className="count" aria-label={`${crewBadge} crew asks need you`}>
                {crewBadge}
              </span>
            )}
            {t.to === "/agents" && working && <span className="pulse-dot" aria-label="Tasks moving" />}
          </Link>
        );
      })}
      {phone && more && (
        <ChunkErrorBoundary>
          <Suspense fallback={null}>
            <MoreSheet open={more} onOpenChange={setMore} />
          </Suspense>
        </ChunkErrorBoundary>
      )}
    </nav>
  );
}
/* end 086 T4 */

const BANNER = {
  connecting: "Reconnecting…",
  offline: "You're offline. Changes will show when the connection is back.",
};

// repolish final fix (T4): "Reconnecting…" only after the stream has been
// live, or when the first connect takes more than 3 s; offline always shows.
const FIRST_CONNECT_MS = 3000;
function useBanner(status: "connecting" | "live" | "offline"): boolean {
  const [wasLive, setWasLive] = useState(false);
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (status === "live") setWasLive(true);
  }, [status]);
  useEffect(() => {
    if (status !== "connecting" || wasLive) return;
    const timer = setTimeout(() => setSlow(true), FIRST_CONNECT_MS);
    return () => clearTimeout(timer);
  }, [status, wasLive]);
  if (status === "offline") return true;
  return status === "connecting" && (wasLive || slow);
}
// end repolish final fix

// repolish Task 25: g then a letter (global, never while typing)
// nav reorganize: g h Inbox, g a Runs, g c Chat, g j Jam, g s Settings;
// g t Tasks, g w Worktrees, g i Issues (Runs tabs); g f Activity
// 086 T4: the keys stay; the labels are the tabs' words (R29)
function GoToKeys() {
  const navigate = useNavigate();
  useEffect(() => {
    const offs = [
      { keys: "g h", label: "Go to Inbox", to: "/" }, // 086 T4
      { keys: "g a", label: "Go to Runs", to: "/agents" }, // 086 T4
      { keys: "g c", label: "Go to Chat", to: "/chat" },
      { keys: "g j", label: "Go to Jam", to: "/jam" },
      { keys: "g s", label: "Go to Settings", to: "/settings" },
      { keys: "g f", label: "Go to Activity", to: "/?view=activity" },
      { keys: "g t", label: "Go to Tasks", to: "/tasks" },
      { keys: "g w", label: "Go to Worktrees", to: "/worktrees" },
      { keys: "g i", label: "Go to Issues", to: "/issues" },
      { keys: "g d", label: "Go to Crew desk", to: "/crew" }, // 088 T10: g w is Worktrees
  ].map(({ keys, label, to }) =>
      registerHotkey({ keys, label, scope: "global", handler: () => void navigate(to) }),
    );
    return () => offs.forEach((off) => off());
  }, [navigate]);
  return null;
}
// end repolish Task 25

// 083 T8 fix round 1: ⌘K and the phone's Search open the palette at once; its
// chunk mounts on the first open (and is fetched when the browser is idle)
function usePalette() {
  const [open, setOpen] = useState(false);
  const [mounted, setMounted] = useState(false);
  useEffect(
    () =>
      registerHotkey({
        keys: "mod+k",
        label: "Command palette",
        scope: "global",
        handler: () => {
          setMounted(true);
          setOpen(true);
        },
      }),
    [],
  );
  useEffect(() => {
    const prefetch = () => void loadPalette().catch(() => {}); // a gone chunk shows when it is opened
    if (typeof window.requestIdleCallback === "function") {
      const id = window.requestIdleCallback(prefetch);
      return () => window.cancelIdleCallback(id);
    }
    const timer = setTimeout(prefetch, 2000);
    return () => clearTimeout(timer);
  }, []);
  return { open, setOpen, mounted };
}

const CONN_TEXT = { live: "Live updates connected", connecting: "Live updates connecting", offline: "Live updates offline" };
// end 083 T8 fix round 1

export function AppShell({ children }: { children: ReactNode }) {
  const desktop = useIsDesktop();
  const theme = useResolvedTheme(); // P2e Task 1
  const status = useLiveStatus();
  const banner = useBanner(status); // repolish final fix (T4)
  const palette = usePalette(); // 083 T8 fix round 1
  useFocusReporting(); // Pair Task 17: the task page in view holds its Telegram pushes
  // repolish Task 15: the browser tab title shows the same count as the badge (R5)
  const needsYou = useOverview().data?.needs_you ?? 0;
  useEffect(() => {
    document.title = needsYou > 0 ? `(${needsYou}) Switchboard` : "Switchboard";
  }, [needsYou]);
  // end repolish Task 15
  return (
    <NewTaskProvider>
    {/* repolish Task 25 */}
    <GoToKeys />
    {palette.mounted && ( // 083 T8 fix round 1
      <ChunkErrorBoundary quiet>
        <Suspense fallback={null}>
          <CommandPalette open={palette.open} onOpenChange={palette.setOpen} />
        </Suspense>
      </ChunkErrorBoundary>
    )}
    <ChunkErrorBoundary quiet>
      <Suspense fallback={null}>
        <KeyboardMap />
      </Suspense>
    </ChunkErrorBoundary>
    {/* end repolish Task 25 */}
    <div className={desktop ? "shell shell-desktop" : "shell shell-phone"}>
      {/* a div, not <aside>: the Chat page's agents panel is the page's only "complementary" */}
      {desktop && (
        <div className="nav-rail">
          <Tabs />
        </div>
      )}
      <div className="shell-main">
        {/* repolish Task 25: phones have no keyboard; the header gets a search button */}
        {!desktop && (
          <button type="button" className="palette-search-btn" aria-label="Search" onClick={() => triggerHotkey("mod+k")}>
            <NamedIcon name="search" size={20} />
          </button>
        )}
        {/* end repolish Task 25 */}
        <span className={`conn-dot conn-${status}`} role="status">
          <span className="sr-only">{CONN_TEXT[status]}</span>{/* 083 T8 fix round 1: an honest live region */}
        </span>
        {banner && status !== "live" && ( // repolish final fix (T4)
          <StaleBanner>{BANNER[status]}</StaleBanner> /* 083 T4 */
        )}
        {/* 086 T7 */}
        <NotifyBanner />
        {/* end 086 T7 */}
        <NewerBuildBar /> {/* 075 Task 2: a newer web build is deployed */}
        <main>{children}</main>
      </div>
      {!desktop && (
        <footer className="tabbar">
          <Tabs phone />{/* Pair Task 25 */}
        </footer>
      )}
      {/* repolish Task 15: one toaster (snooze and clear; errors stay in their row) */}
      <Toaster position={desktop ? "bottom-right" : "top-center"} theme={theme} />
    </div>
    </NewTaskProvider>
  );
}
// end repolish Task 4

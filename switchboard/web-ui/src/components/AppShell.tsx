import { useEffect, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router"; // repolish Task 25
import { CommandPalette } from "./CommandPalette"; // repolish Task 25
import { KeyboardMap } from "./KeyboardMap"; // repolish Task 25
import { registerHotkey, triggerHotkey } from "../lib/hotkeys"; // repolish Task 25
import { useOverview } from "../api/queries";
import { useLiveStatus } from "../live/LiveEvents";
import { NamedIcon, type IconName } from "./icons";
import { NewTaskProvider } from "./NewTaskSheet"; // repolish Task 6
import { Toaster } from "sonner"; // repolish Task 15
import { useResolvedTheme } from "../lib/theme"; // P2e Task 1
import { useFocusReporting } from "../lib/focus"; // Pair Task 17

// repolish Task 4: four places. Detail pages keep their parent tab active.
// P2e Task 5: Home · Tasks · Chat · Settings. A question belongs to Home
// (what needs you); runs, plans and stack reviews are drill-downs of Tasks.
const TABS: { to: string; label: string; icon: IconName; owns: (p: string) => boolean }[] = [
  { to: "/", label: "Home", icon: "inbox", owns: (p) => p === "/" || p.startsWith("/questions") || p.startsWith("/tasks/new") },
  {
    to: "/tasks",
    label: "Tasks",
    icon: "agents",
    owns: (p) => /^\/(tasks|runs|stack-reviews)(\/|$)/.test(p) && !p.startsWith("/tasks/new"),
  },
  { to: "/chat", label: "Chat", icon: "chat", owns: (p) => p.startsWith("/chat") },
  { to: "/settings", label: "Settings", icon: "settings", owns: (p) => p.startsWith("/settings") },
];
// end P2e Task 5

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

function Tabs() {
  const { pathname } = useLocation();
  const overview = useOverview();
  // repolish Task 15: the badge is the Inbox's Needs you count (R5), not every pending question
  const pending = overview.data?.needs_you ?? 0;
  // end repolish Task 15
  const working = (overview.data?.runs ?? []).some((r) => r.status === "starting" || r.status === "running");
  return (
    <nav aria-label="Main">
      {TABS.map((t) => {
        const active = t.owns(pathname);
        return (
          <Link key={t.to} to={t.to} aria-current={active ? "page" : undefined} className={active ? "active" : undefined}>
            <NamedIcon name={t.icon} size={22} />
            <span>{t.label}</span>
            {t.to === "/" && pending > 0 && ( // P2e Task 5: the Needs-you badge is Home's
              <span className="count" aria-label={`${pending} need you`}>
                {pending}
              </span>
            )}
            {t.to === "/tasks" && working && <span className="pulse-dot" aria-label="Tasks moving" />}
          </Link>
        );
      })}
    </nav>
  );
}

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
// P2e Task 5: g h Home, g t Tasks, g c Chat, g s Settings
function GoToKeys() {
  const navigate = useNavigate();
  useEffect(() => {
    const offs = [
      { keys: "g h", label: "Go to Home", to: "/" },
      { keys: "g i", label: "Go to Home (was Inbox)", to: "/" },
      { keys: "g t", label: "Go to Tasks", to: "/tasks" },
      { keys: "g a", label: "Go to Tasks (was Agents)", to: "/tasks" },
      { keys: "g c", label: "Go to Chat", to: "/chat" },
      { keys: "g s", label: "Go to Settings", to: "/settings" },
    ].map(({ keys, label, to }) =>
      registerHotkey({ keys, label, scope: "global", handler: () => void navigate(to) }),
    );
    return () => offs.forEach((off) => off());
  }, [navigate]);
  return null;
}
// end repolish Task 25

export function AppShell({ children }: { children: ReactNode }) {
  const desktop = useIsDesktop();
  const theme = useResolvedTheme(); // P2e Task 1
  const status = useLiveStatus();
  const banner = useBanner(status); // repolish final fix (T4)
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
    <CommandPalette />
    <KeyboardMap />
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
        <span className={`conn-dot conn-${status}`} role="img" aria-label={`Live updates: ${status}`} />
        {banner && status !== "live" && ( // repolish final fix (T4)
          <div className="conn-banner" role="status" aria-live="polite">
            {BANNER[status]}
          </div>
        )}
        <main>{children}</main>
      </div>
      {!desktop && (
        <footer className="tabbar">
          <Tabs />
        </footer>
      )}
      {/* repolish Task 15: one toaster (snooze and clear; errors stay in their row) */}
      <Toaster position={desktop ? "bottom-right" : "top-center"} theme={theme} />
    </div>
    </NewTaskProvider>
  );
}
// end repolish Task 4

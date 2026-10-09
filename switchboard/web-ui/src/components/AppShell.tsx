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

// repolish Task 4: four places. Detail pages keep their parent tab active.
const TABS: { to: string; label: string; icon: IconName; owns: (p: string) => boolean }[] = [
  { to: "/", label: "Chat", icon: "chat", owns: (p) => p === "/" || p.startsWith("/tasks/new") },
  { to: "/inbox", label: "Inbox", icon: "inbox", owns: (p) => p.startsWith("/inbox") || p.startsWith("/questions") },
  {
    to: "/agents",
    label: "Agents",
    icon: "agents",
    owns: (p) => /^\/(agents|runs|tasks|stack-reviews)/.test(p) && !p.startsWith("/tasks/new"),
  },
  { to: "/settings", label: "Settings", icon: "settings", owns: (p) => p.startsWith("/settings") },
];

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
            {t.to === "/inbox" && pending > 0 && (
              <span className="count" aria-label={`${pending} need you`}>
                {pending}
              </span>
            )}
            {t.to === "/agents" && working && <span className="pulse-dot" aria-label="Agents working" />}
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

// repolish Task 25: g then c / i / a / s (global, never while typing)
function GoToKeys() {
  const navigate = useNavigate();
  useEffect(() => {
    const offs = [
      { keys: "g c", label: "Go to Chat", to: "/" },
      { keys: "g i", label: "Go to Inbox", to: "/inbox" },
      { keys: "g a", label: "Go to Agents", to: "/agents" },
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
  const status = useLiveStatus();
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
        <div className="rail">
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
        {status !== "live" && (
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
      <Toaster position={desktop ? "bottom-right" : "top-center"} theme="dark" />
    </div>
    </NewTaskProvider>
  );
}
// end repolish Task 4

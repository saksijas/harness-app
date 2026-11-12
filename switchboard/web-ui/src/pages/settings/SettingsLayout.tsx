// P2e Task 9: Settings in six groups. Desktop: a side nav and the open group
// (`/settings` is General). Phone: `/settings` is a grouped list; a group
// opens on its own page with a way back.
import { Link, Outlet, useLocation } from "react-router";
import { Suspense } from "react"; // 083 F1/T1
import { RouteFallback } from "../../components/RouteFallback"; // 083 F1/T1
import { useIsDesktop } from "../../components/AppShell";
import { Board, Tile } from "../../components/ui"; // 083 T7
import { NamedIcon, type IconName } from "../../components/icons";

export const SETTINGS_PAGES: { slug: string; label: string; icon: IconName; hint: string }[] = [
  { slug: "general", label: "General", icon: "settings", hint: "Who you are, look and alerts" },
  { slug: "repositories", label: "Repositories", icon: "read", hint: "Checks and what agents may do" },
  { slug: "agents", label: "Agents", icon: "agents", hint: "Personas" },
  { slug: "accounts", label: "Accounts", icon: "hand", hint: "Capacity and health" },
  { slug: "integrations", label: "Integrations", icon: "web", hint: "GitHub, Linear, Telegram and MCP" }, // Pair Task 24
  { slug: "improve", label: "Improve", icon: "helper", hint: "Ideas and your bucket list" }, // P5a Task 8
  { slug: "advanced", label: "Advanced", icon: "tool", hint: "Rarely needed" },
];

export function SettingsLayout() {
  const { pathname } = useLocation();
  const desktop = useIsDesktop();
  const rest = pathname.replace(/^\/settings\/?/, "").replace(/\/$/, "");
  const slug = rest === "" ? (desktop ? "general" : "") : rest.split("/")[0];
  const page = SETTINGS_PAGES.find((p) => p.slug === slug);

  if (!desktop && slug === "") {
    return (
      <div className="settings-layout">
        <div className="settings-page">
          <h1>Settings</h1>
          <nav aria-label="Settings">
            <Board>
              {SETTINGS_PAGES.map((p) => (
                <Tile key={p.slug} to={`/settings/${p.slug}`} className="settings-tile">
                  <span className="settings-tile-title">
                    <NamedIcon name={p.icon} /> {p.label}
                  </span>
                  <span className="muted small">{p.hint}</span>
                </Tile>
              ))}
            </Board>
          </nav>
        </div>
      </div>
    );
  }

  return (
    <div className={`settings-layout${desktop ? " settings-desktop" : ""}`}>
      {desktop ? (
        <nav aria-label="Settings" className="settings-side">
          {SETTINGS_PAGES.map((p) => (
            <Link key={p.slug} to={`/settings/${p.slug}`} aria-current={p.slug === slug ? "page" : undefined}>
              <NamedIcon name={p.icon} /> {p.label}
            </Link>
          ))}
        </nav>
      ) : (
        <Link className="settings-back" to="/settings">
          ‹ Settings
        </Link>
      )}
      <div className="settings-page">
        {page && <h1>{page.label}</h1>}
        <Suspense fallback={<RouteFallback />}>
          <Outlet />
        </Suspense>
      </div>
    </div>
  );
}

// repolish Task 21
import { Link, Outlet, useLocation } from "react-router";
import { useIsDesktop } from "../../components/AppShell";
import { NamedIcon, type IconName } from "../../components/icons";

export const SETTINGS_PAGES: { slug: string; label: string; icon: IconName }[] = [
  { slug: "general", label: "General", icon: "settings" },
  { slug: "connections", label: "Connections", icon: "web" },
  { slug: "repositories", label: "Repositories", icon: "read" },
  { slug: "agents", label: "Agents & personas", icon: "agents" },
  { slug: "permissions", label: "Permissions", icon: "hand" },
  { slug: "advanced", label: "Advanced", icon: "tool" },
];

/** Phones: `/settings` is a grouped list and each page has a back link to
 * it. Desktop: a sub-nav beside the page; `/settings` shows General. */
export function SettingsLayout() {
  const desktop = useIsDesktop();
  const { pathname } = useLocation();
  const rest = pathname.replace(/^\/settings\/?/, "").replace(/\/$/, "");
  const root = rest === "";
  const slug = root ? (desktop ? "general" : null) : rest.split("/")[0];
  const page = SETTINGS_PAGES.find((p) => p.slug === slug);

  if (!desktop && root) {
    return (
      <div className="settings-list">
        {SETTINGS_PAGES.map((p) => (
          <Link key={p.slug} className="settings-row" to={`/settings/${p.slug}`}>
            <span className="settings-row-label">
              <NamedIcon name={p.icon} /> {p.label}
            </span>
            <NamedIcon name="chevron" />
          </Link>
        ))}
      </div>
    );
  }

  return (
    <div className="settings-layout" data-wide={desktop}>
      {desktop && (
        <nav aria-label="Settings" className="settings-subnav">
          {SETTINGS_PAGES.map((p) => (
            <Link
              key={p.slug}
              to={`/settings/${p.slug}`}
              aria-current={p.slug === slug ? "page" : undefined}
            >
              <NamedIcon name={p.icon} /> {p.label}
            </Link>
          ))}
        </nav>
      )}
      <div className="settings-page">
        {!desktop && (
          <Link className="back-link" to="/settings">
            Settings
          </Link>
        )}
        {page && <h1>{page.label}</h1>}
        {/* the index route on desktop is General; `Outlet` renders it */}
        <Outlet />
      </div>
    </div>
  );
}
// end repolish Task 21

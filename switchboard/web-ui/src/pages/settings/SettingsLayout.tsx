// repolish Task 21 (tabs: one horizontal tab bar at every width)
import { Link, Outlet, useLocation } from "react-router";
import { NamedIcon, type IconName } from "../../components/icons";

export const SETTINGS_PAGES: { slug: string; label: string; icon: IconName }[] = [
  { slug: "agents", label: "Agents & personas", icon: "agents" },
  { slug: "access", label: "Access", icon: "settings" },
  { slug: "repositories", label: "Repositories", icon: "read" },
  { slug: "permissions", label: "Permissions", icon: "hand" },
  { slug: "connections", label: "Connections", icon: "web" },
  { slug: "advanced", label: "Advanced", icon: "tool" },
];

/** A tab bar over every Settings page; it scrolls sideways on a phone.
 * `/settings` shows the first tab. */
export function SettingsLayout() {
  const { pathname } = useLocation();
  const rest = pathname.replace(/^\/settings\/?/, "").replace(/\/$/, "");
  const slug = rest === "" ? "agents" : rest.split("/")[0];
  const page = SETTINGS_PAGES.find((p) => p.slug === slug);

  return (
    <div className="settings-layout">
      <nav aria-label="Settings" className="settings-tabs">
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
      <div className="settings-page">
        {page && <h1>{page.label}</h1>}
        <Outlet />
      </div>
    </div>
  );
}
// end repolish Task 21

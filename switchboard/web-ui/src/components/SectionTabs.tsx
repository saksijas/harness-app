// nav reorganize: the tab strip inside a place (Home: Needs you / Activity;
// Agents: Tasks / Sessions / Worktrees / Issues). Real links, so every tab is
// a URL; the current one carries aria-current.
import { Link } from "react-router";

export type SectionTab = { to: string; label: string; active: boolean };

export function SectionTabs({ label, tabs }: { label: string; tabs: SectionTab[] }) {
  return (
    <nav className="section-tabs" aria-label={label}>
      {tabs.map((t) => (
        <Link key={t.label} to={t.to} aria-current={t.active ? "page" : undefined}>
          {t.label}
        </Link>
      ))}
    </nav>
  );
}

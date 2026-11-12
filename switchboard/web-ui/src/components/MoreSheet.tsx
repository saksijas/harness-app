// Pair Task 25: the phone's "More": the places the bottom bar has no room for.
// 086 T4: Chat, Jam and Settings (R25).
import { Link, useLocation } from "react-router";
import { NamedIcon } from "./icons";
import { Sheet } from "./Sheet";
import { MORE_TABS } from "./AppShell";

export function MoreSheet({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { pathname, search } = useLocation(); // 086 T4
  return (
    <Sheet open={open} onOpenChange={onOpenChange} title="More">
      <ul className="more-list">
        {MORE_TABS.map((t) => (
          <li key={t.to}>
            <Link
              to={t.to}
              className="more-link"
              aria-current={t.owns(pathname, search) ? "page" : undefined}
              onClick={() => onOpenChange(false)}
            >
              <NamedIcon name={t.icon} size={22} />
              <span>{t.label}</span>
            </Link>
          </li>
        ))}
      </ul>
    </Sheet>
  );
}
// end Pair Task 25

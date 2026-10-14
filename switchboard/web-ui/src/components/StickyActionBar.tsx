// P2e Task 4: the bar of a decision on a phone, pinned above the tab bar
// (styles.css `.sticky-bar`): the plan gate on the task page and the plan page.
import type { ReactNode } from "react";

export function StickyActionBar({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="sticky-bar" role="toolbar" aria-label={label}>
      {children}
    </div>
  );
}

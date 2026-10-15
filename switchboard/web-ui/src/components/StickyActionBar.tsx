// P2e Task 4: the bar of a decision on a phone, pinned above the tab bar
// (styles.css `.sticky-bar`): the plan gate on the task page and the plan page.
import { type ReactNode, useLayoutEffect, useRef } from "react";

/** P2e final fix: the page's heading, made focusable, takes focus that would fall to <body>. */
export function focusPageHeading() {
  const heading = document.querySelector<HTMLElement>("main h1") ?? document.querySelector<HTMLElement>("h1");
  if (!heading) return;
  if (!heading.hasAttribute("tabindex")) heading.setAttribute("tabindex", "-1");
  heading.focus();
}

const lost = () => {
  const active = document.activeElement;
  return !active || active === document.body || !active.isConnected;
};

export function StickyActionBar({ label, children }: { label: string; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  // P2e final fix: the bar leaves once its decision is answered; focus inside it
  // goes to the page's heading instead of falling to <body>.
  useLayoutEffect(() => {
    const bar = ref.current;
    return () => {
      if (!bar || !bar.contains(document.activeElement)) return;
      setTimeout(() => {
        if (lost()) focusPageHeading();
      }, 0);
    };
  }, []);
  return (
    <div ref={ref} className="sticky-bar" data-testid="sticky-bar" role="group" aria-label={label} /* P2e final fix: a group (a toolbar promises arrow keys) */>
      {children}
    </div>
  );
}

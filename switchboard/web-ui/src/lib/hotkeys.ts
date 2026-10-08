import { useEffect, useRef } from "react";

/** True while the user is typing: single-key shortcuts must not fire. */
export function isTyping(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
}

type Handlers = Record<string, (event: KeyboardEvent) => void>;

/** Single-key shortcuts (`j`, `k`, `a`, `d`, `/`, `Enter`) for this page. */
export function useHotkeys(handlers: Handlers, enabled = true): void {
  const latest = useRef(handlers);
  useEffect(() => {
    latest.current = handlers;
  });
  useEffect(() => {
    if (!enabled) return;
    const onKey = (event: KeyboardEvent) => {
      // repolish Task 16: "Alt+ArrowUp" handlers; other Alt keys stay free.
      const name = event.altKey ? `Alt+${event.key}` : event.key;
      if (event.metaKey || event.ctrlKey || (event.altKey && !latest.current[name]) || isTyping(event.target)) return;
      // end repolish Task 16
      // Enter on a focused button or link must activate it, not the shortcut.
      if (event.key === "Enter" && event.target instanceof Element && event.target.closest("a, button")) {
        return;
      }
      const handler = latest.current[name]; // repolish Task 16
      if (!handler) return;
      event.preventDefault();
      handler(event);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enabled]);
}

/** j/k selection over a list of `count` items; the index stays in range. */
export function step(index: number, delta: number, count: number): number {
  if (count === 0) return 0;
  return Math.min(Math.max(index + delta, 0), count - 1);
}

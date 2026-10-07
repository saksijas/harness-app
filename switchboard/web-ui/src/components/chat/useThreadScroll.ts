import { useCallback, useLayoutEffect, useRef, useState } from "react";
import type { Opening } from "../../lib/chatModel";

/** The thread's scroll behaviour.
 * - It opens at the newest message, or at the "N new" divider when there are
 *   unread replies; opening never animates.
 * - While the reader is within 80 px of the end, new rows keep the view
 *   pinned to the bottom; once they scrolled up, nothing moves the view.
 * - "Load older" keeps the reader's place: the distance from the end is
 *   recorded before the merge and restored after it (Safari has no
 *   `overflow-anchor`).
 * - "Latest" scrolls smoothly, unless the reader prefers reduced motion. */
const PIN_PX = 80;

function elementByKey(root: HTMLElement | null, key: string): HTMLElement | null {
  if (!root) return null;
  for (const el of root.querySelectorAll<HTMLElement>("[data-key]")) {
    if (el.dataset.key === key) return el;
  }
  return null;
}

function reducedMotion(): boolean {
  return typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-reduced-motion: reduce)").matches
    : false;
}

export function useThreadScroll({
  ready,
  opening,
  token,
  onBottom,
}: {
  ready: boolean;
  opening: Opening;
  /** Changes whenever rows are added or removed. */
  token: string;
  /** The reader is at the end of the thread. */
  onBottom: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const opened = useRef(false);
  const fromEnd = useRef<number | null>(null);
  const [atBottom, setAtBottom] = useState(true);
  const latest = useRef({ onBottom });
  latest.current = { onBottom };

  const measure = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight <= PIN_PX;
    pinned.current = near;
    setAtBottom(near);
    if (near) latest.current.onBottom();
  }, []);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || !ready) return;
    if (!opened.current) {
      opened.current = true;
      const divider = opening.kind === "unread" ? elementByKey(el, "unread") : null;
      if (divider) {
        pinned.current = false;
        divider.scrollIntoView?.({ block: "start" });
        measure();
      } else {
        el.scrollTop = el.scrollHeight;
        pinned.current = true;
        latest.current.onBottom();
      }
      return;
    }
    if (fromEnd.current !== null) {
      el.scrollTop = el.scrollHeight - fromEnd.current;
      fromEnd.current = null;
      return;
    }
    if (pinned.current) el.scrollTop = el.scrollHeight;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `token` is the trigger
  }, [ready, token]);

  const keepPlace = useCallback(() => {
    const el = ref.current;
    if (el) fromEnd.current = el.scrollHeight - el.scrollTop;
  }, []);

  const jumpToLatest = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    pinned.current = true;
    if (!reducedMotion() && typeof el.scrollTo === "function") {
      el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    } else {
      el.scrollTop = el.scrollHeight;
    }
    setAtBottom(true);
    latest.current.onBottom();
  }, []);

  /** Bring a row into view in the middle of the thread (search results). */
  const reveal = useCallback((key: string) => {
    // After the day opened and the message unfolded, on the next frame.
    const run = () => {
      pinned.current = false;
      elementByKey(ref.current, key)?.scrollIntoView?.({ block: "center" });
      measure();
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
    else run();
  }, [measure]);

  /** Bring the oldest waiting card into view (the thread is in time order). */
  const revealWaiting = useCallback(() => {
    const all = ref.current?.querySelectorAll<HTMLElement>('[data-waiting="true"]');
    const oldest = all && all.length ? all[0] : undefined;
    pinned.current = false;
    oldest?.scrollIntoView?.({ block: "center" });
    measure();
  }, [measure]);

  return { ref, onScroll: measure, atBottom, keepPlace, jumpToLatest, reveal, revealWaiting };
}

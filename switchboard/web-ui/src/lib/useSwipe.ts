import { type RefObject, useEffect, useRef, useState } from "react";

const DECIDE_PX = 10; // spec §12.3: vertical movement over 10px first cancels

// repolish Task 15: horizontal swipe on one row (R17: every swipe also has a button).
// The callbacks are read through a ref, so a parent passing new arrows each
// render never resets a swipe in progress. A pointercancel (the browser took
// the gesture to scroll) never fires; the click that ends a swipe is swallowed
// so a link under the finger is not followed as well.
export function useSwipe(
  ref: RefObject<HTMLElement | null>,
  { onLeft, onRight, threshold = 80 }: { onLeft?: () => void; onRight?: () => void; threshold?: number },
): { dx: number } {
  const [dx, setDx] = useState(0);
  const handlers = useRef({ onLeft, onRight });
  useEffect(() => {
    handlers.current = { onLeft, onRight };
  });
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    let start: { x: number; y: number } | null = null;
    let mode: "undecided" | "horizontal" | "vertical" = "undecided";
    let last = 0;
    let swallowClick = false;
    const reset = () => {
      start = null;
      mode = "undecided";
      last = 0;
      setDx(0);
    };
    const down = (e: PointerEvent) => {
      start = { x: e.clientX, y: e.clientY };
      mode = "undecided";
      last = 0;
      swallowClick = false;
    };
    const move = (e: PointerEvent) => {
      if (!start) return;
      const mx = e.clientX - start.x;
      const my = e.clientY - start.y;
      if (mode === "undecided") {
        if (Math.abs(my) > DECIDE_PX && Math.abs(my) >= Math.abs(mx)) mode = "vertical";
        else if (Math.abs(mx) > DECIDE_PX) mode = "horizontal";
      }
      if (mode === "horizontal") {
        last = mx;
        setDx(mx);
      }
    };
    const up = () => {
      if (mode === "horizontal") {
        swallowClick = true;
        if (last <= -threshold) handlers.current.onLeft?.();
        else if (last >= threshold) handlers.current.onRight?.();
      }
      reset();
    };
    const click = (e: MouseEvent) => {
      if (!swallowClick) return;
      swallowClick = false;
      e.preventDefault();
      e.stopPropagation();
    };
    node.addEventListener("pointerdown", down);
    node.addEventListener("pointermove", move);
    node.addEventListener("pointerup", up);
    node.addEventListener("pointercancel", reset);
    node.addEventListener("click", click, true);
    return () => {
      node.removeEventListener("pointerdown", down);
      node.removeEventListener("pointermove", move);
      node.removeEventListener("pointerup", up);
      node.removeEventListener("pointercancel", reset);
      node.removeEventListener("click", click, true);
    };
  }, [ref, threshold]);
  return { dx };
}

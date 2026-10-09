import { renderHook, act } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useSwipe } from "./useSwipe";

function el() {
  const node = document.createElement("div");
  document.body.append(node);
  return { current: node };
}
const pointer = (node: HTMLElement, type: string, x: number, y: number) =>
  node.dispatchEvent(new PointerEvent(type, { clientX: x, clientY: y, bubbles: true, pointerId: 1 }));

describe("useSwipe (repolish Task 15)", () => {
  it("fires onLeft past 80px", () => {
    const ref = el(); const onLeft = vi.fn();
    renderHook(() => useSwipe(ref, { onLeft }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 100, 12); pointer(ref.current, "pointerup", 100, 12); });
    expect(onLeft).toHaveBeenCalledOnce();
  });
  it("vertical first: never fires", () => {
    const ref = el(); const onLeft = vi.fn();
    renderHook(() => useSwipe(ref, { onLeft }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 195, 40); pointer(ref.current, "pointermove", 90, 45); pointer(ref.current, "pointerup", 90, 45); });
    expect(onLeft).not.toHaveBeenCalled();
  });
  it("short swipe snaps back", () => {
    const ref = el(); const onRight = vi.fn();
    const { result } = renderHook(() => useSwipe(ref, { onRight }));
    act(() => { pointer(ref.current, "pointerdown", 100, 10); pointer(ref.current, "pointermove", 150, 10); pointer(ref.current, "pointerup", 150, 10); });
    expect(onRight).not.toHaveBeenCalled();
    expect(result.current.dx).toBe(0);
  });
  // Failure modes written before the code: a new callback each render must
  // not reset a swipe in progress (the page passes inline arrows); a
  // cancelled pointer (the browser took over to scroll) never fires; the
  // click that ends a swipe does not also follow a link under the finger.
  it("keeps the gesture across renders with new callbacks", () => {
    const ref = el(); const calls: string[] = [];
    const { rerender } = renderHook(() => useSwipe(ref, { onLeft: () => calls.push("left") }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 150, 10); });
    rerender();
    act(() => { pointer(ref.current, "pointermove", 100, 10); pointer(ref.current, "pointerup", 100, 10); });
    expect(calls).toEqual(["left"]);
  });
  it("pointercancel never fires", () => {
    const ref = el(); const onLeft = vi.fn();
    const { result } = renderHook(() => useSwipe(ref, { onLeft }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 100, 10); pointer(ref.current, "pointercancel", 100, 10); });
    expect(onLeft).not.toHaveBeenCalled();
    expect(result.current.dx).toBe(0);
  });
  it("swallows the click that ends a swipe, not the next one", () => {
    const ref = el(); const onClick = vi.fn();
    ref.current.addEventListener("click", onClick);
    renderHook(() => useSwipe(ref, { onLeft: () => {} }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 100, 10); pointer(ref.current, "pointerup", 100, 10); });
    ref.current.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onClick).not.toHaveBeenCalled();
    ref.current.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onClick).toHaveBeenCalledOnce();
  });
});

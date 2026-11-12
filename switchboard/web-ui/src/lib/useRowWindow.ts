// 083 F1/T3: long lists render only the rows near the viewport. Up to
// VIRTUAL_FROM rows nothing changes (every row renders). Past it the page
// scrolls as before (window scroll); the rows off screen are replaced by
// spacing (padding on a list, a spacer row in a table), so no CSS is needed.
// Rows keep their own markup: after each render the hook tells the
// virtualizer each child's index and lets it measure the child.
import { measureElement, useWindowVirtualizer } from "@tanstack/react-virtual";
import { useLayoutEffect, useRef, useState } from "react";

export const VIRTUAL_FROM = 100;

export interface RowWindow {
  /** Attach to the list (`ul`) or table body that holds the rows. */
  ref: React.RefObject<HTMLElement | null>;
  /** The indexes to render, in order. */
  indexes: number[];
  /** Space for the rows above and below the rendered ones, in px. */
  before: number;
  after: number;
  virtual: boolean;
}

/** `lead`: children before the first row (a table's top spacer row). */
export function useRowWindow(count: number, estimate: number, lead = 0): RowWindow {
  const ref = useRef<HTMLElement | null>(null);
  const virtual = count > VIRTUAL_FROM;
  // Where the list starts on the page. It moves when what is above it changes
  // size (a folded section, a banner, a skeleton), so it is measured after
  // layout and again whenever the page above resizes, never read in render.
  const [margin, setMargin] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!virtual || !el) return;
    const measure = () => {
      const top = Math.round(el.getBoundingClientRect().top + window.scrollY);
      setMargin((m) => (m === top ? m : top));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(measure);
    watch.observe(document.body);
    return () => watch.disconnect();
  }, [virtual]);
  const v = useWindowVirtualizer({
    count: virtual ? count : 0,
    estimateSize: () => estimate,
    overscan: 10,
    // a row that measures 0 (hidden, or no layout engine) keeps the estimate
    measureElement: (el, entry, inst) => measureElement(el, entry, inst) || estimate,
    scrollMargin: margin,
  });
  const items = v.getVirtualItems();
  useLayoutEffect(() => {
    if (!virtual || !ref.current) return;
    items.forEach((item, at) => {
      const child = ref.current?.children[at + lead] as HTMLElement | undefined;
      if (!child) return;
      child.dataset.index = String(item.index);
      v.measureElement(child);
    });
  });
  if (!virtual) return { ref, indexes: Array.from({ length: count }, (_, i) => i), before: 0, after: 0, virtual };
  const first = items[0];
  const last = items[items.length - 1];
  const total = v.getTotalSize();
  return {
    ref,
    indexes: items.map((i) => i.index),
    before: first ? first.start - v.options.scrollMargin : 0,
    after: last ? total - (last.end - v.options.scrollMargin) : 0,
    virtual,
  };
}

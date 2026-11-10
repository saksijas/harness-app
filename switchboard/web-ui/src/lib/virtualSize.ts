// workspace Task 10 review fix (spec 2026-10-28-workspace-ui §5): the
// transcript's row sizes survive the phone's Worktree view. Under
// display: none a ResizeObserver reports every mounted row as 0 px high,
// and @tanstack/virtual-core (3.19.9) caches that 0; back on the
// transcript, the restored scrollTop would map to later rows. This wraps
// the library's measurement: while hidden nothing is measured (the cached
// size stands), and a 0 or a detached row never replaces a cached size.
import { measureElement } from "@tanstack/react-virtual";

/** The part of a Virtualizer this reads (its size cache, by item key). */
export interface SizedList {
  indexFromElement: (element: Element) => number;
  itemSizeCache: Map<string | number | bigint, number>;
  options: { getItemKey: (index: number) => string | number | bigint; estimateSize: (index: number) => number };
}

type Measure<V> = (element: Element, entry: ResizeObserverEntry | undefined, list: V) => number;

export function keepSizeWhileHidden<V extends SizedList>(
  isShown: () => boolean,
  measure: Measure<V> = measureElement as unknown as Measure<V>,
): Measure<V> {
  return (element, entry, list) => {
    const kept = () => {
      const index = list.indexFromElement(element);
      return list.itemSizeCache.get(list.options.getItemKey(index)) ?? list.options.estimateSize(index);
    };
    if (!isShown() || !element.isConnected) return kept();
    const size = measure(element, entry, list);
    return size > 0 ? size : kept();
  };
}

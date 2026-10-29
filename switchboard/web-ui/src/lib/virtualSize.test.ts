/*
 * workspace Task 10 review fix: the transcript's row sizes survive the
 * phone's Worktree view (spec 2026-10-28-workspace-ui §5, failure mode 5).
 *
 * Under display: none a ResizeObserver reports every mounted row as 0 px
 * high, and @tanstack/virtual-core (3.19.9) caches that 0 (it has no zero
 * guard). Back on the transcript, the restored scrollTop then maps to later
 * rows: the operator sees other messages at the same offset.
 *
 * Ways it can fail, written before the code:
 * 1. a 0-height measurement while hidden replaces the cached size;
 * 2. any measurement taken while hidden replaces it (a row half laid out);
 * 3. a 0 reading while shown (a row detached mid-measure) replaces it;
 * 4. a real measurement while shown is ignored (rows never grow);
 * 5. a row never measured has no size at all (the estimate must stand in).
 */
import { describe, expect, test, vi } from "vitest";
import { keepSizeWhileHidden, type SizedList } from "./virtualSize";

function list(cache: Record<string, number>): SizedList {
  return {
    indexFromElement: () => 3,
    itemSizeCache: new Map(Object.entries(cache)),
    options: { getItemKey: (i: number) => `k${i}`, estimateSize: () => 64 },
  };
}
const row = (connected = true) => ({ isConnected: connected }) as unknown as Element;

describe("keepSizeWhileHidden", () => {
  test("1. a 0 while hidden keeps the cached size", () => {
    const measure = vi.fn(() => 0);
    expect(keepSizeWhileHidden(() => false, measure)(row(), undefined, list({ k3: 120 }))).toBe(120);
  });
  test("2. any reading while hidden keeps the cached size, and is not even taken", () => {
    const measure = vi.fn(() => 300);
    expect(keepSizeWhileHidden(() => false, measure)(row(), undefined, list({ k3: 120 }))).toBe(120);
    expect(measure).not.toHaveBeenCalled();
  });
  test("3. a 0 while shown, or a detached row, keeps the cached size", () => {
    expect(keepSizeWhileHidden(() => true, () => 0)(row(), undefined, list({ k3: 120 }))).toBe(120);
    expect(keepSizeWhileHidden(() => true, () => 300)(row(false), undefined, list({ k3: 120 }))).toBe(120);
  });
  test("4. a real reading while shown is taken", () => {
    expect(keepSizeWhileHidden(() => true, () => 300)(row(), undefined, list({ k3: 120 }))).toBe(300);
  });
  test("5. never measured: the estimate", () => {
    expect(keepSizeWhileHidden(() => false, () => 0)(row(), undefined, list({}))).toBe(64);
  });
});

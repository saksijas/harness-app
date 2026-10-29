/*
 * workspace Task 10: scroll positions kept per screen, so Back on a phone
 * returns to where the operator was (spec 2026-10-28-workspace-ui §5).
 *
 * Ways it can fail, written before the code:
 * 1. two screens share a position (the list and a session, or a worktree
 *    and one of its diffs);
 * 2. a stored value that is not a position (NaN, negative, junk JSON) is
 *    used;
 * 3. storage that is missing, full or throwing breaks the page;
 * 4. positions pile up without bound over a long session.
 */
import { describe, expect, test } from "vitest";
import { MAX_SCREENS, readScroll, saveScroll, scrollKey } from "./scrollMemory";

class MemoryStore {
  data = new Map<string, string>();
  getItem(k: string) {
    return this.data.get(k) ?? null;
  }
  setItem(k: string, v: string) {
    this.data.set(k, v);
  }
}

describe("scrollMemory", () => {
  test("1. each screen has its own position", () => {
    const store = new MemoryStore();
    saveScroll(scrollKey("/workspace", ""), 120, store);
    saveScroll(scrollKey("/workspace/w/t_1", ""), 40, store);
    saveScroll(scrollKey("/workspace/w/t_1", "?diff=a.py"), 900, store);
    expect(readScroll(scrollKey("/workspace", ""), store)).toBe(120);
    expect(readScroll(scrollKey("/workspace/w/t_1", ""), store)).toBe(40);
    expect(readScroll(scrollKey("/workspace/w/t_1", "?diff=a.py"), store)).toBe(900);
    expect(readScroll(scrollKey("/workspace/s/r_1", ""), store)).toBeNull();
  });
  test("2. only a real position is read back", () => {
    const store = new MemoryStore();
    store.setItem("sb.scroll", "{not json");
    expect(readScroll("/x", store)).toBeNull();
    store.setItem("sb.scroll", JSON.stringify({ "/a": -5, "/b": "12", "/c": 7.6 }));
    expect(readScroll("/a", store)).toBeNull();
    expect(readScroll("/b", store)).toBeNull();
    expect(readScroll("/c", store)).toBe(8);
  });
  test("3. storage that throws, or none, is ignored", () => {
    const broken = {
      getItem: () => {
        throw new Error("denied");
      },
      setItem: () => {
        throw new Error("full");
      },
    };
    expect(() => saveScroll("/a", 10, broken)).not.toThrow();
    expect(readScroll("/a", broken)).toBeNull();
    expect(() => saveScroll("/a", 10, null)).not.toThrow();
    expect(readScroll("/a", null)).toBeNull();
  });
  test("4. the newest screens are kept, the oldest dropped", () => {
    const store = new MemoryStore();
    for (let i = 0; i < MAX_SCREENS + 10; i++) saveScroll(`/s/${i}`, i + 1, store);
    expect(Object.keys(JSON.parse(store.getItem("sb.scroll")!))).toHaveLength(MAX_SCREENS);
    expect(readScroll("/s/0", store)).toBeNull();
    expect(readScroll(`/s/${MAX_SCREENS + 9}`, store)).toBe(MAX_SCREENS + 10);
  });
});

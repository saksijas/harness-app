// 048 Task 7 (spec §4, §8 vitest): the look resolver and its storage.
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { applyLook, readLookChoice, resolveLook, setLookChoice, watchLook } from "./look";

function mockWidth(wideNow: boolean) {
  const listeners: Array<() => void> = [];
  let matches = wideNow;
  vi.stubGlobal("matchMedia", (q: string) => ({
    get matches() {
      return q.includes("min-width: 1024px") ? matches : false;
    },
    media: q,
    addEventListener: (_: string, fn: () => void) => listeners.push(fn),
    removeEventListener: () => {},
  }));
  return (next: boolean) => {
    matches = next;
    listeners.forEach((fn) => fn());
  };
}

afterEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-look");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  setLookChoice("auto");
  localStorage.clear();
});

describe("look", () => {
  it("auto is terminal from 1024 px, hybrid below; a choice wins", () => {
    expect(resolveLook("auto", 1024)).toBe("terminal");
    expect(resolveLook("auto", 1023)).toBe("hybrid");
    expect(resolveLook("terminal", 390)).toBe("terminal");
    expect(resolveLook("hybrid", 1600)).toBe("hybrid");
  });
  it("defaults to auto and ignores junk", () => {
    expect(readLookChoice()).toBe("auto");
    localStorage.setItem("sb.look", "neon");
    expect(readLookChoice()).toBe("auto");
  });
  it("stores a choice and sets data-look; auto clears the key", () => {
    mockWidth(false);
    setLookChoice("terminal");
    expect(localStorage.getItem("sb.look")).toBe("terminal");
    expect(document.documentElement.getAttribute("data-look")).toBe("terminal");
    setLookChoice("auto");
    expect(localStorage.getItem("sb.look")).toBeNull();
    expect(document.documentElement.getAttribute("data-look")).toBe("hybrid");
  });
  it("auto follows resizes", () => {
    const resize = mockWidth(true);
    const off = watchLook();
    expect(document.documentElement.getAttribute("data-look")).toBe("terminal");
    resize(false);
    expect(document.documentElement.getAttribute("data-look")).toBe("hybrid");
    off();
  });
  it("a choice storage refuses is still read back (private window)", () => {
    mockWidth(true);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    setLookChoice("hybrid");
    expect(readLookChoice()).toBe("hybrid");
    expect(applyLook()).toBe("hybrid");
  });
  it("index.html applies the look before first paint", () => {
    const html = readFileSync("index.html", "utf8");
    expect(html).toContain('localStorage.getItem("sb.look")');
    expect(html).toContain("(min-width: 1024px)");
    expect(html).toContain('setAttribute("data-look"');
  });
});

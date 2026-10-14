import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { applyTheme, readThemeChoice, resolveTheme, setThemeChoice } from "./theme";

afterEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
});

describe("theme choice", () => {
  it("defaults to system and ignores junk", () => {
    expect(readThemeChoice()).toBe("system");
    localStorage.setItem("sb.theme", "purple");
    expect(readThemeChoice()).toBe("system");
  });
  it("light and dark are stored and set data-theme; system clears both", () => {
    setThemeChoice("light");
    expect(localStorage.getItem("sb.theme")).toBe("light");
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(resolveTheme()).toBe("light");
    setThemeChoice("dark");
    expect(resolveTheme()).toBe("dark");
    setThemeChoice("system");
    expect(localStorage.getItem("sb.theme")).toBeNull();
    expect(document.documentElement.hasAttribute("data-theme")).toBe(false);
  });
  it("a choice storage refuses is still read back (private window)", () => {
    const spy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    setThemeChoice("light");
    expect(readThemeChoice()).toBe("light");
    spy.mockRestore();
    setThemeChoice("system");
    expect(readThemeChoice()).toBe("system");
  });
  it("system resolves through prefers-color-scheme (dark when unknown)", () => {
    applyTheme("system");
    expect(resolveTheme("system")).toBe("dark");
  });
});

describe("index.html", () => {
  const html = readFileSync("index.html", "utf8");
  it("sets data-theme from sb.theme in an inline script before the app loads", () => {
    const inline = html.indexOf("sb.theme");
    expect(inline).toBeGreaterThan(-1);
    expect(inline).toBeLessThan(html.indexOf('type="module"'));
  });
  it("has a theme-color for each scheme", () => {
    expect(html).toMatch(/name="theme-color"[^>]*media="\(prefers-color-scheme: light\)"/);
    expect(html).toMatch(/name="theme-color"[^>]*media="\(prefers-color-scheme: dark\)"/);
  });
});

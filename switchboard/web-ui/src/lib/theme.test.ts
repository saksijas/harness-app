import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { THEME_COLOR, applyTheme, readThemeChoice, resolveTheme, setThemeChoice } from "./theme";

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
  // P2e final fix: the browser bar kept the system colour after a forced choice.
  it("theme-color follows the choice; system gives each scheme its own colour back", () => {
    document.head.innerHTML =
      '<meta name="theme-color" content="#f4f8fb" media="(prefers-color-scheme: light)">' +
      '<meta name="theme-color" content="#0b0b0d" media="(prefers-color-scheme: dark)">';
    const colours = () => [...document.querySelectorAll("meta[name=theme-color]")].map((m) => m.getAttribute("content"));
    setThemeChoice("light");
    expect(colours()).toEqual([THEME_COLOR.light, THEME_COLOR.light]);
    setThemeChoice("dark");
    expect(colours()).toEqual([THEME_COLOR.dark, THEME_COLOR.dark]);
    setThemeChoice("system");
    expect(colours()).toEqual([THEME_COLOR.light, THEME_COLOR.dark]);
    document.head.innerHTML = "";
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
  it("the inline script uses theme.ts's colours", () => {
    expect(html).toContain(THEME_COLOR.light);
    expect(html).toContain(THEME_COLOR.dark);
    expect(html).toMatch(/meta\[name="theme-color"\]/);
  });
  it("has a theme-color for each scheme", () => {
    expect(html).toMatch(/name="theme-color"[^>]*media="\(prefers-color-scheme: light\)"/);
    expect(html).toMatch(/name="theme-color"[^>]*media="\(prefers-color-scheme: dark\)"/);
  });
});

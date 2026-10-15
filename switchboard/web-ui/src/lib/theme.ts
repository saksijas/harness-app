import { useSyncExternalStore } from "react";

// P2e Task 1: the theme choice. `localStorage["sb.theme"]` is system | light |
// dark. It is applied as `data-theme` on <html>: "light" and "dark" force that
// theme, "system" removes the attribute so prefers-color-scheme decides. The
// inline script in index.html does the same before first paint.
export type ThemeChoice = "system" | "light" | "dark";
export type ResolvedTheme = "light" | "dark";

export const THEME_KEY = "sb.theme";
const CHANGED = "sb:theme";

/** Kept when storage refuses a write (a private window), so the choice survives leaving the page. */
let unsaved: ThemeChoice | null = null;

export function readThemeChoice(): ThemeChoice {
  if (unsaved) return unsaved;
  try {
    const v = localStorage.getItem(THEME_KEY);
    return v === "light" || v === "dark" ? v : "system";
  } catch {
    return "system";
  }
}

function systemPrefersLight(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: light)").matches;
}

export function resolveTheme(choice: ThemeChoice = readThemeChoice()): ResolvedTheme {
  if (choice === "system") return systemPrefersLight() ? "light" : "dark";
  return choice;
}

// P2e final fix: the browser bar (theme-color) follows the choice too. index.html
// has one meta per scheme; a forced theme gives both metas its colour, system
// gives each its own back. The inline script in index.html does the same.
export const THEME_COLOR: Record<ResolvedTheme, string> = { light: "#f4f8fb", dark: "#0b0b0d" };

function applyThemeColor(choice: ThemeChoice): void {
  for (const meta of document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')) {
    const own: ResolvedTheme = (meta.getAttribute("media") ?? "").includes("light") ? "light" : "dark";
    meta.content = THEME_COLOR[choice === "system" ? own : choice];
  }
}

export function applyTheme(choice: ThemeChoice = readThemeChoice()): void {
  const root = document.documentElement;
  if (choice === "system") root.removeAttribute("data-theme");
  else root.setAttribute("data-theme", choice);
  applyThemeColor(choice);
}

export function setThemeChoice(choice: ThemeChoice): void {
  unsaved = null;
  try {
    if (choice === "system") localStorage.removeItem(THEME_KEY);
    else localStorage.setItem(THEME_KEY, choice);
  } catch {
    unsaved = choice; // private window: the choice lasts until reload
  }
  applyTheme(choice);
  window.dispatchEvent(new Event(CHANGED));
}

function subscribe(onChange: () => void): () => void {
  window.addEventListener(CHANGED, onChange);
  window.addEventListener("storage", onChange);
  const mql = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: light)") : null;
  mql?.addEventListener("change", onChange);
  return () => {
    window.removeEventListener(CHANGED, onChange);
    window.removeEventListener("storage", onChange);
    mql?.removeEventListener("change", onChange);
  };
}

/** The theme actually showing, for libraries that need a name (sonner). */
export function useResolvedTheme(): ResolvedTheme {
  return useSyncExternalStore(subscribe, () => resolveTheme(), () => "dark" as const);
}

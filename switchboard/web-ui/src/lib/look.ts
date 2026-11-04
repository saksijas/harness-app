// 048 Task 7 (spec 2026-11-03-048-050 §4; decision D6): the chat look.
// `localStorage["sb.look"]` is auto | terminal | hybrid, kept on this device
// (default auto). It is applied as `data-look` on <html>: "terminal" or
// "hybrid". Auto is terminal at TERMINAL_MIN_PX and wider, hybrid below, and
// follows resizes. The inline script in index.html applies it before first
// paint, as theme.ts's does.
export type LookChoice = "auto" | "terminal" | "hybrid";
export type ResolvedLook = "terminal" | "hybrid";

export const LOOK_KEY = "sb.look";
export const TERMINAL_MIN_PX = 1024;
const WIDE = `(min-width: ${TERMINAL_MIN_PX}px)`;
const CHANGED = "sb:look";

/** Kept when storage refuses a write (a private window). */
let unsaved: LookChoice | null = null;

export function readLookChoice(): LookChoice {
  if (unsaved) return unsaved;
  try {
    const v = localStorage.getItem(LOOK_KEY);
    return v === "terminal" || v === "hybrid" ? v : "auto";
  } catch {
    return "auto";
  }
}

/** The look `choice` gives at a viewport `width` px wide. */
export function resolveLook(choice: LookChoice, width: number): ResolvedLook {
  if (choice !== "auto") return choice;
  return width >= TERMINAL_MIN_PX ? "terminal" : "hybrid";
}

function wide(): boolean {
  if (typeof window.matchMedia === "function") return window.matchMedia(WIDE).matches;
  return window.innerWidth >= TERMINAL_MIN_PX;
}

export function applyLook(choice: LookChoice = readLookChoice()): ResolvedLook {
  const look = resolveLook(choice, wide() ? TERMINAL_MIN_PX : 0);
  document.documentElement.setAttribute("data-look", look);
  return look;
}

export function setLookChoice(choice: LookChoice): void {
  unsaved = null;
  try {
    if (choice === "auto") localStorage.removeItem(LOOK_KEY);
    else localStorage.setItem(LOOK_KEY, choice);
  } catch {
    unsaved = choice; // private window: the choice lasts until reload
  }
  applyLook(choice);
  window.dispatchEvent(new Event(CHANGED));
}

/** Keep `data-look` right across resizes and other tabs; the unsubscribe. */
export function watchLook(): () => void {
  const on = () => applyLook();
  const mql = typeof window.matchMedia === "function" ? window.matchMedia(WIDE) : null;
  mql?.addEventListener("change", on);
  window.addEventListener("storage", on);
  window.addEventListener(CHANGED, on);
  on();
  return () => {
    mql?.removeEventListener("change", on);
    window.removeEventListener("storage", on);
    window.removeEventListener(CHANGED, on);
  };
}

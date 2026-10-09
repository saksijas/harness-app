import { useEffect, useRef } from "react";

/** True while the user is typing: single-key shortcuts must not fire. */
export function isTyping(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
}

type Handlers = Record<string, (event: KeyboardEvent) => void>;

// repolish Task 25: one registry. The keyboard map reads it; the global
// bindings (mod+k, ?, g then c/i/a/s) dispatch from it.
export type HotkeyScope = "global" | "inbox" | "agents" | "chat" | "question"; // repolish final fix: question
export interface Hotkey {
  keys: string;
  label: string;
  scope: HotkeyScope;
  handler: (event?: KeyboardEvent) => void;
}

const registry = new Map<symbol, Hotkey>();
const listeners = new Set<() => void>();
const changed = () => listeners.forEach((l) => l());

/** Register a binding; returns the function that removes it. */
export function registerHotkey(entry: Hotkey): () => void {
  const id = Symbol(entry.keys);
  registry.set(id, { ...entry });
  syncListener();
  changed();
  return () => {
    registry.delete(id);
    syncListener();
    changed();
  };
}

export function listHotkeys(): { keys: string; label: string; scope: HotkeyScope }[] {
  return [...registry.values()].map(({ keys, label, scope }) => ({ keys, label, scope }));
}

/** Re-render when the registry changes (the keyboard map). */
export function subscribeHotkeys(listener: () => void): () => void {
  listeners.add(listener);
  return () => void listeners.delete(listener);
}

/** Run a global binding by its keys (the phone's search button). */
export function triggerHotkey(keys: string): void {
  for (const e of registry.values()) if (e.scope === "global" && e.keys === keys) e.handler();
}

/** `mod+k` shows as ⌘K; `g c` as two chips; one key per chip. */
export function keyChips(keys: string): string[] {
  if (keys === "mod+k") return ["⌘K"];
  if (keys.includes(" ")) return keys.split(" ").flatMap(keyChips);
  return [keys.length === 1 ? keys.toUpperCase() : keys.replace("Arrow", "")];
}

let pendingG = 0;
// repolish final fix: an open modal (the New task sheet, the palette, the
// keyboard map) owns the keyboard; the page underneath gets no keys.
const MODIFIERS = new Set(["Shift", "Alt", "Control", "Meta", "CapsLock"]);
const MODAL = '[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"], [aria-modal="true"]';
const modalOpen = () => document.querySelector(MODAL) !== null;
// end repolish final fix
const dispatch = (event: KeyboardEvent) => {
  const globals = [...registry.values()].filter((e) => e.scope === "global");
  // The palette chord opens even while typing; bare k never does.
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
    const hit = globals.find((e) => e.keys === "mod+k");
    if (hit) {
      event.preventDefault();
      hit.handler();
    }
    return;
  }
  if (event.metaKey || event.ctrlKey || isTyping(event.target)) return;
  // repolish final fix: the chord resolves before any page key, and nothing
  // but the global keys runs while a modal is open (B-C1, B-I1).
  if (MODIFIERS.has(event.key)) return; // Shift for "?" does not break a chord
  const modal = modalOpen();
  if (pendingG) {
    const fresh = Date.now() - pendingG < 1200;
    pendingG = 0;
    if (fresh && !event.altKey) {
      // The key after "g" belongs to the chord, never to the page: "g a"
      // must not allow an approval, even when no "g a" is bound.
      const hit = modal ? undefined : globals.find((e) => e.keys === `g ${event.key}`);
      if (hit) {
        event.preventDefault();
        hit.handler();
      }
      return;
    }
  }
  // Page bindings (useHotkeys with `info`) run from here: the registered
  // handler is the one that runs. Alt keys are named "Alt+<key>".
  const name = event.altKey ? `Alt+${event.key}` : event.key;
  const page = modal ? [] : [...registry.values()].filter((e) => e.scope !== "global" && e.keys === name);
  if (page.length > 0 && !(event.key === "Enter" && event.target instanceof Element && event.target.closest("a, button"))) {
    event.preventDefault();
    page.forEach((e) => e.handler(event));
    return;
  }
  if (event.altKey) return;
  if (event.key === "g") {
    if (!modal) pendingG = Date.now();
    return;
  }
  // end repolish final fix
  const hit = globals.find((e) => e.keys === event.key);
  if (hit) {
    event.preventDefault();
    hit.handler();
  }
};
let attached = false;
function syncListener() {
  const want = registry.size > 0;
  if (want && !attached) window.addEventListener("keydown", dispatch);
  if (!want && attached) window.removeEventListener("keydown", dispatch);
  attached = want;
}

/** A page's bindings as the keyboard map lists them: a label per key. */
export interface HotkeyInfo {
  scope: Exclude<HotkeyScope, "global">;
  labels: Record<string, string>;
}
// end repolish Task 25

/** Single-key shortcuts (`j`, `k`, `a`, `d`, `/`, `Enter`) for this page. */
export function useHotkeys(handlers: Handlers, enabled = true, info?: HotkeyInfo /* repolish Task 25 */): void {
  const latest = useRef(handlers);
  useEffect(() => {
    latest.current = handlers;
  });
  // repolish Task 25: list this page's keys in the map while they are live
  const scope = info?.scope;
  const labels = useRef(info?.labels);
  useEffect(() => {
    labels.current = info?.labels;
  });
  useEffect(() => {
    if (!enabled || !scope || !labels.current) return;
    const offs = Object.entries(labels.current).map(([keys, label]) =>
      registerHotkey({ keys, label, scope, handler: (event) => latest.current[keys]?.(event ?? new KeyboardEvent("keydown")) }),
    );
    return () => offs.forEach((off) => off());
  }, [enabled, scope]);
  // end repolish Task 25
  useEffect(() => {
    if (!enabled || info) return; // with `info` the registry binds the keys
    const onKey = (event: KeyboardEvent) => {
      // repolish Task 16: "Alt+ArrowUp" handlers; other Alt keys stay free.
      const name = event.altKey ? `Alt+${event.key}` : event.key;
      if (event.metaKey || event.ctrlKey || (event.altKey && !latest.current[name]) || isTyping(event.target)) return;
      // end repolish Task 16
      // Enter on a focused button or link must activate it, not the shortcut.
      if (event.key === "Enter" && event.target instanceof Element && event.target.closest("a, button")) {
        return;
      }
      const handler = latest.current[name]; // repolish Task 16
      if (!handler) return;
      event.preventDefault();
      handler(event);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enabled, info]);
}

/** j/k selection over a list of `count` items; the index stays in range. */
export function step(index: number, delta: number, count: number): number {
  if (count === 0) return 0;
  return Math.min(Math.max(index + delta, 0), count - 1);
}

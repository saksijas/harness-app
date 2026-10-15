import { useCallback, useEffect, useRef } from "react";
import { toast } from "sonner";
import { plainError } from "./plainError";

// P2e Task 2 (U3): act at once, say so, and keep the way back open for 5 seconds.
// A dialog is for what cannot be undone; everything else uses this.
//
// A deferred action (one with no way back) follows one rule: it happens unless
// the person taps Undo. So it runs early, never not at all, when the page is
// hidden or closing (`pagehide`, `visibilitychange`) or its screen unmounts.
// P2e final fix: an unmount flushes only that screen's own actions (`useUndoScope`);
// leaving the page or hiding the tab still flushes them all.

export const UNDO_MS = 5000;

interface Pending {
  undo: () => void;
  /** Deferred actions only: run now. */
  flush?: (unloading: boolean) => void;
}
const pending: Pending[] = [];
let listening = false;

function typing(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName);
}

function onKey(event: KeyboardEvent) {
  if (event.key.toLowerCase() !== "z" || event.shiftKey || !(event.metaKey || event.ctrlKey)) return;
  if (typing(event.target)) return; // a text field keeps its own undo
  if (document.querySelector('[role="alertdialog"], [role="dialog"]')) return; // a dialog is asking something else
  const latest = pending[pending.length - 1];
  if (!latest) return;
  event.preventDefault();
  latest.undo();
}

/** Run every deferred action that is still waiting out its window. */
export function flushPendingUndo(unloading = true) {
  for (const entry of [...pending]) entry.flush?.(unloading);
}

// A hidden tab usually survives, so a failure there is told on return.
function onHide() {
  if (document.visibilityState === "hidden") flushPendingUndo(false);
}

function onPageHide() {
  flushPendingUndo(true);
}

function track(entry: Pending) {
  pending.push(entry);
  if (!listening) {
    window.addEventListener("keydown", onKey);
    window.addEventListener("pagehide", onPageHide);
    document.addEventListener("visibilitychange", onHide);
    listening = true;
  }
}

function untrack(entry: Pending) {
  const at = pending.indexOf(entry);
  if (at >= 0) pending.splice(at, 1);
  if (pending.length === 0 && listening) {
    window.removeEventListener("keydown", onKey);
    window.removeEventListener("pagehide", onPageHide);
    document.removeEventListener("visibilitychange", onHide);
    listening = false;
  }
}

export interface UndoOptions {
  /** For an action with no way back (closing a task): `apply` waits until the
   * 5 seconds end, and Undo simply stops it from ever running. */
  deferred?: boolean;
  /** A success toast once a deferred action has really happened. */
  doneLabel?: string;
}

/** One action's way to run it now, for the screen that started it. */
export interface UndoHandle {
  /** A deferred action that is still waiting runs now; anything else does nothing. */
  flush: (unloading?: boolean) => void;
}

/**
 * The screen's own pending actions: `own(handle)` keeps one, and unmounting runs
 * every kept one that is still waiting, and nobody else's.
 */
export function useUndoScope(): (handle: UndoHandle) => UndoHandle {
  const handles = useRef(new Set<UndoHandle>());
  useEffect(() => {
    const mine = handles.current;
    return () => {
      for (const handle of [...mine]) handle.flush(false);
      mine.clear();
    };
  }, []);
  return useCallback((handle: UndoHandle) => {
    handles.current.add(handle);
    return handle;
  }, []);
}

/**
 * Run `apply` and show a 5-second toast with an Undo button (also Cmd or Ctrl+Z).
 * Undo runs `revert` once. `apply(flushing)` may return a promise; `flushing` is
 * true when the page is going away, so it should send with `keepalive`. A failure
 * becomes an error toast.
 */
export function withUndo(
  label: string,
  apply: (flushing: boolean) => unknown,
  revert: () => unknown,
  options: UndoOptions = {},
): UndoHandle {
  let settled = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const run = (flushing: boolean, unloading = false) => {
    const failed = (error: unknown) => {
      if (!unloading) toast.error(plainError(error));
      else console.warn("undo: the early send failed", error);
    };
    // Called synchronously: while a page is closing, a later microtask may not get to send.
    let result: unknown;
    try {
      result = apply(flushing);
    } catch (error) {
      failed(error);
      return;
    }
    void Promise.resolve(result)
      .then(() => {
        if (options.deferred && options.doneLabel && !unloading) toast.success(options.doneLabel);
      })
      .catch(failed);
  };
  const entry: Pending = {
    undo: () => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      untrack(entry);
      toast.dismiss(id);
      void revert();
    },
  };
  if (options.deferred) {
    entry.flush = (unloading) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      untrack(entry);
      toast.dismiss(id);
      run(true, unloading);
    };
  }
  const expire = () => {
    if (settled) return;
    settled = true;
    untrack(entry);
    if (options.deferred) run(false);
  };
  if (!options.deferred) run(false);
  track(entry);
  timer = setTimeout(expire, UNDO_MS);
  const id = toast.success(label, {
    description: "Undo, or press Cmd+Z",
    duration: UNDO_MS,
    action: { label: "Undo", onClick: entry.undo },
  });
  return { flush: (unloading = false) => entry.flush?.(unloading) };
}

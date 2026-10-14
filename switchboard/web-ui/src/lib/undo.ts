import { toast } from "sonner";

// P2e Task 2 (U3): act at once, say so, and keep the way back open for 5 seconds.
// A dialog is for what cannot be undone; everything else uses this.

export const UNDO_MS = 5000;

interface Pending {
  undo: () => void;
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
  const latest = pending[pending.length - 1];
  if (!latest) return;
  event.preventDefault();
  latest.undo();
}

function track(entry: Pending) {
  pending.push(entry);
  if (!listening) {
    window.addEventListener("keydown", onKey);
    listening = true;
  }
}

function untrack(entry: Pending) {
  const at = pending.indexOf(entry);
  if (at >= 0) pending.splice(at, 1);
  if (pending.length === 0 && listening) {
    window.removeEventListener("keydown", onKey);
    listening = false;
  }
}

export interface UndoOptions {
  /** For an action with no way back (closing a task): `apply` waits until the
   * 5 seconds end, and Undo simply stops it from ever running. */
  deferred?: boolean;
}

/**
 * Run `apply` and show a 5-second toast with an Undo button (also Cmd or Ctrl+Z).
 * Undo runs `revert` once. `apply` may return a promise; a failure is the caller's.
 */
export function withUndo(
  label: string,
  apply: () => unknown,
  revert: () => unknown,
  options: UndoOptions = {},
): void {
  let settled = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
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
  const expire = () => {
    if (settled) return;
    settled = true;
    untrack(entry);
    if (options.deferred) void apply();
  };
  if (!options.deferred) void apply();
  track(entry);
  timer = setTimeout(expire, UNDO_MS);
  const id = toast.success(label, {
    description: "Undo, or press Cmd+Z",
    duration: UNDO_MS,
    action: { label: "Undo", onClick: entry.undo },
  });
}

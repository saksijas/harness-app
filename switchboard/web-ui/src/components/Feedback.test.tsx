// P2e Task 2: the shared feedback components, written before them.
// Ways they can fail, written first:
// 1. an error notice is announced politely (or an info notice assertively), so a screen reader
//    misses a failure or is interrupted by a hint;
// 2. a long error fills the phone: no clamp, or a clamp with no way to read the rest;
// 3. a dismissed notice comes back on the next render, or a NEW message stays hidden by an old dismissal;
// 4. Retry is missing, or calls the wrong thing;
// 5. the undo toast stays forever, applies twice, or Undo leaves the action applied;
// 6. the confirm dialog lets Tab escape to the page, ignores Escape, or runs the action on Cancel.
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { readFileSync } from "node:fs";
import { ApiError, closeTaskPath } from "../api/client";
import { stopWatchPath } from "../lib/stopWatch";
import { flushPendingUndo, withUndo } from "../lib/undo";
import { ConfirmDialog } from "./ConfirmDialog";
import { EmptyState } from "./EmptyState";
import { ErrorNotice, Notice, resetNoticeMemory } from "./Notice";
import { CardSkeleton, ListSkeleton, Skeleton } from "./Skeleton";

afterEach(() => {
  resetNoticeMemory();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

test("tone sets the role: error and warning interrupt, info and success wait", () => {
  render(
    <>
      <Notice tone="error">bad</Notice>
      <Notice tone="warning">careful</Notice>
      <Notice tone="info">fyi</Notice>
      <Notice tone="success">done</Notice>
    </>,
  );
  expect(screen.getAllByRole("alert").map((n) => n.textContent)).toEqual([
    expect.stringContaining("bad"),
    expect.stringContaining("careful"),
  ]);
  expect(screen.getAllByRole("status").map((n) => n.textContent)).toEqual([
    expect.stringContaining("fyi"),
    expect.stringContaining("done"),
  ]);
  expect(screen.getByText("bad").closest("[data-tone]")).toHaveAttribute("data-tone", "error");
});

test("a title, a body and an action render; Retry calls onRetry", async () => {
  const onRetry = vi.fn();
  render(
    <Notice tone="error" title="Could not load" onRetry={onRetry} action={<a href="/x">Open settings</a>}>
      The server did not answer.
    </Notice>,
  );
  expect(screen.getByText("Could not load")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open settings" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(onRetry).toHaveBeenCalledTimes(1);
});

test("long text is clamped with a 'more' button that opens it", async () => {
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(120);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(60);
  render(<Notice tone="warning">{"word ".repeat(200)}</Notice>);
  const more = screen.getByRole("button", { name: "more" });
  expect(more).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(more);
  expect(screen.getByRole("button", { name: "less" })).toHaveAttribute("aria-expanded", "true");
});

test("short text has no 'more' button", () => {
  render(<Notice tone="info">short</Notice>);
  expect(screen.queryByRole("button", { name: "more" })).toBeNull();
});

test("a dismissal is remembered per key for the session; another key still shows", async () => {
  const { unmount } = render(<Notice tone="info" dismissKey="a">hello</Notice>);
  await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  expect(screen.queryByText("hello")).toBeNull();
  unmount();
  render(
    <>
      <Notice tone="info" dismissKey="a">hello</Notice>
      <Notice tone="info" dismissKey="b">other</Notice>
    </>,
  );
  expect(screen.queryByText("hello")).toBeNull();
  expect(screen.getByText("other")).toBeInTheDocument();
});

test("a notice without a dismissKey cannot be dismissed", () => {
  render(<Notice tone="error">bad</Notice>);
  expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull();
});

test("ErrorNotice: plain words for a network failure, the server's text otherwise, a refusal's reason and fix", () => {
  const { rerender } = render(<ErrorNotice error={new TypeError("Failed to fetch")} />);
  expect(screen.getByRole("alert")).toHaveTextContent(/could not reach switchboard/i);
  rerender(<ErrorNotice error={new ApiError(409, "Task is already closed.")} />);
  expect(screen.getByRole("alert")).toHaveTextContent("Task is already closed.");
  rerender(<ErrorNotice error={new ApiError(409, { reason: "No capacity", fix: "Wait for a slot" })} />);
  expect(screen.getByRole("alert")).toHaveTextContent("No capacity");
  expect(screen.getByRole("alert")).toHaveTextContent("Fix: Wait for a slot");
});

test("EmptyState: a title, a sentence and one action, in two sizes", () => {
  const { rerender } = render(
    <EmptyState size="page" title="Nothing here" body="Start a task." action={<button type="button">New task</button>} />,
  );
  expect(screen.getByRole("heading", { name: "Nothing here" })).toBeInTheDocument();
  expect(screen.getByText("Start a task.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "New task" })).toBeInTheDocument();
  expect(document.querySelector("[data-size='page']")).not.toBeNull();
  rerender(<EmptyState size="compact" title="No runs yet" body="They start after approval." />);
  expect(document.querySelector("[data-size='compact']")).not.toBeNull();
});

test("skeletons are busy regions with a hidden label, not text on screen", () => {
  render(
    <>
      <Skeleton />
      <ListSkeleton rows={4} />
      <CardSkeleton />
    </>,
  );
  const busy = screen.getAllByRole("status", { name: "Loading" });
  expect(busy).toHaveLength(3);
  for (const b of busy) expect(b).toHaveAttribute("aria-busy", "true");
  expect(document.querySelectorAll("[data-skeleton-row]")).toHaveLength(4);
});

test("ConfirmDialog names the consequence, traps Tab, closes on Escape, and runs only on the verb", async () => {
  const onConfirm = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <>
      <button type="button">outside</button>
      <ConfirmDialog
        open
        onOpenChange={onOpenChange}
        title="Cancel delivery?"
        consequence="The task is cancelled and nothing is built."
        confirmLabel="Cancel delivery"
        onConfirm={onConfirm}
      />
    </>,
  );
  const dialog = screen.getByRole("alertdialog");
  expect(dialog).toHaveTextContent("The task is cancelled and nothing is built.");
  const verb = screen.getByRole("button", { name: "Cancel delivery" });
  const keep = screen.getByRole("button", { name: "Keep it" });
  // focus starts on the safe choice and stays inside the dialog
  expect(keep).toHaveFocus();
  await userEvent.tab();
  expect(verb).toHaveFocus();
  await userEvent.tab();
  expect(dialog.contains(document.activeElement)).toBe(true);
  expect(document.activeElement).not.toBe(screen.getByText("outside"));
  await userEvent.keyboard("{Escape}");
  expect(onOpenChange).toHaveBeenCalledWith(false);
  expect(onConfirm).not.toHaveBeenCalled();
  await userEvent.click(verb);
  expect(onConfirm).toHaveBeenCalledTimes(1);
});

beforeEach(() => {
  toast.dismiss();
});

test("withUndo: shows an Undo toast for 5 s, applies once, and Undo reverts", async () => {
  vi.useFakeTimers();
  const apply = vi.fn();
  const revert = vi.fn();
  const spy = vi.spyOn(toast, "success").mockReturnValue("t1");
  await act(async () => {
    withUndo("Marked done", apply, revert);
  });
  expect(apply).toHaveBeenCalledTimes(1);
  const opts = spy.mock.calls[0]?.[1] as unknown as { duration: number; action: { label: string; onClick: () => void } };
  expect(spy.mock.calls[0]?.[0]).toMatch(/Marked done/);
  expect(opts.duration).toBe(5000);
  expect(opts.action.label).toBe("Undo");
  await act(async () => {
    opts.action.onClick();
  });
  expect(revert).toHaveBeenCalledTimes(1);
  await act(async () => {
    opts.action.onClick();
  });
  expect(revert).toHaveBeenCalledTimes(1); // a second Undo does nothing
  expect(apply).toHaveBeenCalledTimes(1);
});

test("withUndo: Cmd+Z within the window undoes the latest action", async () => {
  const revert = vi.fn();
  vi.spyOn(toast, "success").mockReturnValue("t1");
  await act(async () => {
    withUndo("Stopped watching", vi.fn(), revert);
  });
  await act(async () => {
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "z", metaKey: true }));
  });
  expect(revert).toHaveBeenCalledTimes(1);
});

test("withUndo deferred: nothing is applied until the 5 s window ends, and Undo cancels it", async () => {
  vi.useFakeTimers();
  const apply = vi.fn();
  const revert = vi.fn();
  const spy = vi.spyOn(toast, "success").mockReturnValue("t1");
  withUndo("Closing as done", apply, revert, { deferred: true });
  expect(apply).not.toHaveBeenCalled();
  await act(async () => {
    vi.advanceTimersByTime(4900);
  });
  expect(apply).not.toHaveBeenCalled();
  await act(async () => {
    vi.advanceTimersByTime(200);
  });
  expect(apply).toHaveBeenCalledTimes(1);
  expect(revert).not.toHaveBeenCalled();

  // and an undone one never applies
  const apply2 = vi.fn();
  withUndo("Closing as done", apply2, vi.fn(), { deferred: true });
  const opts = spy.mock.calls[1]?.[1] as unknown as { action: { onClick: () => void } };
  opts.action.onClick();
  await act(async () => {
    vi.advanceTimersByTime(6000);
  });
  expect(apply2).not.toHaveBeenCalled();
});

// P2e Task 2 fix round 1: a deferred action happens unless Undo is tapped.
test("withUndo deferred: pagehide, a hidden tab and flushPendingUndo each run it now, once", async () => {
  vi.spyOn(toast, "success").mockReturnValue("t1");
  const a = vi.fn();
  withUndo("one", a, vi.fn(), { deferred: true });
  await act(async () => {
    window.dispatchEvent(new Event("pagehide"));
  });
  expect(a).toHaveBeenCalledWith(true); // flushing: the caller sends with keepalive
  expect(a).toHaveBeenCalledTimes(1);

  const b = vi.fn();
  withUndo("two", b, vi.fn(), { deferred: true });
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(b).toHaveBeenCalledWith(true);

  const c = vi.fn();
  withUndo("three", c, vi.fn(), { deferred: true });
  await act(async () => {
    flushPendingUndo();
    flushPendingUndo();
  });
  expect(c).toHaveBeenCalledTimes(1);
});

test("withUndo deferred: an undone action is not flushed", async () => {
  const spy = vi.spyOn(toast, "success").mockReturnValue("t1");
  const apply = vi.fn();
  withUndo("x", apply, vi.fn(), { deferred: true });
  (spy.mock.calls[0]?.[1] as unknown as { action: { onClick: () => void } }).action.onClick();
  await act(async () => {
    flushPendingUndo();
  });
  expect(apply).not.toHaveBeenCalled();
});

test("withUndo: a failed action is an error toast; a deferred success says it is done", async () => {
  vi.useFakeTimers();
  vi.spyOn(toast, "success").mockReturnValue("t1");
  const err = vi.spyOn(toast, "error").mockReturnValue("t2");
  withUndo("x", () => Promise.reject(new ApiError(409, "Task is already closed.")), vi.fn(), { deferred: true });
  await act(async () => {
    vi.advanceTimersByTime(5100);
  });
  expect(err).toHaveBeenCalledWith("Task is already closed.");
  const ok = vi.spyOn(toast, "success");
  withUndo("y", () => Promise.resolve(), vi.fn(), { deferred: true, doneLabel: "Task marked done" });
  await act(async () => {
    vi.advanceTimersByTime(5100);
  });
  expect(ok).toHaveBeenCalledWith("Task marked done");
});

test("Cmd+Z does nothing while a dialog is open", async () => {
  const revert = vi.fn();
  vi.spyOn(toast, "success").mockReturnValue("t1");
  withUndo("x", vi.fn(), revert);
  render(<ConfirmDialog open onOpenChange={() => {}} title="t" consequence="c" confirmLabel="Go" onConfirm={() => {}} />);
  await act(async () => {
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "z", metaKey: true }));
  });
  expect(revert).not.toHaveBeenCalled();
});

test("withUndo: a flush failure is an error toast unless the page is unloading", async () => {
  vi.spyOn(toast, "success").mockReturnValue("t1");
  const err = vi.spyOn(toast, "error").mockReturnValue("t2");
  withUndo("a", () => Promise.reject(new ApiError(409, "Nope.")), vi.fn(), { deferred: true });
  await act(async () => {
    flushPendingUndo(false);
  });
  expect(err).toHaveBeenCalledWith("Nope.");
  err.mockClear();
  withUndo("b", () => Promise.reject(new ApiError(409, "Nope.")), vi.fn(), { deferred: true });
  await act(async () => {
    flushPendingUndo(true);
  });
  expect(err).not.toHaveBeenCalled();
});

test("the hand-built keepalive close path matches the generated schema", () => {
  const schema = readFileSync(`${process.cwd()}/src/api/schema.d.ts`, "utf8");
  expect(schema).toContain(`"${closeTaskPath("{task_id}")}": {`);
});

test("the hand-built keepalive stop-watch path matches the generated schema", () => {
  const schema = readFileSync(`${process.cwd()}/src/api/schema.d.ts`, "utf8");
  expect(schema).toContain(`"${stopWatchPath("{watch_id}")}": {`);
});

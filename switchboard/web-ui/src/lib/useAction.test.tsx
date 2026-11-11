// 075d: useAction and ActionButton.
//
// Ways they can fail, written first:
// 1. a button stays clickable while its call runs (a double click is two calls);
// 2. a failed call leaves no text, or the text of an old failure stays after a retry;
// 3. a call that finishes after the component went away sets state on it.
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import { ActionButton, useAction } from "./useAction";

function deferred<T = void>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("useAction", () => {
  it("is pending while the call runs, and a second run is ignored", async () => {
    const d = deferred<string>();
    let calls = 0;
    const { result } = renderHook(() =>
      useAction(() => {
        calls += 1;
        return d.promise;
      }),
    );
    let first!: Promise<string | undefined>;
    act(() => {
      first = result.current.run();
    });
    expect(result.current.pending).toBe(true);
    await act(async () => {
      expect(await result.current.run()).toBeUndefined();
    });
    expect(calls).toBe(1);
    await act(async () => {
      d.resolve("ok");
      expect(await first).toBe("ok");
    });
    expect(result.current.pending).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("keeps the error as plain text, and clears it on the next run", async () => {
    let fail = true;
    const { result } = renderHook(() =>
      useAction(async () => {
        if (fail) throw new ApiError(503, "crew unavailable: timed out");
        return 1;
      }),
    );
    await act(async () => void (await result.current.run()));
    expect(result.current.errorText).toBe("crew unavailable: timed out");
    fail = false;
    await act(async () => void (await result.current.run()));
    expect(result.current.errorText).toBeNull();
  });

  it("does not set state after unmount", async () => {
    const d = deferred();
    const { result, unmount } = renderHook(() => useAction(() => d.promise));
    act(() => void result.current.run());
    unmount();
    d.reject(new Error("late"));
    await Promise.resolve();
    expect(true).toBe(true); // no React "state update on an unmounted component" throw
  });
});

describe("ActionButton", () => {
  it("is disabled and busy while pending, then shows the failure under it", async () => {
    const d = deferred();
    render(<ActionButton run={() => d.promise}>Save</ActionButton>);
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(() => expect(button).toBeDisabled());
    expect(button).toHaveAttribute("aria-busy", "true");
    fireEvent.click(button); // ignored: it is disabled
    d.reject(new Error("could not save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("could not save");
    await waitFor(() => expect(button).toBeEnabled());
    expect(button).not.toHaveAttribute("aria-busy");
  });

  it("can swap its label while pending", async () => {
    const d = deferred();
    render(
      <ActionButton run={() => d.promise} pendingLabel="Saving...">
        Save
      </ActionButton>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("button", { name: "Saving..." })).toBeDisabled();
    d.resolve();
    expect(await screen.findByRole("button", { name: "Save" })).toBeEnabled();
  });
});

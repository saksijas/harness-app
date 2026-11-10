// 075 Task 2: the reload bar. How it could fail, written first: it shows for
// the build that is already running; it never shows because the read is
// cached; a failed or odd read shows it (or throws); a dev page polls a file
// that does not exist; it never checks again after the tab comes back;
// Reload does nothing.
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NewerBuildBar, VERSION_URL } from "./newerBuild";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function serve(answer: () => Response | Promise<Response>) {
  const calls: RequestInit[] = [];
  vi.stubGlobal("fetch", (url: string, init: RequestInit) => {
    expect(url).toBe(VERSION_URL);
    calls.push(init);
    return Promise.resolve(answer());
  });
  return calls;
}

const build = (id: unknown) => new Response(JSON.stringify({ build: id }), { status: 200 });
const settle = () => act(async () => {});

describe("NewerBuildBar (075 Task 2)", () => {
  it("shows nothing while the served build is this one", async () => {
    const calls = serve(() => build("b1"));
    render(<NewerBuildBar current="b1" />);
    await settle();
    expect(calls).toHaveLength(1);
    expect(calls[0]?.cache).toBe("no-store");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows the bar with Reload once a newer build is served", async () => {
    serve(() => build("b2"));
    const reload = vi.fn();
    render(<NewerBuildBar current="b1" reload={reload} />);
    await settle();
    const bar = screen.getByRole("status");
    expect(bar).toHaveTextContent("A newer version of Switchboard is ready.");
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalledOnce();
  });

  it.each([
    ["a failed read", () => new Response("nope", { status: 404 })],
    ["a body without an id", () => build(42)],
    ["a network error", () => Promise.reject(new TypeError("offline"))],
  ])("shows nothing on %s", async (_name, answer) => {
    serve(answer);
    render(<NewerBuildBar current="b1" />);
    await settle();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("never reads on a dev page", async () => {
    const calls = serve(() => build("b2"));
    render(<NewerBuildBar current="dev" />);
    await settle();
    expect(calls).toHaveLength(0);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("checks again every 5 minutes and when the tab is shown again", async () => {
    vi.useFakeTimers();
    let served = "b1";
    const calls = serve(() => build(served));
    render(<NewerBuildBar current="b1" />);
    await settle();
    expect(calls).toHaveLength(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5 * 60_000);
    });
    expect(calls).toHaveLength(2);
    expect(screen.queryByRole("status")).toBeNull();
    served = "b2";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(calls).toHaveLength(3);
    expect(screen.getByRole("status")).toHaveTextContent("newer version");
  });
});

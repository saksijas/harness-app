// 075 Task 2: the reload bar. How it could fail, written first: it shows for
// the build that is already running; it never shows because the read is
// cached; a failed or odd read shows it (or throws); a dev page polls a file
// that does not exist; it never checks again after the tab comes back;
// Reload does nothing.
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NewerBuildBar, VERSION_URL, reloadToNewBuild } from "./newerBuild";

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
    // 075 Task 2 fix: the wait for the new worker shows, and a second tap does nothing
    const busy = screen.getByRole("button", { name: "Reloading…" });
    expect(busy).toBeDisabled();
    fireEvent.click(busy);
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

// 075 Task 2 fix: the first Reload must load the new build. The installed
// service worker answers the navigation from its precache, so a reload while
// the new worker is still installing loads the old shell. Failure modes:
// Reload before the new worker took over; no reload at all when no update is
// found, the update check fails or controllerchange never comes; a page with
// no service worker cannot reload.
describe("reloadToNewBuild (075 Task 2 fix)", () => {
  type Listener = () => void;
  function container(opts: { finds?: "installing" | "waiting" | null; fails?: boolean; controlled?: boolean }) {
    const listeners: Listener[] = [];
    const posted: unknown[] = [];
    const worker = { postMessage: (m: unknown) => posted.push(m) };
    const reg = {
      installing: null as typeof worker | null,
      waiting: null as typeof worker | null,
      update: vi.fn(async () => {
        if (opts.fails) throw new Error("offline");
        if (opts.finds) reg[opts.finds] = worker;
      }),
    };
    const sw = {
      controller: opts.controlled === false ? null : {},
      getRegistration: vi.fn(async () => reg),
      addEventListener: (type: string, l: Listener) => type === "controllerchange" && listeners.push(l),
      removeEventListener: () => {},
    };
    return { sw: sw as unknown as ServiceWorkerContainer, reg, posted, take: () => listeners.forEach((l) => l()) };
  }

  it("waits for the new worker to take over, then reloads once", async () => {
    const c = container({ finds: "installing" });
    const reload = vi.fn();
    const done = reloadToNewBuild({ sw: c.sw, reload, timeoutMs: 60_000 });
    await vi.waitFor(() => expect(c.reg.update).toHaveBeenCalledOnce());
    await act(async () => {});
    expect(reload).not.toHaveBeenCalled(); // not before the takeover
    expect(c.posted).toEqual([{ type: "SKIP_WAITING" }]);
    c.take();
    await done;
    expect(reload).toHaveBeenCalledOnce();
  });

  it("tells a waiting worker to skip waiting", async () => {
    const c = container({ finds: "waiting" });
    const reload = vi.fn();
    const done = reloadToNewBuild({ sw: c.sw, reload, timeoutMs: 60_000 });
    await vi.waitFor(() => expect(c.posted).toEqual([{ type: "SKIP_WAITING" }]));
    c.take();
    await done;
    expect(reload).toHaveBeenCalledOnce();
  });

  it.each([
    ["no newer worker is found", { finds: null }],
    ["the update check fails", { fails: true }],
    ["the page has no controller", { controlled: false }],
  ])("reloads at once when %s", async (_name, opts) => {
    const c = container(opts);
    const reload = vi.fn();
    await reloadToNewBuild({ sw: c.sw, reload, timeoutMs: 60_000 });
    expect(reload).toHaveBeenCalledOnce();
  });

  it("reloads after the timeout when the takeover never comes", async () => {
    vi.useFakeTimers();
    const c = container({ finds: "installing" });
    const reload = vi.fn();
    const done = reloadToNewBuild({ sw: c.sw, reload, timeoutMs: 5000 });
    await vi.advanceTimersByTimeAsync(4999);
    expect(reload).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    await done;
    expect(reload).toHaveBeenCalledOnce();
  });

  it("reloads when there is no service worker at all", async () => {
    const reload = vi.fn();
    await reloadToNewBuild({ sw: undefined, reload });
    expect(reload).toHaveBeenCalledOnce();
  });
});

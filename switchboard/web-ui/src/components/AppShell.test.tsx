import { act, screen, waitFor } from "@testing-library/react"; // final fix: act
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { latestSource, mockMatchMedia, renderApp } from "../test/utils"; // final fix: latestSource

afterEach(() => vi.unstubAllGlobals());

describe("AppShell (repolish Task 4)", () => {
  it("phone: four tabs, Chat first, no Questions/Personas/New task", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const links = Array.from(nav.querySelectorAll("a")).map((a) => a.textContent?.replace(/\d+$/, "").trim());
    expect(links).toEqual(["Chat", "Inbox", "Agents", "Settings"]);
    expect(document.querySelector(".tabbar")).not.toBeNull();
  });
  it("desktop: the same four places in a rail, no tab bar", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    await screen.findByRole("navigation", { name: "Main" });
    expect(document.querySelector(".nav-rail nav")).not.toBeNull();
    expect(document.querySelector(".tabbar")).toBeNull();
  });
  it.each([
    ["/chat", "/"],
    ["/questions", "/inbox"],
    ["/personas", "/settings/agents"],
  ])("redirects %s to %s", async (from, to) => {
    const { router } = renderApp(<App />, { route: from });
    await screen.findByRole("navigation", { name: "Main" });
    expect(router.location.pathname).toBe(to);
  });
  it("a redirect keeps the query string", async () => {
    const { router } = renderApp(<App />, { route: "/questions?filter=x" });
    await screen.findByRole("navigation", { name: "Main" });
    expect(router.location.pathname).toBe("/inbox");
    expect(router.location.search).toBe("?filter=x");
  });
  it("keeps Agents active on a run page", async () => {
    renderApp(<App />, { route: "/runs/r_1" });
    const agents = await screen.findByRole("link", { name: /Agents/ });
    expect(agents).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: /Inbox/ })).not.toHaveAttribute("aria-current");
  });
  it("keeps Inbox active on a question page", async () => {
    renderApp(<App />, { route: "/questions/q_1" });
    expect(await screen.findByRole("link", { name: /Inbox/ })).toHaveAttribute("aria-current", "page");
  });
  // repolish Task 15: the badge and the tab title read `needs_you` (R5), not
  // `pending_questions` (which counts snoozed and routine questions too).
  it("shows the Inbox count", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 5, needs_you: 3 } });
    const inbox = await screen.findByRole("link", { name: /Inbox/ });
    await waitFor(() => expect(inbox.querySelector(".count")).toHaveTextContent("3"));
    await waitFor(() => expect(document.title).toBe("(3) Switchboard"));
  });
  it("hides a zero badge", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 2, needs_you: 0 } });
    const inbox = await screen.findByRole("link", { name: /Inbox/ });
    await waitFor(() => expect(document.title).toBe("Switchboard"));
    expect(inbox.querySelector(".count")).toBeNull();
  });
  // end repolish Task 15
});

// repolish final fix (T4): "Reconnecting…" is not the first load's copy.
// Failure modes: the banner shows on every page load while the stream first
// connects; or it never shows after a live stream drops; or a first connect
// that hangs never says so.
describe("connection banner (repolish final fix)", () => {
  it("is quiet during the first connect, and shows once a live stream drops", async () => {
    renderApp(<App />, { route: "/" });
    await screen.findByRole("navigation", { name: "Main" });
    expect(screen.queryByText("Reconnecting…")).toBeNull();
    act(() => latestSource().open());
    expect(screen.queryByText("Reconnecting…")).toBeNull();
    act(() => latestSource().fail(false));
    expect(await screen.findByText("Reconnecting…")).toBeInTheDocument();
  });
  it("shows when the first connect takes more than 3 seconds", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderApp(<App />, { route: "/" });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      expect(screen.queryByText("Reconnecting…")).toBeNull();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Reconnecting…")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
// end repolish final fix

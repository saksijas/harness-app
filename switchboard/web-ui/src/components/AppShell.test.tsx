import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { mockMatchMedia, renderApp } from "../test/utils";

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
    expect(document.querySelector(".rail nav")).not.toBeNull();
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

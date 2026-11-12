// 083 T3: the gallery renders every primitive in every state, at its own route,
// and the navigation does not link to it.
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { renderApp } from "../test/utils";

describe("/_dev/gallery", () => {
  it("renders every primitive in every state", async () => {
    renderApp(<App />, { route: "/_dev/gallery" });
    const g = await screen.findByTestId("gallery");
    // Badge: all six tones
    const badges = g.querySelectorAll(".ui-badge");
    for (const tone of ["neutral", "working", "attention", "success", "danger", "info"])
      expect(g.querySelector(`.ui-badge[data-tone="${tone}"]`), tone).not.toBeNull();
    expect(badges.length).toBeGreaterThanOrEqual(6);
    // StatCard and Tile in every tone
    for (const tone of ["working", "attention", "success", "danger", "info"]) {
      expect(g.querySelector(`.ui-stat[data-tone="${tone}"]`), tone).not.toBeNull();
      expect(g.querySelector(`.ui-tile:not(.ui-stat)[data-tone="${tone}"]`), tone).not.toBeNull();
    }
    // Tile: div, link and button
    expect(g.querySelector("div.ui-tile")).not.toBeNull();
    expect(g.querySelector("a.ui-tile")).not.toBeNull();
    expect(g.querySelector("button.ui-tile")).not.toBeNull();
    // Board min 1, 2, 4
    for (const m of ["1", "2", "4"]) expect(g.querySelector(`.ui-board[data-min="${m}"]`), m).not.toBeNull();
    // Button: four variants, each idle, disabled and loading
    for (const v of ["primary", "secondary", "ghost", "danger"]) {
      const bs = g.querySelectorAll(`.ui-btn[data-variant="${v}"]`);
      expect(bs.length, v).toBeGreaterThanOrEqual(3);
      expect(g.querySelector(`.ui-btn[data-variant="${v}"][aria-busy="true"]`), v).not.toBeNull();
      expect(g.querySelector(`.ui-btn[data-variant="${v}"]:disabled`), v).not.toBeNull();
    }
    // Row, Stepper (done/current/blocked/todo), EmptyState (both sizes), StaleBanner
    expect(g.querySelectorAll(".ui-row").length).toBeGreaterThanOrEqual(5);
    for (const s of ["done", "current", "blocked", "todo"]) expect(g.querySelector(`.ui-step[data-state="${s}"]`), s).not.toBeNull();
    expect(g.querySelector('.empty-state[data-size="compact"]')).not.toBeNull();
    expect(g.querySelector('.empty-state[data-size="page"]')).not.toBeNull();
    expect(g.querySelector(".ui-stale[role=status]")).not.toBeNull();
    expect(g).toHaveTextContent("stale · reconnecting");
    // existing: inputs, .card, StatusPill (12 statuses), DecisionCard
    expect(g.querySelectorAll("input, select, textarea").length).toBeGreaterThanOrEqual(5);
    expect(g.querySelector(".card")).not.toBeNull();
    expect(g.querySelectorAll(".status-pill").length).toBeGreaterThanOrEqual(12);
    expect(screen.getByRole("heading", { name: "Builder has a question" })).toBeInTheDocument();
  });
  it("is not linked from the navigation", async () => {
    renderApp(<App />, { route: "/" });
    await screen.findAllByRole("navigation");
    expect(document.querySelector('a[href*="_dev"]')).toBeNull();
  });
});

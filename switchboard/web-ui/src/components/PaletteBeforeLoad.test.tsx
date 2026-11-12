/*
 * 083 T8 fix round 1: the palette chunk loads lazily, but ⌘K and the phone's
 * Search must work from the first paint.
 *
 * Ways it can fail, written first:
 * 1. Search (or ⌘K) pressed before the chunk resolves finds no handler and does nothing;
 * 2. the press is remembered but the palette opens closed once the chunk lands;
 * 3. the palette opens, but closing it leaves it open on the next render;
 * 4. ⌘K is missing from the keyboard map until the chunk loads.
 */
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { listHotkeys } from "../lib/hotkeys";
import { mockMatchMedia, renderApp } from "../test/utils";

// the chunk stays pending until the test lets it go
const gate = vi.hoisted(() => {
  let release = () => {};
  const done = new Promise<void>((r) => (release = r));
  return { done, release: () => release() };
});
vi.mock("./CommandPalette", async (importOriginal) => {
  await gate.done;
  return importOriginal();
});

afterEach(() => vi.unstubAllGlobals());
beforeAll(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };
  Element.prototype.scrollIntoView ??= () => {};
});

describe("the palette before its chunk loads", () => {
  it("Search pressed before the chunk resolves opens the palette once it lands; Escape closes it", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/tasks" });
    expect(listHotkeys().some((h) => h.keys === "mod+k" && h.scope === "global")).toBe(true);
    await user.click(await screen.findByRole("button", { name: "Search" }));
    expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull();
    gate.release();
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull());
    await user.keyboard("{Control>}k{/Control}");
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
  });
});

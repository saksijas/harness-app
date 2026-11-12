/*
 * 083 fix wave (I2): a lazy piece outside the route boundary whose chunk is gone
 * (a deploy removed the old hashed files) must not blank the app.
 *
 * Ways it can fail, written first:
 * 1. the palette or the key map rejects and React unmounts the whole app;
 * 2. the More sheet rejects (phone) and the shell goes blank;
 * 3. New task rejects and the sheet or the app goes blank instead of a Reload notice;
 * 4. any other error reaches the top and shows nothing at all.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { AppErrorBoundary } from "./AppErrorBoundary";

// a module whose export is unreadable: the lazy import() then-callback throws, so the import rejects
const gone = vi.hoisted(() => () =>
  new Proxy(
    {},
    {
      get: (_t, key) => {
        if (key === "then") return undefined;
        throw new Error("Failed to fetch dynamically imported module: /app/assets/chunk-abc.js");
      },
    },
  ));
vi.mock("./CommandPalette", () => gone());
vi.mock("./KeyboardMap", () => gone());
vi.mock("./MoreSheet", () => gone());
vi.mock("../pages/NewTask", () => gone());

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  Element.prototype.scrollIntoView = vi.fn() as unknown as Element["scrollIntoView"];
  Element.prototype.setPointerCapture = vi.fn();
  Element.prototype.releasePointerCapture = vi.fn();
  Element.prototype.hasPointerCapture = vi.fn(() => false);
});
afterEach(() => vi.unstubAllGlobals());

function app(route: string) {
  mockApi({
    "GET /api/overview": () => json({ runs: [], tasks: [], queue: [], pending_questions: 0 }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
  });
  return renderPage(<App />, { path: route, route: "/*" });
}

describe("lazy pieces outside the route boundary", () => {
  it("a failed palette and key map leave the shell mounted, with no notice", async () => {
    mockMatchMedia(true);
    app("/");
    expect(await screen.findByRole("navigation", { name: "Main" })).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a failed More sheet shows the Reload notice and keeps the bar", async () => {
    mockMatchMedia(false);
    app("/");
    await userEvent.click(await screen.findByRole("button", { name: /More/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Reload");
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
  });

  it("a failed New task shows the Reload notice inside the sheet", async () => {
    mockMatchMedia(true);
    app("/tasks/new");
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    await waitFor(() => expect(dialog.querySelector('[role="alert"]')).not.toBeNull());
    expect(dialog.querySelector('[role="alert"]')).toHaveTextContent("Reload");
    expect(screen.getByRole("navigation", { name: "Main", hidden: true })).toBeInTheDocument();
  });
});

describe("the top-level boundary", () => {
  it("any other error shows 'Something went wrong' and a Reload button", () => {
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    const Boom = (): never => {
      throw new Error("x is not a function");
    };
    render(
      <AppErrorBoundary>
        <Boom />
      </AppErrorBoundary>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Something went wrong. Reload");
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalled();
  });
});

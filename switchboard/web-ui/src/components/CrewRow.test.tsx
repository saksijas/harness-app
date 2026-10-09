// repolish Task 17: the crew row and crew panel.
//
// Failure modes, written first:
// 1. a note longer than 60 characters, or built from event.data instead of step.text;
// 2. a hidden step used as the note;
// 3. needs-you agents not first;
// 4. the row scrolls the whole page sideways at 390px;
// 5. the collapsed state throws in private mode;
// 6. agent text becomes elements; j/k fire outside the panel or in the composer;
// 7. "Needs you" navigates away instead of scrolling to the card in the thread.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { activeRun, event, message, overview, task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { approvalCard } from "./ApprovalCard.test";
import { crewOrder, noteOf } from "./CrewRow";

describe("crew (repolish Task 17)", () => {
  it("note is step text cut to 60", () => {
    const long = "Reading the documentation about the schema migration and its upgrade notes";
    expect(noteOf({ latest: { step: { kind: "tool", text: long } } } as never)).toBe(`${long.slice(0, 59).trimEnd()}…`);
    expect(noteOf({ latest: { step: { kind: "hidden", text: "" }, data: { text: "<b>x</b>" } } } as never)).toBe("Working");
    expect(noteOf({ latest: null } as never)).toBe("Working");
  });
  it("orders needs you, stuck, working, quiet, waiting, up next", () => {
    const mk = (id: string, status: string, at = "2026-10-08T10:00:00Z") => ({ id, status, at } as never);
    const out = crewOrder([mk("u", "up_next"), mk("w", "working"), mk("n", "needs_you"), mk("s", "stuck"), mk("q", "quiet"), mk("i", "waiting")]);
    expect(out.map((i: { id: string }) => i.id)).toEqual(["n", "s", "w", "q", "i", "u"]);
  });
  it("newest activity first inside a status", () => {
    const mk = (id: string, at: string) => ({ id, status: "working", at } as never);
    const out = crewOrder([mk("old", "2026-10-08T09:00:00Z"), mk("new", "2026-10-08T11:00:00Z")]);
    expect(out.map((i: { id: string }) => i.id)).toEqual(["new", "old"]);
  });
});

const scrollIntoView = vi.fn();
beforeEach(() => {
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];
  scrollIntoView.mockClear();
  localStorage.clear();
});
afterEach(() => vi.unstubAllGlobals());

const runs = [
  activeRun({ id: "r_1", short_title: "Calm one", title: "Calm one", status: "running" }),
  activeRun({ id: "r_2", short_title: "Stuck one", title: "Stuck one", status: "waiting", pending_question_id: "q_new" }),
  activeRun({ id: "r_3", short_title: "Broken one", title: "Broken one", status: "failed" }),
];

function routes(over: Record<string, () => Response> = {}) {
  return mockApi({
    "GET /api/overview": () =>
      json(overview({ runs, queue: [task({ id: "t_q", title: "Later task", short_title: "Later task" })] })),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () =>
      json({ messages: [message({ direction: "orch_to_user", text: "Hi" })], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () =>
      json({ cards: [approvalCard({ question_id: "q_new", offer: null, group: "a" })], groups: [], notices: [] }),
    ...over,
  });
}

describe("crew row on phones", () => {
  it("one link per run and queued task, needs you first, in a scrolling row", async () => {
    mockMatchMedia(false);
    routes();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const nav = await screen.findByRole("navigation", { name: "Crew" });
    expect(nav).toHaveClass("crew-row");
    const links = await within(nav).findAllByRole("link");
    expect(links.map((a) => a.getAttribute("aria-label"))).toEqual([
      "Stuck one, Needs you",
      "Broken one, Stuck",
      "Calm one, Working",
      "Later task, Up next",
    ]);
    expect(links[0]).toHaveAttribute("href", "/runs/r_2");
    expect(links[3]).toHaveAttribute("href", "/tasks/t_q");
    expect(screen.queryByRole("complementary", { name: "Crew" })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("crew panel on desktop", () => {
  it("collapse persists", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    routes();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const panel = await screen.findByRole("complementary", { name: "Crew" });
    await within(panel).findByText("Stuck one");
    await user.click(within(panel).getByRole("button", { name: "Collapse" }));
    expect(localStorage.getItem("sb.crewCollapsed")).toBe("1");
    expect(within(panel).getByRole("button", { name: "Expand" })).toBeInTheDocument();
    expect(within(panel).getByRole("link", { name: "Stuck one, Needs you" })).toBeInTheDocument();
  });
  it("still renders when localStorage throws", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("private mode");
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("private mode");
    });
    routes();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const panel = await screen.findByRole("complementary", { name: "Crew" });
    await user.click(await within(panel).findByRole("button", { name: "Collapse" }));
    expect(within(panel).getByRole("button", { name: "Expand" })).toBeInTheDocument();
    vi.restoreAllMocks();
  });
  it("hostile text stays inert; the note is the step text", async () => {
    mockMatchMedia(true);
    const latest = event({ kind: "run.tool", data: { text: "<b>x</b>" } });
    (latest as { step?: unknown }).step = { kind: "tool", text: "Reading <script>1</script>" };
    routes({
      "GET /api/overview": () =>
        json(overview({ runs: [activeRun({ id: "r_h", short_title: "<img src=x onerror=alert(1)>", role: "<b>x</b>", latest })] })),
    });
    renderPage(<App />, { path: "/chat", route: "/*" });
    const panel = await screen.findByRole("complementary", { name: "Crew" });
    await within(panel).findByText("Reading <script>1</script>");
    expect(panel.querySelector("img, b, script")).toBeNull();
  });
  it("Needs you scrolls to the card in the thread", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    routes();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const panel = await screen.findByRole("complementary", { name: "Crew" });
    const link = await within(panel).findByRole("link", { name: "Stuck one, Needs you" });
    await vi.waitFor(() => expect(document.querySelector('li[data-key="c:q_new"]')).not.toBeNull());
    await user.click(link);
    expect(scrollIntoView.mock.contexts.at(-1)).toBe(document.querySelector('li[data-key="c:q_new"]'));
    expect(screen.queryByText("elsewhere")).toBeNull();
  });
  it("j/k move between cards only inside the panel", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    routes();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const panel = await screen.findByRole("complementary", { name: "Crew" });
    const first = await within(panel).findByRole("link", { name: "Stuck one, Needs you" });
    await user.keyboard("j");
    expect(panel.querySelector("li.selected")).toBeNull();
    const box = await screen.findByPlaceholderText("Message the orchestrator…");
    await user.type(box, "jkjk");
    expect(box).toHaveValue("jkjk");
    expect(panel.querySelector("li.selected")).toBeNull();
    first.focus();
    await user.keyboard("j");
    expect(document.activeElement).toBe(within(panel).getByRole("link", { name: "Broken one, Stuck" }));
    await user.keyboard("k");
    expect(document.activeElement).toBe(first);
  });
});

describe("chat hotkeys survive the crew", () => {
  it("a answers the pending card when the composer is empty and not focused", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const calls = routes({ "POST /api/questions/q_new/answer": () => json({}) } as never);
    renderPage(<App />, { path: "/chat", route: "/*" });
    await screen.findByRole("link", { name: "Stuck one, Needs you" });
    await vi.waitFor(() => expect(document.querySelector(`li[data-key="c:q_new"]`)).not.toBeNull());
    await user.keyboard("a");
    await vi.waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    const before = calls.filter((c) => c.method === "POST").length;
    await user.type(screen.getByPlaceholderText("Message the orchestrator…"), "a");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(before);
  });
});

// repolish final fix (B-M5): a run without a title is named by its role, never its id
describe("crew fallback names (repolish final fix)", () => {
  it("an untitled run reads as its role", async () => {
    mockMatchMedia(true);
    routes({
      "GET /api/overview": () =>
        json(overview({ runs: [activeRun({ id: "r_untitled", short_title: "", title: "", role: "builder" })] })),
    });
    renderPage(<App />, { path: "/chat", route: "/*" });
    const panel = await screen.findByRole("complementary", { name: "Crew" });
    await within(panel).findByRole("link", { name: /^Builder, / });
    expect(panel.textContent).not.toContain("r_untitled");
  });
});
// end repolish final fix

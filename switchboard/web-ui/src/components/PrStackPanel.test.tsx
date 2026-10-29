// stacked PRs Task 5: a composed task's PR stack on its page, bottom first.
// Ways it could fail: the PRs out of position order; a missing link, head →
// base or draft mark; the panel shown for a task without a stack; a PR not
// watched yet shown as watched.
import { screen, within } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";
import { task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { TaskDetail } from "../pages/TaskDetail";

beforeEach(() => mockMatchMedia(true));

const URL = "https://github.com/octo/app/pull/";

const row = (position: number, number: number, head: string, base: string, extra = {}) => ({
  position,
  number,
  url: `${URL}${number}`,
  head,
  base,
  draft: false,
  watch_state: null,
  ...extra,
});

const detail = (stack: unknown[] | undefined) => ({
  ...task({ status: "done" }),
  workflow: "composed",
  runs: [],
  events: [],
  helpers: [],
  ...(stack ? { pr_stack: stack } : {}),
});

it("lists a composed task's PRs bottom first", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      json(
        detail([
          row(2, 13, "sb/t_1-api", "sb/t_1", { draft: true }),
          row(1, 12, "sb/t_1", "main", { watch_state: "watching" }),
        ]),
      ),
    "GET /api/tasks/t_1/notebook": () => json({ text: "", bytes: 0 }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const panel = await screen.findByRole("region", { name: "Pull requests" });
  const items = within(panel).getAllByRole("listitem");
  expect(items.map((li) => within(li).getByRole("link").textContent)).toEqual(["#12", "#13"]);
  const [bottom, top] = items as [HTMLElement, HTMLElement];
  expect(within(bottom).getByRole("link").getAttribute("href")).toBe(`${URL}12`);
  expect(bottom.textContent).toContain("sb/t_1 → main");
  expect(bottom.textContent).toContain("watching");
  expect(top.textContent).toContain("sb/t_1-api → sb/t_1");
  expect(top.textContent).toContain("draft");
  expect(top.textContent).toContain("not watched");
});

it("shows no panel without a stack", async () => {
  mockApi({
    "GET /api/tasks/t_1": () => json(detail(undefined)),
    "GET /api/tasks/t_1/notebook": () => json({ text: "", bytes: 0 }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("heading", { name: "Activity" });
  expect(screen.queryByRole("region", { name: "Pull requests" })).toBeNull();
});

/*
 * 031 Task 10: a composed task's notebook on its page, read-only.
 *
 * Ways it can fail, written before the code:
 * 1. the Notebook section shows on a manual or Deliver task, or its request
 *    is made there (a 404 every time the page opens);
 * 2. the notebook (agents' fenced summaries: text an agent wrote) is
 *    rendered as Markdown or HTML instead of plain text in a <pre>;
 * 3. something in it can be clicked or edited;
 * 4. its size is missing, or a failed request shows nothing;
 * 5. it sits outside the brief / helpers / Activity order of the mockup.
 */
import { screen, within } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";
import { task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { TaskDetail } from "../pages/TaskDetail";
import { NotebookPanel, sizeText } from "./NotebookPanel";

beforeEach(() => mockMatchMedia(true));

const TEXT = "### Goal\nAdd login\n<<<DATA agent_summary t_a>>>\n**done** <img src=x onerror=alert(1)>\n<<<END DATA agent_summary>>>";

const detail = (workflow: string) => ({
  ...task({ status: "active", body: "Add login, tested" }),
  workflow,
  runs: [],
  events: [],
  helpers: [],
});

it("shows the notebook on a composed task only", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(detail("composed")),
    "GET /api/tasks/t_1/notebook": () => json({ text: TEXT, bytes: 3174 }),
  });
  const { container, unmount } = renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const panel = await screen.findByRole("region", { name: "Notebook" });
  const pre = await within(panel).findByText(/### Goal/);
  expect(pre.tagName).toBe("PRE");
  expect(pre.textContent).toBe(TEXT);
  expect(within(panel).getByText("read-only · 3.1 KB of 8 KB")).toBeInTheDocument();
  expect(panel.querySelector("img, b, strong, a, button, input, textarea, [contenteditable]")).toBeNull();
  expect(container.querySelector("img[src=x]")).toBeNull();
  // after the brief, before Activity (the mockup's order)
  const brief = screen.getByText("Add login, tested");
  const activity = screen.getByRole("heading", { name: "Activity" });
  expect(brief.compareDocumentPosition(panel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(panel.compareDocumentPosition(activity) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(calls.filter((c) => c.path === "/api/tasks/t_1/notebook")).toHaveLength(1);
  unmount();

  const manual = mockApi({ "GET /api/tasks/t_1": () => json(detail("manual")) });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("heading", { name: "Activity" });
  expect(screen.queryByRole("region", { name: "Notebook" })).toBeNull();
  expect(manual.some((c) => c.path.endsWith("/notebook"))).toBe(false);
});

it("says when the notebook cannot be read", async () => {
  mockApi({ "GET /api/tasks/t_1/notebook": () => json({ detail: "That task is not a composed task." }, 404) });
  renderPage(<NotebookPanel taskId="t_1" />);
  const panel = await screen.findByRole("region", { name: "Notebook" });
  expect(await within(panel).findByText(/not a composed task/)).toBeInTheDocument();
  expect(panel.querySelector("pre")).toBeNull();
});

it("reads a size in bytes as the operator does", () => {
  expect(sizeText(3174)).toBe("3.1 KB of 8 KB");
  expect(sizeText(512)).toBe("512 B of 8 KB");
  expect(sizeText(8192)).toBe("8.0 KB of 8 KB");
});

/*
 * DecisionsList (Pair Task 24). Ways it can fail, written first:
 * 1. a note or title rendered as HTML (an <img> from an agent's note);
 * 2. rows out of order, or the task link missing / pointing elsewhere;
 * 3. an empty list that is blank instead of saying what lands here;
 * 4. "Show older" not asking for rows before the oldest one, or showing
 *    when there is no more.
 */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { DecisionsList } from "./DecisionsList";

const row = (n: number, over: Record<string, unknown> = {}) => ({
  id: `ev_${n}`, at: `2026-10-19T10:0${n}:00+00:00`, kind: "task_created", task_id: `t_${n}`,
  title: `Task ${n}`, text: `Created a task: Task ${n}`, href: `/tasks/t_${n}`, ...over,
});

afterEach(cleanup);

test("rows keep the server's order, the text is text, the link goes to the task", async () => {
  mockApi({
    "GET /api/decisions": () =>
      json({
        rows: [
          row(2, { kind: "escalation", text: "Escalated: <img src=x onerror=alert(1)> **bold**", href: "/tasks/t_9" }),
          row(1),
        ],
        next_before: null,
      }),
  });
  renderPage(<DecisionsList />);
  const list = await screen.findByRole("list", { name: "Decisions" });
  const items = within(list).getAllByRole("listitem");
  expect(items).toHaveLength(2);
  expect(items[0]).toHaveTextContent("Escalated: <img src=x onerror=alert(1)> **bold**");
  expect(list.querySelector("img, strong, script")).toBeNull();
  expect(within(items[0] as HTMLElement).getByRole("link", { name: "Open task" })).toHaveAttribute("href", "/tasks/t_9");
  expect(within(items[1] as HTMLElement).getByText("Created")).toBeInTheDocument();
  expect(within(items[1] as HTMLElement).getByRole("link", { name: "Open task" })).toHaveAttribute("href", "/tasks/t_1");
  expect(screen.queryByRole("button", { name: "Show older" })).toBeNull();
});

test("a row without a task has no link", async () => {
  mockApi({
    "GET /api/decisions": () => json({ rows: [row(1, { href: null, task_id: null })], next_before: null }),
  });
  renderPage(<DecisionsList />);
  await screen.findByRole("list", { name: "Decisions" });
  expect(screen.queryByRole("link")).toBeNull();
});

test("an empty list says what is listed here", async () => {
  mockApi({ "GET /api/decisions": () => json({ rows: [], next_before: null }) });
  renderPage(<DecisionsList />);
  expect(await screen.findByText("No decisions yet")).toBeInTheDocument();
});

test("Show older asks for rows before the oldest one", async () => {
  const calls = mockApi({
    "GET /api/decisions": (_b, url) =>
      url.searchParams.get("before")
        ? json({ rows: [row(1)], next_before: null })
        : json({ rows: [row(2)], next_before: "2026-10-19T10:02:00+00:00" }),
  });
  renderPage(<DecisionsList />);
  fireEvent.click(await screen.findByRole("button", { name: "Show older" }));
  await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(2));
  expect(calls.at(-1)?.path).toContain("before=2026-10-19T10%3A02%3A00%2B00%3A00");
  expect(screen.queryByRole("button", { name: "Show older" })).toBeNull();
});

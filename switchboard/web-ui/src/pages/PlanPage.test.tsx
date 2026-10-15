/*
 * Failure modes for the plan page (M4 Task 19, written first):
 * 1. Plan Markdown with raw HTML or javascript: links becomes markup.
 * 2. Approve approves something other than the version on screen; a 409
 *    (a newer version exists) is swallowed or approves anyway.
 * 3. Edit -> Save -> Approve approves the old version instead of the saved one.
 * 4. Request changes sends empty feedback.
 * 5. The action bar shows when no plan gate is pending (an answered gate,
 *    a delivery past planning), inviting answers that can only fail.
 * 6. A manual task (no delivery) crashes the page.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { delivery, output, question, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { PlanPage } from "./PlanPage";

const gate = question({
  id: "q_1",
  run_id: null,
  kind: "approval",
  workflow_id: "wf_1",
  body: { gate: "plan", plan_output_id: "so_2", actions: ["approve", "request_changes", "cancel"] },
});

const wf = (over = {}) =>
  delivery({
    status: "waiting_operator",
    latest_plan_id: "so_2",
    question_id: "q_1",
    questions: [gate],
    ...over,
  });

const plan = (id: string, version: number, text: string) =>
  output({ id, step_id: "st_2", version, text });

const detail = (d: unknown) => json({ ...task({ id: "t_1" }), runs: [], events: [], delivery: d });

const page = () =>
  renderPage(<PlanPage />, { path: "/tasks/t_1/plan", route: "/tasks/:taskId/plan" });

test("the plan renders as text; approve sends the shown version; a 409 shows the banner", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => detail(wf()),
    "GET /api/workflows/wf_1/outputs/so_2": () =>
      json(plan("so_2", 2, "# Health\n<img src=x onerror=alert(1)>\n[x](javascript:alert(1))")),
    "GET /api/workflows/wf_1/outputs/so_3": () => json(plan("so_3", 3, "# Newer")),
    "POST /api/questions/q_1/answer": () =>
      json(
        {
          detail: {
            stale: true,
            message: "this plan was replaced by a newer version",
            latest_plan_output_id: "so_3",
          },
        },
        409,
      ),
  });
  page();
  expect(await screen.findByRole("heading", { name: "Plan v2" })).toBeInTheDocument();
  expect(await screen.findByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector('a[href^="javascript"]')).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      answer: { action: "approve", plan_output_id: "so_2" },
    }),
  );
  // M4 final product: the banner says it once (the server's own "replaced"
  // text is not repeated after it).
  expect(await screen.findByRole("status")).toHaveTextContent(
    /^A newer version exists\. Nothing was approved\.Show the latest version$/,
  );
  expect(screen.queryByText(/this plan was replaced/)).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Show the latest version" }));
  expect(await screen.findByRole("heading", { name: "Plan v3" })).toBeInTheDocument();
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
});

test("edit, save, approve approves the saved version", async () => {
  let latest = "so_2";
  const calls = mockApi({
    "GET /api/tasks/t_1": () => detail(wf({ latest_plan_id: latest })),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Plan two")),
    "PUT /api/workflows/wf_1/plan": () => {
      latest = "so_3";
      return json({ ...plan("so_3", 3, "# Mine"), author: "operator" });
    },
    "POST /api/questions/q_1/answer": () => json({ ...gate, status: "answered" }),
  });
  page();
  await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
  const box = screen.getByRole("textbox", { name: "Plan Markdown" });
  expect(box).toHaveValue("# Plan two");
  await userEvent.clear(box);
  await userEvent.type(box, "# Mine");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByRole("heading", { name: "Plan v3" })).toBeInTheDocument();
  expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ markdown: "# Mine" });
  await userEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() =>
    expect(calls.filter((c) => c.method === "POST").at(-1)?.body).toEqual({
      answer: { action: "approve", plan_output_id: "so_3" },
    }),
  );
  expect(screen.queryByText(/A newer version exists/)).toBeNull();
});

test("request changes needs text", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => detail(wf()),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Plan two")),
    "POST /api/questions/q_1/answer": () => json({ ...gate, status: "answered" }),
  });
  page();
  await userEvent.click(await screen.findByRole("button", { name: "Request changes" }));
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "What should change?" }), "   ");
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "What should change?" }), "use sqlite");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      answer: { action: "request_changes", feedback: "use sqlite" },
    }),
  );
});

test("no action bar without a pending plan gate", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      detail(
        wf({
          status: "active",
          question_id: null,
          approved_plan_id: "so_2",
          questions: [{ ...gate, status: "answered" }],
        }),
      ),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Plan two")),
  });
  page();
  expect(await screen.findByRole("heading", { name: "Plan v2" })).toBeInTheDocument();
  expect(screen.getByText(/Approved/)).toBeInTheDocument();
  for (const name of ["Approve", "Request changes", "Edit", "Cancel delivery"]) {
    expect(screen.queryByRole("button", { name })).toBeNull();
  }
});

test("a manual task has no plan page", async () => {
  mockApi({ "GET /api/tasks/t_1": () => detail(null) });
  page();
  expect(await screen.findByText("This task is not a delivery.")).toBeInTheDocument();
});

// M4 final product: the sticky bar can cancel the delivery, only after the
// operator confirms (the gate's own `cancel` action).
test("cancel delivery from the plan bar needs a confirmation", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => detail(wf()),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Plan two")),
    "POST /api/questions/q_1/answer": () => json({ ...gate, status: "answered" }),
  });
  page();
  const bar = await screen.findByRole("group", { name: "Plan decision" });
  await userEvent.click(screen.getByRole("button", { name: "Cancel delivery" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent(/nothing is built/);
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls.some((c) => c.method === "POST")).toBe(false);
  await userEvent.click(screen.getByRole("button", { name: "Cancel delivery" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Cancel delivery" }));
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ answer: { action: "cancel" } }),
  );
  expect(bar).toBeInTheDocument();
});

// P2e final fix: a failed refetch kept nothing; the plan stays with a notice above it.
test("a failed refetch keeps the plan on screen under an error notice with Retry", async () => {
  let fail = false;
  mockApi({
    "GET /api/tasks/t_1": () => (fail ? json({ detail: "boom" }, 500) : detail(wf())),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Health check")),
  });
  const { client } = page();
  expect(await screen.findByRole("heading", { level: 1, name: "Plan v2" })).toBeInTheDocument();
  fail = true;
  await act(async () => {
    await client.refetchQueries();
  });
  expect(await screen.findByRole("button", { name: /Retry/ })).toBeInTheDocument();
  expect(screen.getByRole("heading", { level: 1, name: "Plan v2" })).toBeInTheDocument();
});

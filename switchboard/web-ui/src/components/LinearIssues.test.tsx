/*
 * LinearIssues (M4L Task 12): the Linear rows that wait on the operator, in
 * the inbox's "Needs you": `needs_confirmation` (with Start), `unroutable`,
 * `refused` and `waiting_slot` (with their reason and fix line).
 *
 * Failure modes, written before the component:
 * 1. An issue title, reason, fix or project name from Linear renders as
 *    markup (`<img onerror>` must show literally).
 * 2. The identifier links somewhere other than the API's https://linear.app
 *    url; a null or odd url must be plain text.
 * 3. Start is offered on a row that is not `needs_confirmation`.
 * 4. Start's refusal is lost: a 422 must show the API's "<reason>; fix:
 *    <fix>", a 409 must say it was already started; Start must be disabled
 *    while its request is pending (no double admission from a double tap).
 * 5. A created delivery whose start was refused is reported as started.
 * 6. Linear off (the issues route answers 409): the inbox must show no
 *    Linear section and no error.
 * 7. The list asks for other intake states than the four that need the
 *    operator.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { linearIssue, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { LinearIssues } from "./LinearIssues";

const XSS = "<img src=x onerror=alert(1)>";
const ISSUES = "GET /api/linear/issues";

const page = () => renderPage(<LinearIssues filter="needs_you" />);

function region(): HTMLElement {
  return screen.getByRole("region", { name: "From Linear" });
}

// M4L final fixes (17), deliberate: waiting_slot left Needs you (it needs
// nothing from the operator; the Settings card counts it).
test("asks for the three states that need the operator", async () => {
  const calls = mockApi({ [ISSUES]: () => json([linearIssue()]) });
  page();
  await screen.findByText("Fix the login redirect");
  const url = new URL(calls[0]!.path, "http://x");
  expect(url.pathname).toBe("/api/linear/issues");
  expect(url.searchParams.getAll("intake")).toEqual([
    "needs_confirmation",
    "unroutable",
    "refused",
  ]);
});

test("Linear text renders literally; the link is the API's linear.app url", async () => {
  mockApi({
    [ISSUES]: () =>
      json([
        linearIssue({ title: XSS, reason: XSS, project_name: XSS }),
        linearIssue({
          issue_id: "uuid-2",
          identifier: "ENG-2",
          url: "javascript:alert(1)",
          intake: "unroutable",
          reason: XSS,
          fix: XSS,
          repo: null,
        }),
      ]),
  });
  const { container } = page();
  await waitFor(() => expect(within(region()).getAllByRole("listitem")).toHaveLength(2));
  expect(container.querySelector("img")).toBeNull();
  expect(region().textContent?.split(XSS).length).toBe(6);
  const link = within(region()).getByRole("link", { name: "ENG-1" });
  expect(link).toHaveAttribute("href", "https://linear.app/acme/issue/ENG-1");
  expect(link).toHaveAttribute("rel", "noreferrer noopener");
  expect(within(region()).queryByRole("link", { name: "ENG-2" })).toBeNull();
  expect(region()).toHaveTextContent("ENG-2");
});

test("Start only on needs_confirmation; the others show reason and fix", async () => {
  mockApi({
    [ISSUES]: () =>
      json([
        linearIssue(),
        linearIssue({
          issue_id: "uuid-2",
          identifier: "ENG-2",
          intake: "unroutable",
          repo: null,
          reason: "team OPS maps to no repository",
          fix: "add linear_team: OPS to a repo in repos.yaml",
        }),
        linearIssue({
          issue_id: "uuid-3",
          identifier: "ENG-3",
          intake: "refused",
          reason: "repo app has no validation commands",
          fix: "add a validation block",
        }),
        linearIssue({
          issue_id: "uuid-4",
          identifier: "ENG-4",
          intake: "waiting_slot",
          reason: "3 Linear deliveries are open",
        }),
      ]),
  });
  page();
  await waitFor(() => expect(within(region()).getAllByRole("listitem")).toHaveLength(4));
  const items = within(region()).getAllByRole("listitem");
  expect(items[0]).toHaveTextContent("ENG-1 labelled by Ana");
  expect(within(items[0]!).getByRole("button", { name: "Start ENG-1" })).toHaveTextContent("Start");
  for (const item of items.slice(1)) expect(within(item).queryByRole("button")).toBeNull();
  expect(items[1]).toHaveTextContent("team OPS maps to no repository");
  expect(items[1]).toHaveTextContent("fix: add linear_team: OPS to a repo in repos.yaml");
  expect(items[2]).toHaveTextContent("fix: add a validation block");
  expect(items[3]).toHaveTextContent("3 Linear deliveries are open");
});

test("Start: disabled while pending, then opens the task", async () => {
  let release: (r: Response) => void = () => {};
  const calls = mockApi({
    [ISSUES]: () => json([linearIssue()]),
    "POST /api/linear/issues/uuid-1/start": () =>
      new Promise<Response>((resolve) => {
        release = resolve;
      }),
  });
  renderPage(<LinearIssues filter="needs_you" />);
  const start = await screen.findByRole("button", { name: "Start ENG-1" });
  await userEvent.click(start);
  await waitFor(() => expect(start).toBeDisabled());
  await userEvent.click(start);
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
  release(json({ ...task({ id: "t_9", linear_id: "uuid-1" }), note: null, refused: null }, 201));
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_9"));
});

test("Start refused (422): the API's reason and fix as returned", async () => {
  mockApi({
    [ISSUES]: () => json([linearIssue()]),
    "POST /api/linear/issues/uuid-1/start": () =>
      json(
        {
          detail: {
            reason: "no account can run the planner",
            fix: "log in an account",
            message: "no account can run the planner; fix: log in an account",
          },
        },
        422,
      ),
  });
  page();
  await userEvent.click(await screen.findByRole("button", { name: "Start ENG-1" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "no account can run the planner; fix: log in an account",
  );
  expect(screen.getByRole("button", { name: "Start ENG-1" })).toBeEnabled();
});

// The server's 409 is either "already started" (not waiting for confirmation
// any more) or "no free slot": its own words say which.
test("Start conflict (409): not started, with the server's reason", async () => {
  mockApi({
    [ISSUES]: () => json([linearIssue()]),
    "POST /api/linear/issues/uuid-1/start": () =>
      json({ detail: "Linear issue ENG-1 is not waiting for confirmation (admitted)" }, 409),
  });
  page();
  await userEvent.click(await screen.findByRole("button", { name: "Start ENG-1" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Not started: Linear issue ENG-1 is not waiting for confirmation (admitted)",
  );
});

test("created but its start refused: said, with the task's link", async () => {
  mockApi({
    [ISSUES]: () => json([linearIssue()]),
    "POST /api/linear/issues/uuid-1/start": () =>
      json(
        {
          ...task({ id: "t_9", status: "draft" }),
          note: null,
          refused: { task_id: "t_9", status: "draft", error: "no free slot", note: "start it later" },
        },
        201,
      ),
  });
  page();
  await userEvent.click(await screen.findByRole("button", { name: "Start ENG-1" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Created, but not started: no free slot.");
  expect(within(alert).getByRole("link", { name: "Open the task" })).toHaveAttribute(
    "href",
    "/tasks/t_9",
  );
  expect(screen.getByTestId("location")).toHaveTextContent("/");
});

test("Linear off (409) or nothing waiting: no section, no error", async () => {
  const calls = mockApi({ [ISSUES]: () => json({ detail: "Linear is off" }, 409) });
  const { container } = page();
  await waitFor(() => expect(calls).toHaveLength(1));
  // The query settles without retrying a 409.
  await new Promise((r) => setTimeout(r, 20));
  expect(calls).toHaveLength(1);
  expect(screen.queryByRole("region", { name: "From Linear" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(container.textContent).not.toContain("Linear is off");
});

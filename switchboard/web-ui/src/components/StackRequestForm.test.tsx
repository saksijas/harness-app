/*
 * M4b Task 16 failure modes for the Review stack request (written first):
 * 1. The preview disagrees with what is sent (another split, another order).
 * 2. A 422 wrong_order hides the reason or the fix; its suggestion button
 *    submits by itself instead of only reordering the textarea.
 * 3. An ambiguous repo has no way to pick one; the pick is not sent.
 * 4. Personas of another role are offered; an archived or unavailable one
 *    can be sent; the default sends a persona id it guessed.
 * 5. A 201 does not open the review page; a 409 (stack reviews off) is lost.
 * 6. Review can be sent twice, or with nothing pasted.
 */
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { persona } from "../test/fixtures";
import { stackReview } from "../test/stackFixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { StackRequestForm } from "./StackRequestForm";

const U = (n: number) => `https://github.com/octo/app/pull/${n}`;
const PERSONAS = [
  persona({ id: "p_stack", name: "Stack Reviewer", role: "review_stack" }),
  persona({ id: "p_codex", name: "Codex Stack", role: "review_stack", runtime: "codex" }),
  persona({ id: "p_off", name: "Off Stack", role: "review_stack", available: false, unavailable_reason: "no account" }),
  persona({ id: "p_old", name: "Old Stack", role: "review_stack", archived: true }),
  persona({ id: "p_rev", name: "Reviewer", role: "review" }),
];
// M4b final fix 13 (deliberate): the picker lists only repos registered
// for the links' slug, so these carry their `github`.
const REPOS = [
  { alias: "app", default_branch: "main", roles: {}, allow_mcp: false, github: "octo/app" },
  { alias: "app-fork", default_branch: "main", roles: {}, allow_mcp: false, github: "octo/app" },
];

function setup(create: (body: unknown) => Response) {
  return mockApi({
    "GET /api/personas": () => json(PERSONAS),
    "GET /api/repos": () => json(REPOS),
    "POST /api/stack-reviews": create,
  });
}
const open = () =>
  renderPage(<StackRequestForm />, { path: "/tasks/new", route: "/tasks/new" });
const box = () => screen.getByLabelText("Pull request links, bottom of the stack first");
const posts = (calls: ReturnType<typeof mockApi>) =>
  calls.filter((c) => c.method === "POST").map((c) => c.body as Record<string, unknown>);

test("the preview, the default personas, and a 201 opens the review", async () => {
  const calls = setup(() => json(stackReview({ id: "sr_9" }), 201));
  open();
  await screen.findAllByRole("option", { name: "Codex Stack (codex)" });
  // Only review_stack personas that are not archived; unavailable ones disabled.
  expect(screen.queryByRole("option", { name: "Reviewer (claude)" })).toBeNull();
  expect(screen.queryAllByRole("option", { name: /Old Stack/ })).toHaveLength(0);
  expect(screen.getAllByRole("option", { name: /Off Stack/ })[0]).toBeDisabled();
  expect(screen.getByRole("button", { name: "Review" })).toBeDisabled();
  await userEvent.type(box(), `${U(11)}, ${U(12)}\n${U(13)}`);
  expect(screen.getByLabelText("Order")).toHaveTextContent("#11 → #12 → #13");
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/stack-reviews/sr_9"));
  expect(posts(calls)).toEqual([{ prs: [U(11), U(12), U(13)], start: true }]);
});

test("picked personas are sent by id", async () => {
  const calls = setup(() => json(stackReview(), 201));
  open();
  await screen.findAllByRole("option", { name: "Codex Stack (codex)" });
  await userEvent.selectOptions(screen.getByLabelText("Per-PR reviewer"), "p_codex");
  await userEvent.selectOptions(screen.getByLabelText("Whole-stack reviewer"), "p_stack");
  await userEvent.type(box(), U(11));
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  await waitFor(() => expect(posts(calls)).toHaveLength(1));
  expect(posts(calls)[0]).toEqual({
    prs: [U(11)],
    start: true,
    personas: { pr: "p_codex", stack: "p_stack" },
  });
});

test("wrong order: reason, fix and a suggestion that reorders without sending", async () => {
  const calls = setup(() =>
    json(
      {
        detail: {
          kind: "wrong_order",
          reason: "PR #12's base is stack-a, the head of #11, but #11 is listed after it",
          fix: "list the PRs bottom of the stack first",
          suggested_order: [11, 12, 13],
        },
      },
      422,
    ),
  );
  open();
  await userEvent.type(box(), `${U(12)} ${U(11)} ${U(13)}`);
  expect(screen.getByLabelText("Order")).toHaveTextContent("#12 → #11 → #13");
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("listed after it");
  expect(alert).toHaveTextContent("Fix: list the PRs bottom of the stack first");
  await userEvent.click(screen.getByRole("button", { name: "Use #11, #12, #13" }));
  expect(box()).toHaveValue([U(11), U(12), U(13)].join("\n"));
  expect(screen.getByLabelText("Order")).toHaveTextContent("#11 → #12 → #13");
  expect(posts(calls)).toHaveLength(1); // the suggestion never sends
});

test("an ambiguous repo shows a repo choice, sent with the next Review", async () => {
  let n = 0;
  const calls = setup(() =>
    ++n === 1
      ? json(
          { detail: { kind: "ambiguous_repo", reason: "two repos track octo/app", fix: "pick one", suggested_order: null } },
          422,
        )
      : json(stackReview({ id: "sr_2" }), 201),
  );
  open();
  expect(screen.queryByLabelText("Repository")).toBeNull();
  await userEvent.type(box(), U(11));
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  await screen.findByRole("alert");
  await screen.findByRole("option", { name: "app-fork" });
  await userEvent.selectOptions(screen.getByLabelText("Repository"), "app-fork");
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/stack-reviews/sr_2"));
  expect(posts(calls)[1]).toEqual({ prs: [U(11)], start: true, repo: "app-fork" });
});

test("stack reviews off: the server's message is shown", async () => {
  setup(() => json({ detail: "stack reviews are not running" }, 409));
  open();
  await userEvent.type(box(), U(11));
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("stack reviews are not running");
});

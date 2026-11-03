/*
 * P2c Task 7: the helpers card, the "Helper of" line and the proposal decision.
 *
 * Ways it can fail, written before the code:
 * 1. a helper's brief or result is fetched before the operator asks, or
 *    rendered as Markdown or HTML (it is text an agent wrote);
 * 2. a refused request (no child task) renders a link to nowhere, or a reason
 *    as its raw code;
 * 3. a child task does not name its parent, or the link points elsewhere;
 * 4. Start / Dismiss on the proposal card act twice, Dismiss without asking
 *    first, or a 409 shows no words;
 * 5. a task without helpers renders an empty card.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, expect, test } from "vitest";
import type { HelperRow } from "../api/types";
import { inboxItem } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { HelperOfLine, HelpersList, kindWord, reasonWord } from "./HelpersList";
import { ProposalCard } from "./InboxList";

const helper = (o: Partial<HelperRow> = {}): HelperRow => ({
  id: "h_aaaaaaaaaaaa",
  kind: "review",
  state: "done",
  reason: null,
  child_task_id: "t_child",
  child_title: "Helper review for Queue fix",
  seen_sha7: "abc1234",
  created_at: "2026-10-14T09:00:00+00:00",
  ...o,
});

beforeAll(() => {
  Element.prototype.scrollIntoView ??= () => {};
});

test("a done helper reads in words and links to its task", () => {
  renderPage(<HelpersList helpers={[helper()]} />);
  expect(screen.getByText("Review helper")).toBeInTheDocument();
  expect(screen.getByText("Done")).toBeInTheDocument();
  expect(screen.getByText("abc1234")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open review helper" })).toHaveAttribute("href", "/tasks/t_child");
});

// 028 Task 4: a test run's failed checks per class, non-zero counts only
test("a test run shows its failure classes in order", () => {
  renderPage(
    <HelpersList
      helpers={[helper({ kind: "test", child_task_id: null, classes: { flaky: 1, inherited: 2, regression: 0 } })]}
    />,
  );
  expect(screen.getByTestId("helper-classes")).toHaveTextContent(/^Inherited: 2 · Flaky: 1$/);
});

test("a helper without classes shows no classes line", () => {
  renderPage(<HelpersList helpers={[helper({ kind: "test", classes: null }), helper({ id: "h_b" })]} />);
  expect(screen.queryByTestId("helper-classes")).toBeNull();
});
// end 028 Task 4

test("a refused request has a reason in words and no link", () => {
  renderPage(
    <HelpersList helpers={[helper({ state: "refused", reason: "limit", child_task_id: null, child_title: null, seen_sha7: null })]} />,
  );
  expect(screen.getByText("Not started")).toBeInTheDocument();
  expect(screen.getByText("This task already used its helpers.")).toBeInTheDocument();
  expect(screen.queryByRole("link")).toBeNull();
  expect(reasonWord("some_new_reason")).toBe("Ended: some new reason.");
  expect(kindWord("test")).toBe("Test run");
});

test("the brief and the result are fetched on request and shown as plain text", async () => {
  const calls = mockApi({
    "GET /api/helpers/h_aaaaaaaaaaaa/text": () =>
      json({ id: "h_aaaaaaaaaaaa", brief: "Look at <b>this</b> [x](https://evil.example)", result: "**done** <img src=x onerror=alert(1)>" }),
  });
  const { container } = renderPage(<HelpersList helpers={[helper()]} />);
  expect(calls.filter((c) => c.path.includes("/text"))).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Show brief and result" }));
  const brief = await screen.findByText("Look at <b>this</b> [x](https://evil.example)");
  expect(brief.tagName).toBe("CODE");
  expect(brief.closest("pre")).not.toBeNull();
  expect(screen.getByText("**done** <img src=x onerror=alert(1)>")).toBeInTheDocument();
  expect(container.querySelector("img, b, a[href*='evil']")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Hide brief and result" }));
  expect(screen.queryByText(/Look at/)).toBeNull();
});

test("no helpers render nothing", () => {
  const { container } = renderPage(<HelpersList helpers={[]} />);
  expect(container.querySelector(".helpers")).toBeNull();
});

test("a proposal's draft says who proposed it", () => {
  renderPage(<HelperOfLine of={{ parent_id: "t_parent", parent_title: "Queue fix", kind: "implement" }} />);
  expect(screen.getByTestId("helper-of")).toHaveTextContent("Proposed by Queue fix");
});

test("a child names its parent", () => {
  renderPage(<HelperOfLine of={{ parent_id: "t_parent", parent_title: "Queue fix", kind: "research" }} />);
  expect(screen.getByTestId("helper-of")).toHaveTextContent("Research helper of Queue fix");
  expect(screen.getByRole("link", { name: "Queue fix" })).toHaveAttribute("href", "/tasks/t_parent");
});

const proposal = inboxItem({
  key: "proposal:h_bbbbbbbbbbbb", kind: "proposal", title: "A separate task is proposed",
  detail: "Implement for Queue fix", href: "/tasks/t_draft", primary: "Start", role: null,
  run_id: null, question_id: null, task_id: "t_draft",
});

test("Enter on a selected card does not start it (R10)", async () => {
  const calls = mockApi({ "POST /api/helpers/h_bbbbbbbbbbbb/start": () => json({ note: "Started: x", state: "started" }) });
  renderPage(<ProposalCard item={proposal} selected />);
  expect(screen.getByRole("button", { name: "Start" })).not.toHaveFocus();
  await userEvent.keyboard("{Enter}");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});

test("Start asks first; only a yes posts", async () => {
  const calls = mockApi({ "POST /api/helpers/h_bbbbbbbbbbbb/start": () => json({ note: "Started: x", state: "started" }) });
  renderPage(<ProposalCard item={proposal} selected={false} />);
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("Start this task?");
  expect(dialog).toHaveTextContent("It begins work now.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Not yet" }));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Start" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
});

test("Start posts once and a 409 shows its words", async () => {
  let n = 0;
  const calls = mockApi({
    "POST /api/helpers/h_bbbbbbbbbbbb/start": () =>
      ++n === 1 ? json({ detail: "Not started: GitHub is not set up. Fix: sign in." }, 409) : json({ note: "Started: x", state: "started" }),
  });
  renderPage(<ProposalCard item={proposal} selected={false} />);
  expect(screen.getByRole("heading", { name: "A separate task is proposed" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Start" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Not started: GitHub is not set up. Fix: sign in.");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
});

test("Dismiss asks first, and only a yes posts", async () => {
  const calls = mockApi({ "POST /api/helpers/h_bbbbbbbbbbbb/dismiss": () => json({ note: "Dismissed: x", state: "dismissed" }) });
  renderPage(<ProposalCard item={proposal} selected={false} />);
  await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  await userEvent.click(await screen.findByRole("button", { name: "Keep it" }));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  const dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Dismiss" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
});

/*
 * Orchestrator push_branch: the agent/CI push question in the Inbox. Ways it
 * can fail, written first: Allow push is a link that only opens the task (the
 * question stays unanswered); Allow pushes without asking first; Deny calls
 * the wrong endpoint; the ask id is not the item key's.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, describe, expect, it } from "vitest";
import { inboxItem } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { InboxRow, NeedsYouCard } from "./InboxList";

beforeAll(() => {
  Element.prototype.scrollIntoView ??= () => {};
});

const item = inboxItem({
  key: "push_ci:pc_1",
  kind: "push_ci",
  title: "Push agent or CI configuration to sb/t_1?",
  detail: "commit abc: '.github/workflows/ci.yml'",
  href: "/tasks/t_1",
  primary: "Allow push",
  run_id: null,
  question_id: null,
});

const routes = () =>
  mockApi({
    "POST /api/ci-gate/pc_1/allow": () => json({ id: "pc_1", status: "pushed", detail: "Pushed 1 commit" }),
    "POST /api/ci-gate/pc_1/deny": () => json({ id: "pc_1", status: "denied", detail: "Not pushed" }),
  });

const rowProps = { selected: false, menuOpen: false, onMenu: () => {}, note: undefined, onSnooze: () => {}, onClear: () => {} };

describe.each([
  ["NeedsYouCard", NeedsYouCard],
  ["InboxRow", InboxRow],
] as const)("%s with a push_ci item", (_name, Row) => {
  it("Allow push asks first, then answers the question", async () => {
    const calls = routes();
    renderPage(
      <ul>
        <Row item={item} {...rowProps} />
      </ul>,
    );
    expect(screen.queryByRole("link", { name: "Allow push" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Allow push" }));
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    await userEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Allow push" }));
    await waitFor(() => expect(calls.map((c) => c.path)).toContain("/api/ci-gate/pc_1/allow"));
  });

  it("Deny push answers the question", async () => {
    const calls = routes();
    renderPage(
      <ul>
        <Row item={item} {...rowProps} />
      </ul>,
    );
    await userEvent.click(screen.getByRole("button", { name: "Deny push" }));
    await waitFor(() => expect(calls.map((c) => c.path)).toContain("/api/ci-gate/pc_1/deny"));
  });
});

/*
 * LinearBadge (M4L Task 12): a Linear delivery's "From Linear ENG-1" line,
 * the changed/detached banner and the write-back ops with Retry, on the task
 * page (and, without the ops, on the plan page).
 *
 * Failure modes, written before the component:
 * 1. Linear-supplied text (the detached reason, the change list, an op
 *    error) is rendered as markup: `<img onerror>` must show literally.
 * 2. The issue link is built from something other than the API's `url`, or
 *    follows a url that is not `https://linear.app/...` (javascript:, http:,
 *    another host); a null url must be plain text, never a link.
 * 3. The banner does not say what changed ("description, 2 new comments"),
 *    or does not link the issue.
 * 4. A detached issue reads as if the delivery stopped (it continues: U20).
 * 5. Retry shows on an op that is not `failed` (only failed ops retry), or
 *    stays clickable while its request is pending (two retries).
 * 6. A Retry refusal (409) is swallowed.
 * 7. The plan page variant shows the ops list (it shows the banner only).
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { linearLink, linearOp } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { LinearBadge, describeChanges, linearIssueUrl } from "./LinearBadge";

const XSS = "<img src=x onerror=alert(1)>";

function region(): HTMLElement {
  return screen.getByRole("region", { name: "Linear" });
}

test("From Linear with the issue link (https://linear.app only, rel noopener)", () => {
  mockApi({});
  renderPage(<LinearBadge link={linearLink()} />);
  expect(region()).toHaveTextContent("From Linear ENG-1");
  const link = within(region()).getByRole("link", { name: "ENG-1" });
  expect(link).toHaveAttribute("href", "https://linear.app/acme/issue/ENG-1");
  expect(link).toHaveAttribute("rel", "noreferrer noopener");
  expect(link).toHaveAttribute("target", "_blank");
});

test.each([
  ["javascript:alert(1)"],
  ["http://linear.app/acme/issue/ENG-1"],
  ["https://evil.example/acme/issue/ENG-1"],
  ["https://linear.app.evil.example/x"],
  ["//linear.app/acme/issue/ENG-1"],
  [null],
])("url %s is plain text, never a link", (url) => {
  mockApi({});
  renderPage(<LinearBadge link={linearLink({ url })} />);
  expect(region()).toHaveTextContent("From Linear ENG-1");
  expect(within(region()).queryByRole("link")).toBeNull();
});

test("linearIssueUrl accepts only https://linear.app/ URLs", () => {
  expect(linearIssueUrl("https://linear.app/acme/issue/ENG-1")).toBe(
    "https://linear.app/acme/issue/ENG-1",
  );
  expect(linearIssueUrl("HTTPS://linear.app/acme/issue/ENG-1")).toBeNull();
  expect(linearIssueUrl("https://linear.app@evil.example/")).toBeNull();
  expect(linearIssueUrl(undefined)).toBeNull();
});

test("the changed banner says what changed and links the issue", () => {
  mockApi({});
  renderPage(
    <LinearBadge
      link={linearLink({
        changed_at: "2026-10-01T13:00:00+00:00",
        changes: ["description", "comments: +2"],
      })}
    />,
  );
  const banner = within(region()).getByRole("status");
  expect(banner).toHaveTextContent(
    "The Linear issue changed after the brief was captured (description, 2 new comments).",
  );
  expect(banner).toHaveTextContent("Use Request changes to include it.");
  expect(within(banner).getByRole("link", { name: "Open ENG-1" })).toHaveAttribute(
    "href",
    "https://linear.app/acme/issue/ENG-1",
  );
});

test("describeChanges reads the server's change list", () => {
  expect(describeChanges(["title", "description", "comments: +2 -1, 1 edited"])).toBe(
    "title, description, 2 new comments, 1 removed comment, 1 edited comment",
  );
  expect(describeChanges(["comments: +1"])).toBe("1 new comment");
  expect(describeChanges(["content"])).toBe("content");
  expect(describeChanges(["comments: odd"])).toBe("comments: odd");
});

test("changed and detached text from Linear render literally", () => {
  mockApi({});
  const { container } = renderPage(
    <LinearBadge
      link={linearLink({
        changes: [XSS],
        detached: XSS,
        ops: [linearOp({ state: "failed", error: XSS })],
      })}
    />,
  );
  expect(container.querySelector("img")).toBeNull();
  expect(region().textContent).toContain(XSS);
  expect(region().textContent?.split(XSS).length).toBe(4);
});

test("a detached issue: the reason, and the delivery continues", () => {
  mockApi({});
  renderPage(<LinearBadge link={linearLink({ detached: "moved to Done in Linear" })} />);
  expect(within(region()).getByRole("status")).toHaveTextContent(
    "ENG-1: moved to Done in Linear. The delivery continues.",
  );
});

test("ops: one row each; Retry only on a failed op, disabled while pending", async () => {
  let release: (r: Response) => void = () => {};
  const calls = mockApi({
    "POST /api/linear/ops/lop_2/retry": () =>
      new Promise<Response>((resolve) => {
        release = resolve;
      }),
  });
  renderPage(
    <LinearBadge
      link={linearLink({
        ops: [
          linearOp(),
          linearOp({
            id: "lop_2",
            kind: "state",
            milestone: "pr_opened",
            state: "failed",
            attempts: 6,
            error: "state In Review is missing in team ENG",
          }),
          linearOp({ id: "lop_3", kind: "attachment", milestone: "pr_opened", state: "pending", attempts: 0 }),
        ],
      })}
    />,
  );
  const ops = within(region()).getByRole("list", { name: "Linear write-back" });
  const rows = within(ops).getAllByRole("listitem");
  expect(rows.map((r) => r.firstElementChild?.textContent)).toEqual([
    "comment: plan approved · succeeded",
    "state: pr opened · failed",
    "attachment: pr opened · pending",
  ]);
  expect(rows[1]).toHaveTextContent("6 attempts");
  expect(rows[1]).toHaveTextContent("state In Review is missing in team ENG");
  expect(within(ops).getAllByRole("button")).toHaveLength(1);
  const retry = within(rows[1]!).getByRole("button", { name: "Retry state: pr opened" });
  await userEvent.click(retry);
  await waitFor(() => expect(retry).toBeDisabled());
  expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual([
    "/api/linear/ops/lop_2/retry",
  ]);
  release(json(linearOp({ id: "lop_2", state: "pending", attempts: 0 })));
  await waitFor(() => expect(retry).toBeEnabled());
});

test("a refused Retry shows the server's reason", async () => {
  mockApi({
    "POST /api/linear/ops/lop_2/retry": () =>
      json({ detail: "Linear op lop_2 is succeeded; only a failed op is retried" }, 409),
  });
  renderPage(<LinearBadge link={linearLink({ ops: [linearOp({ id: "lop_2", state: "failed" })] })} />);
  await userEvent.click(screen.getByRole("button", { name: /^Retry/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Linear op lop_2 is succeeded; only a failed op is retried",
  );
});

test("the plan page variant shows the banner only, no ops", () => {
  mockApi({});
  renderPage(
    <LinearBadge
      ops={false}
      link={linearLink({ changes: ["title"], ops: [linearOp({ state: "failed" })] })}
    />,
  );
  expect(within(region()).getByRole("status")).toHaveTextContent("(title)");
  expect(within(region()).queryByRole("list")).toBeNull();
  expect(within(region()).queryByRole("button")).toBeNull();
});

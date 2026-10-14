/*
 * GitHubIssueBadge (P2b Task 10): "From GitHub acme/web#12", the changed and
 * detached banners and one row per comment op with Retry.
 *
 * Failure modes, written before the component:
 * 1. Issue-derived text (change list, detached reason, op error) is rendered
 *    as markup.
 * 2. The link is anything but the API's https://github.com/... url (javascript:,
 *    http:, another host, a lookalike host); null is plain text.
 * 3. The banner does not say what changed or does not link the issue.
 * 4. A detached issue reads as if the delivery stopped (it continues).
 * 5. Retry shows on an op that is not failed, or can be pressed twice.
 * 6. A Retry refusal (409) is swallowed.
 * 7. The plan page variant shows the ops list.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { githubIssueLink, githubIssueOp } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { GitHubIssueBadge, githubIssueUrl } from "./GitHubIssueBadge";

const XSS = "<img src=x onerror=alert(1)>";
const region = () => screen.getByRole("region", { name: "GitHub issue" });

test("From GitHub with the issue link", () => {
  mockApi({});
  renderPage(<GitHubIssueBadge link={githubIssueLink()} />);
  expect(region()).toHaveTextContent("From GitHub acme/web#12");
  const link = within(region()).getByRole("link", { name: "acme/web#12" });
  expect(link).toHaveAttribute("href", "https://github.com/acme/web/issues/12");
  expect(link).toHaveAttribute("rel", "noreferrer noopener");
  expect(link).toHaveAttribute("target", "_blank");
});

test.each([
  ["javascript:alert(1)"],
  ["http://github.com/acme/web/issues/12"],
  ["https://evil.example/acme/web/issues/12"],
  ["https://github.com.evil.example/x"],
  ["//github.com/acme/web/issues/12"],
  [null],
])("url %s is plain text, never a link", (url) => {
  expect(githubIssueUrl(url)).toBeNull();
  mockApi({});
  renderPage(<GitHubIssueBadge link={githubIssueLink({ url: url as string })} />);
  expect(within(region()).queryByRole("link")).toBeNull();
  expect(region()).toHaveTextContent("From GitHub acme/web#12");
});

test("changed: the banner says what changed and links the issue", () => {
  mockApi({});
  renderPage(
    <GitHubIssueBadge link={githubIssueLink({ changes: ["body", "comments: +2"] })} />,
  );
  const banner = within(region()).getByRole("status");
  expect(banner).toHaveTextContent("changed after the brief was captured (body, 2 new comments)");
  expect(within(banner).getByRole("link", { name: "Open acme/web#12" })).toBeInTheDocument();
  expect(banner).toHaveTextContent("Request changes");
});

test("detached: says the delivery continues; text stays text", () => {
  mockApi({});
  renderPage(<GitHubIssueBadge link={githubIssueLink({ detached: `closed ${XSS}` })} />);
  expect(region()).toHaveTextContent("The delivery continues.");
  expect(region().querySelector("img")).toBeNull();
});

test("one row per op; Retry only on failed, once, and a 409 shows", async () => {
  let retries = 0;
  mockApi({
    "POST /api/github-issues/ops/gop_2/retry": () => {
      retries += 1;
      return json({ detail: "gop_2 is not failed" }, 409);
    },
  });
  renderPage(
    <GitHubIssueBadge
      link={githubIssueLink({
        ops: [
          githubIssueOp({ id: "gop_1" }),
          githubIssueOp({ id: "gop_2", milestone: "pr_opened", state: "failed", error: XSS }),
        ],
      })}
    />,
  );
  const ops = within(region()).getByRole("list", { name: "GitHub write-back" });
  expect(within(ops).getAllByRole("listitem")).toHaveLength(2);
  expect(ops).toHaveTextContent("comment: plan approved · succeeded");
  expect(ops).toHaveTextContent("comment: pr opened · failed");
  expect(ops.querySelector("img")).toBeNull();
  expect(within(ops).getAllByRole("button")).toHaveLength(1);
  await userEvent.click(within(ops).getByRole("button", { name: "Retry comment: pr opened" }));
  await userEvent.click(await screen.findByRole("button", { name: "Post it again" }));
  expect(await screen.findByText(/not failed/)).toBeInTheDocument();
  expect(retries).toBe(1);
});

test("plan page variant (ops=false) shows no ops", () => {
  mockApi({});
  renderPage(<GitHubIssueBadge link={githubIssueLink({ ops: [githubIssueOp()] })} ops={false} />);
  expect(within(region()).queryByRole("list")).toBeNull();
});

test("Retry asks first; Not now sends nothing, Post it again sends once", async () => {
  let retries = 0;
  mockApi({
    "POST /api/github-issues/ops/gop_2/retry": () => {
      retries += 1;
      return json(githubIssueOp({ id: "gop_2", state: "pending" }));
    },
  });
  renderPage(
    <GitHubIssueBadge
      link={githubIssueLink({ ops: [githubIssueOp({ id: "gop_2", state: "failed" })] })}
    />,
  );
  const retry = () => screen.getByRole("button", { name: "Retry comment: plan approved" });
  await userEvent.click(retry());
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("Post this comment again?");
  expect(retries).toBe(0);
  await userEvent.click(within(dialog).getByRole("button", { name: "Not now" }));
  expect(retries).toBe(0);
  await userEvent.click(retry());
  await userEvent.click(await screen.findByRole("button", { name: "Post it again" }));
  await waitFor(() => expect(retries).toBe(1));
});

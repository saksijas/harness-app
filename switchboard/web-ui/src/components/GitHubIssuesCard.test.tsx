/*
 * GitHubIssuesCard (P2b Task 10): Settings -> Connections -> GitHub issues.
 *
 * Failure modes, written before the component:
 * 1. Off says nothing useful: it must say the intake is off and keep the fix
 *    behind "Set up manually"; it must not offer Poll now (the route is a 409).
 * 2. The operator is not named, so the person cannot tell whose label starts a task.
 * 3. last_error, repo errors and check lines come from GitHub or gh: they must
 *    render as text, never markup.
 * 4. A rejected gh login (paused) reads like a healthy card.
 * 5. Poll now can be pressed twice, or its 409 is swallowed.
 * 6. A failing GET /api/github-issues raises an alert that hides other
 *    Settings alerts; it must stay a quiet line.
 * 7. A field the API might add is rendered because the card dumps the payload.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { githubIssuesOff, githubIssuesStatus } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { GitHubIssuesCard } from "./GitHubIssuesCard";

const XSS = "<img src=x onerror=alert(1)>";
const card = () => screen.getByRole("region", { name: "GitHub issues" });

test("off: says so, the fix sits behind Set up manually, no Poll now", async () => {
  mockApi({ "GET /api/github-issues": () => json(githubIssuesOff()) });
  renderPage(<GitHubIssuesCard />);
  expect(await screen.findByText(/GitHub issues aren't turned on/)).toBeInTheDocument();
  const manual = card().querySelector("details");
  expect(manual).not.toHaveAttribute("open");
  expect(manual).toHaveTextContent("github_issues.enabled: true");
  expect(within(card()).queryByRole("button", { name: "Poll now" })).toBeNull();
});

test("on: names the operator, the repos, the slots and the last poll", async () => {
  mockApi({ "GET /api/github-issues": () => json(githubIssuesStatus({ waiting: 2 })) });
  renderPage(<GitHubIssuesCard />);
  expect(await screen.findByText(/Operator operator/)).toBeInTheDocument();
  expect(card()).toHaveTextContent("acme/web");
  expect(card()).toHaveTextContent("1 of 3 GitHub deliveries open");
  expect(card()).toHaveTextContent("2 issues wait for a free slot");
  expect(card()).toHaveTextContent("signed in as gh-user");
});

test("paused (gh login rejected) is said, with the fix", async () => {
  mockApi({
    "GET /api/github-issues": () =>
      json(githubIssuesStatus({ paused: true, fix: "run `switchboard github login`" })),
  });
  renderPage(<GitHubIssuesCard />);
  expect(await screen.findByText(/GitHub rejected the gh login/)).toBeInTheDocument();
  expect(card()).toHaveTextContent("switchboard github login");
});

test("errors, repo errors and lines from GitHub render as text", async () => {
  mockApi({
    "GET /api/github-issues": () =>
      json(
        githubIssuesStatus({
          last_error: XSS,
          repo_errors: { "acme/web": XSS },
          lines: [{ name: "x", level: "warn", detail: XSS }],
        }),
      ),
  });
  renderPage(<GitHubIssuesCard />);
  await screen.findByText(/Last error/);
  expect(card().querySelector("img")).toBeNull();
  expect(card().textContent).toContain(XSS);
});

test("Poll now sends one request, shows the answer and surfaces a 409", async () => {
  let polls = 0;
  mockApi({
    "GET /api/github-issues": () => json(githubIssuesStatus({ last_poll_at: null })),
    "POST /api/github-issues/poll": () => {
      polls += 1;
      return polls === 1
        ? json(githubIssuesStatus({ operator_login: "after-poll" }))
        : json({ detail: "a GitHub issues poll is running; try again shortly" }, 409);
    },
  });
  renderPage(<GitHubIssuesCard />);
  await userEvent.click(await screen.findByRole("button", { name: "Poll now" }));
  expect(await screen.findByText(/Operator after-poll/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Poll now" }));
  expect(await screen.findByText(/poll is running/)).toBeInTheDocument();
  expect(polls).toBe(2);
});

test("a failing status read is a quiet line, not an alert", async () => {
  mockApi({ "GET /api/github-issues": () => json({ detail: "boom" }, 500) });
  renderPage(<GitHubIssuesCard />);
  await waitFor(() => expect(card()).toHaveTextContent(/could not be read/));
  expect(within(card()).queryByRole("alert")).toBeNull();
});

test("only named fields show", async () => {
  mockApi({
    "GET /api/github-issues": () =>
      json({ ...githubIssuesStatus(), secret: "TOKEN-123", fingerprint: "FP-9" }),
  });
  renderPage(<GitHubIssuesCard />);
  await screen.findByText(/Operator/);
  expect(document.body.textContent).not.toMatch(/TOKEN-123|FP-9/);
});

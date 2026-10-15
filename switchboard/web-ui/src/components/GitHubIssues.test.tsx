/*
 * GitHubIssues (P2b Task 10): the issues waiting on the operator, on Home.
 *
 * Failure modes, written before the component:
 * 1. Nothing renders for an issue waiting for Start, or something renders
 *    (a section, an error) while the intake is off (409).
 * 2. The row does not read "acme/web#12 labelled by alice" with a Start button
 *    named for the issue.
 * 3. Start sends the wrong node id, or can be pressed twice.
 * 4. A start that was created but refused is lost instead of said.
 * 5. Title, reason and fix from GitHub render as markup; the link is anything
 *    but the API's github.com url.
 */
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { githubIssue } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { GitHubIssues } from "./GitHubIssues";

const XSS = "<img src=x onerror=alert(1)>";

test("a needs_confirmation issue reads 'acme/web#12 labelled by alice' with Start", async () => {
  mockApi({ "GET /api/github-issues/issues": () => json([githubIssue()]) });
  renderPage(<GitHubIssues filter="needs_you" />);
  const section = await screen.findByRole("region", { name: "From GitHub" });
  expect(section).toHaveTextContent("acme/web#12 labelled by alice");
  expect(within(section).getByRole("link", { name: "acme/web#12" })).toHaveAttribute(
    "href",
    "https://github.com/acme/web/issues/12",
  );
  expect(within(section).getByRole("button", { name: "Start acme/web#12" })).toBeInTheDocument();
});

test("off (409) renders nothing and no alert", async () => {
  const calls = mockApi({
    "GET /api/github-issues/issues": () => json({ detail: "GitHub issues are off" }, 409),
  });
  const { container } = renderPage(<GitHubIssues filter="needs_you" />);
  await new Promise((r) => setTimeout(r, 20));
  expect(calls.length).toBe(1);
  expect(container.querySelector("section")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("Start posts the node id once and goes to the task", async () => {
  let starts = 0;
  mockApi({
    "GET /api/github-issues/issues": () => json([githubIssue()]),
    "POST /api/github-issues/issues/I_acme_web_12/start": () => {
      starts += 1;
      return json({ id: "t_9", refused: null }, 201);
    },
  });
  renderPage(<GitHubIssues filter="needs_you" />);
  await userEvent.click(await screen.findByRole("button", { name: "Start acme/web#12" }));
  expect(await screen.findByText("elsewhere")).toBeInTheDocument();
  expect(starts).toBe(1);
});

test("created but refused is said, with a link to the task", async () => {
  mockApi({
    "GET /api/github-issues/issues": () => json([githubIssue()]),
    "POST /api/github-issues/issues/I_acme_web_12/start": () =>
      json({ id: "t_9", refused: { error: "no free account" } }, 201),
  });
  renderPage(<GitHubIssues filter="needs_you" />);
  await userEvent.click(await screen.findByRole("button", { name: "Start acme/web#12" }));
  expect(await screen.findByText(/Created, but not started: no free account/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open the task" })).toHaveAttribute("href", "/tasks/t_9");
});

test("a start refusal (422 reason and fix) shows through ErrorNotice", async () => {
  mockApi({
    "GET /api/github-issues/issues": () => json([githubIssue()]),
    "POST /api/github-issues/issues/I_acme_web_12/start": () =>
      json({ detail: { reason: "repo is busy", fix: "wait", message: "repo is busy" } }, 422),
  });
  renderPage(<GitHubIssues filter="needs_you" />);
  await userEvent.click(await screen.findByRole("button", { name: "Start acme/web#12" }));
  expect(await screen.findByText(/repo is busy/)).toBeInTheDocument();
});

test("a refused issue shows its reason and fix, no Start; text stays text", async () => {
  mockApi({
    "GET /api/github-issues/issues": () =>
      json([
        githubIssue({
          intake: "refused",
          title: XSS,
          reason: `no repo ${XSS}`,
          fix: `set it ${XSS}`,
        }),
      ]),
  });
  renderPage(<GitHubIssues filter="needs_you" />);
  const section = await screen.findByRole("region", { name: "From GitHub" });
  expect(section).toHaveTextContent("was refused");
  expect(section).toHaveTextContent("fix: set it");
  expect(within(section).queryByRole("button")).toBeNull();
  expect(section.querySelector("img")).toBeNull();
  expect(section.textContent).toContain(XSS);
});

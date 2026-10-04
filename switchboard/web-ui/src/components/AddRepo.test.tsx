/*
 * AddRepo registers a GitHub repo from the dashboard (M3c Task 12).
 *
 * Failure modes, written before the component:
 * 1. A double click (or a slow server) posts the same repo twice.
 * 2. The add status keeps polling after `added` / `failed` (or never starts),
 *    or polls when the POST itself was refused (422/409).
 * 3. The picker failing (409 not set up, 502 gh failed) blanks the control:
 *    the manual owner/name field must still work, the message is shown.
 * 4. A repo already registered can be picked again.
 * 5. A stale listing is shown as current; an explicit refresh that fails is
 *    swallowed.
 * 6. Text from GitHub or the server (a slug, a reason) is rendered as HTML.
 * 7. Server mode (`needs_root`): the repo is registered but no task starts
 *    until root runs the `root_steps`; dropping them leaves the first task
 *    failing unexplained, or polling never stops.
 */
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { AddRepo } from "./AddRepo";

const REPOS = {
  repos: [
    { slug: "octo/app", visibility: "public", default_branch: "main", registered: false, alias: null },
    { slug: "octo/old", visibility: "private", default_branch: "main", registered: true, alias: "old" },
  ],
  cached_at: "2026-10-02T10:00:00Z",
  stale: false,
};

test("picks a repo, posts once, and follows the status to added", async () => {
  let polls = 0;
  const calls = mockApi({
    "GET /api/github/repos": () => json(REPOS),
    "POST /api/repos": () => json({ status: "accepted", alias: "app" }, 202),
    "GET /api/repos/app/add-status": () => {
      polls += 1;
      return json({ alias: "app", state: polls < 2 ? "cloning" : "added", reason: null });
    },
  });
  renderPage(<AddRepo pollMs={10} />);
  await userEvent.click(screen.getByRole("button", { name: "Add repo" }));
  expect(await screen.findByRole("button", { name: /octo\/old/ })).toBeDisabled();
  expect(screen.getByRole("button", { name: /octo\/old/ })).toHaveTextContent("added as old");
  await userEvent.click(await screen.findByRole("button", { name: /octo\/app/ }));
  const add = screen.getByRole("button", { name: "Add octo/app" });
  await userEvent.dblClick(add);
  expect(await screen.findByText("added app")).toBeInTheDocument();
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({ slug: "octo/app" });
  // Polling stopped at "added".
  const seen = polls;
  await new Promise((r) => setTimeout(r, 60));
  expect(polls).toBe(seen);
});

test("a failing picker shows the message and the manual field still works", async () => {
  let polls = 0;
  const calls = mockApi({
    "GET /api/github/repos": () => json({ detail: "GitHub is not set up: fix: x" }, 409),
    "POST /api/repos": () => json({ status: "accepted", alias: "x" }, 202),
    "GET /api/repos/x/add-status": () => {
      polls += 1;
      return json({ alias: "x", state: "failed", reason: "clone failed: <b>nope</b>" });
    },
  });
  renderPage(<AddRepo pollMs={10} />);
  await userEvent.click(screen.getByRole("button", { name: "Add repo" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("GitHub is not set up");
  await userEvent.type(screen.getByLabelText("Repository (owner/name)"), "octo/x");
  await userEvent.click(screen.getByRole("button", { name: "Add octo/x" }));
  expect(await screen.findByText(/clone failed: <b>nope<\/b>/)).toBeInTheDocument();
  expect(document.querySelector("b")).toBeNull();
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const seen = polls;
  await new Promise((r) => setTimeout(r, 60));
  expect(polls).toBe(seen);
});

test("a 422 for a bad name is shown and nothing polls", async () => {
  const calls = mockApi({
    "GET /api/github/repos": () => json(REPOS),
    // preflight 422s use the app's validation shape: a list of {loc, msg, type}.
    "POST /api/repos": () =>
      json({ detail: [{ loc: ["body", "slug"], msg: "not a GitHub repo name: '../x'", type: "value_error" }] }, 422),
  });
  renderPage(<AddRepo pollMs={10} />);
  await userEvent.click(screen.getByRole("button", { name: "Add repo" }));
  await userEvent.type(screen.getByLabelText("Repository (owner/name)"), "../x");
  await userEvent.click(screen.getByRole("button", { name: "Add ../x" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("not a GitHub repo name");
  expect(calls.some((c) => c.path.includes("add-status"))).toBe(false);
});

test("needs_root: the repo is registered but root must run the steps first", async () => {
  const steps = ["chattr +i /srv/r/web/.git/config", "chattr +i /srv/r/web/.git/hooks"];
  let polls = 0;
  const calls = mockApi({
    "GET /api/github/repos": () => json(REPOS),
    "POST /api/repos": () => json({ status: "accepted", alias: "web" }, 202),
    "GET /api/repos/web/add-status": () => {
      polls += 1;
      return json({ alias: "web", state: "needs_root", reason: null, root_steps: steps });
    },
  });
  renderPage(<AddRepo pollMs={10} />);
  await userEvent.click(screen.getByRole("button", { name: "Add repo" }));
  await userEvent.type(screen.getByLabelText("Repository (owner/name)"), " octo/app ");
  await userEvent.type(screen.getByLabelText("Alias (optional)"), "web");
  await userEvent.click(screen.getByRole("button", { name: "Add octo/app" }));
  expect(await screen.findByText(/added web, but no task starts on it until root runs/)).toBeInTheDocument();
  const block = screen.getByLabelText("Commands for root");
  expect(block.tagName).toBe("PRE");
  expect(block.textContent).toBe(steps.join("\n"));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({ slug: "octo/app", alias: "web" });
  const seen = polls;
  await new Promise((r) => setTimeout(r, 60));
  expect(polls).toBe(seen);
});

test("the filter narrows the list; a stale list says so and a failed refresh is shown", async () => {
  const calls = mockApi({
    "GET /api/github/repos": (_body, url) =>
      url.searchParams.get("refresh") === "true"
        ? json({ detail: "GitHub could not be read: timed out" }, 502)
        : json({ ...REPOS, stale: true }),
  });
  renderPage(<AddRepo pollMs={10} />);
  await userEvent.click(screen.getByRole("button", { name: "Add repo" }));
  expect(await screen.findByText(/older list/)).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Filter"), "OLD");
  expect(screen.queryByRole("button", { name: /octo\/app/ })).toBeNull();
  expect(screen.getByRole("button", { name: /octo\/old/ })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Refresh list" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("GitHub could not be read");
  expect(calls.some((c) => c.path.includes("refresh=true"))).toBe(true);
  // The older list stays usable.
  expect(screen.getByRole("button", { name: /octo\/old/ })).toBeInTheDocument();
});

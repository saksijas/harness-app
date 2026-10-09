/*
 * LinearCard (M4L Task 12): Settings → Linear. Whether Linear is on, whom
 * the key signs in as, the last poll, backoff and errors, the fix line, the
 * repo mapping note and Poll now.
 *
 * Failure modes, written before the component:
 * 1. Linear off says nothing useful: it must say "Linear is off" and show the
 *    login command as copyable code (a `pre > code` that wraps).
 * 2. Linear off still offers Poll now (the route is a 409 then).
 * 3. Signed out (a key problem) hides the problem or its fix.
 * 4. last_error, skipped and the workspace come from Linear or its errors:
 *    they must render as text, never markup.
 * 5. Poll now can be pressed twice while a poll runs; its 409 ("a poll is
 *    running") is swallowed; its answer does not replace the card's status.
 * 6. A failing GET /api/linear raises an alert that hides other Settings
 *    alerts; it must stay a quiet line in the card.
 * 7. A field the API might add (a key, a fingerprint) is rendered because
 *    the card dumps the payload.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { linearOff, linearStatus, repo } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { LinearCard } from "./LinearCard";

const XSS = "<img src=x onerror=alert(1)>";

function card(): HTMLElement {
  return screen.getByRole("region", { name: "Linear" });
}

// Settings cards fit: the off hint put prose ("then restart the daemon")
// inside the code block, so a copied line did not run. Failure modes: the
// code block holds more than the command; the command lacks `--config
// <dir>`; the follow-up step is lost instead of shown as plain text; a
// server fix that has no follow-up is split or changed.
test("off: 'Linear is off', the login command alone as code, then plain text; no Poll now", async () => {
  mockApi({ "GET /api/linear": () => json(linearOff()) });
  renderPage(<LinearCard />);
  expect(
    await screen.findByText("Linear isn't connected. Connect it to start tasks from issues."),
  ).toBeInTheDocument();
  const manual = card().querySelector("details");
  expect(manual).not.toBeNull();
  expect(manual).not.toHaveAttribute("open");
  expect(manual?.querySelector("summary")).toHaveTextContent("Set up manually");
  expect(manual).toContainElement(card().querySelector("pre.command"));
  const command = within(card()).getByText("switchboard linear login --config <dir>");
  expect(command.tagName).toBe("CODE");
  expect(command.textContent).toBe("switchboard linear login --config <dir>");
  expect(command.parentElement?.tagName).toBe("PRE");
  expect(command.parentElement).toHaveClass("command");
  const after = within(card()).getByText("then restart the daemon.");
  expect(after.tagName).toBe("P");
  expect(after.closest("pre")).toBeNull();
  expect(card().querySelector("pre")?.textContent).not.toMatch(/restart/);
  expect(within(card()).queryByRole("button")).toBeNull();
});

test("off: a server fix that already names the config dir keeps it", async () => {
  mockApi({
    "GET /api/linear": () =>
      json({ ...linearOff(), fix: "switchboard linear login --config /etc/sb, then restart the daemon" }),
  });
  renderPage(<LinearCard />);
  const command = await within(card()).findByText("switchboard linear login --config /etc/sb");
  expect(command.tagName).toBe("CODE");
  expect(within(card()).getByText("then restart the daemon.")).toBeInTheDocument();
});

test("on and signed in: who, workspace, last poll, open deliveries", async () => {
  mockApi({
    "GET /api/linear": () => json({ ...linearStatus(), api_key: "lin_api_SECRET", fingerprint: "abcd" }),
  });
  renderPage(<LinearCard />);
  expect(await screen.findByText("Connected as Mustafa (Acme)")).toBeInTheDocument();
  expect(card()).toHaveTextContent("1 of 3 Linear deliveries open");
  expect(card()).toHaveTextContent("Last poll");
  expect(card()).toHaveTextContent("linear_team");
  expect(card()).not.toHaveTextContent("lin_api_SECRET");
  expect(card()).not.toHaveTextContent("abcd");
  expect(within(card()).getByRole("button", { name: "Poll now" })).toBeEnabled();
});

test("signed out: the problem and its fix command", async () => {
  mockApi({
    "GET /api/linear": () =>
      json(
        linearStatus({
          configured: true,
          signed_in: false,
          viewer: null,
          workspace: null,
          problem: "the Linear key was rejected",
          fix: "sudo -u switchboard switchboard linear login --config /etc/switchboard",
        }),
      ),
  });
  renderPage(<LinearCard />);
  expect(await screen.findByText("Linear isn't connected. Connect it to start tasks from issues.")).toBeInTheDocument();
  expect(card()).toHaveTextContent("the Linear key was rejected");
  const command = within(card()).getByText(
    "sudo -u switchboard switchboard linear login --config /etc/switchboard",
  );
  expect(command.tagName).toBe("CODE");
  // Never primary text: inside a closed "Set up manually" disclosure.
  const manual = command.closest("details");
  expect(manual).not.toBeNull();
  expect(manual).not.toHaveAttribute("open");
  expect(manual?.querySelector("summary")).toHaveTextContent("Set up manually");
});

test("errors, backoff, truncation and skipped issues render as text", async () => {
  mockApi({
    "GET /api/linear": () =>
      json(
        linearStatus({
          workspace: XSS,
          last_error: XSS,
          backoff_until: "2026-10-01T12:30:00+00:00",
          truncated: true,
          skipped: [XSS],
        }),
      ),
  });
  const { container } = renderPage(<LinearCard />);
  await screen.findByText(/Connected as Mustafa/);
  expect(container.querySelector("img")).toBeNull();
  expect(card().textContent?.split(XSS).length).toBe(4);
  expect(card()).toHaveTextContent("Backing off until");
  expect(card()).toHaveTextContent("The last poll did not see every issue");
});

test("Poll now: disabled while polling; the answer replaces the status", async () => {
  let release: (r: Response) => void = () => {};
  const calls = mockApi({
    "GET /api/linear": () => json(linearStatus({ last_error: "Linear is unavailable" })),
    "POST /api/linear/poll": () =>
      new Promise<Response>((resolve) => {
        release = resolve;
      }),
  });
  renderPage(<LinearCard />);
  const poll = await screen.findByRole("button", { name: "Poll now" });
  expect(card()).toHaveTextContent("Linear is unavailable");
  await userEvent.click(poll);
  await waitFor(() => expect(poll).toBeDisabled());
  await userEvent.click(poll);
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
  release(json(linearStatus({ viewer: "Mustafa M" })));
  expect(await screen.findByText("Connected as Mustafa M (Acme)")).toBeInTheDocument();
  expect(card()).not.toHaveTextContent("Linear is unavailable");
});

test("Poll now refused (409): the server's reason", async () => {
  mockApi({
    "GET /api/linear": () => json(linearStatus()),
    "POST /api/linear/poll": () =>
      json({ detail: "a Linear poll is running; try again shortly" }, 409),
  });
  renderPage(<LinearCard />);
  await userEvent.click(await screen.findByRole("button", { name: "Poll now" }));
  expect(await within(card()).findByRole("alert")).toHaveTextContent(
    "a Linear poll is running; try again shortly",
  );
});

test("a failing status read is a quiet line, not an alert", async () => {
  mockApi({ "GET /api/linear": () => json({ detail: "boom" }, 500) });
  renderPage(<LinearCard />);
  expect(await screen.findByText(/Linear status could not be read: boom/)).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(card()).not.toHaveTextContent("Connected");
});


// M4L final fixes (8, 9, 17, 18)
test("the repo -> team mapping table, as plain text", async () => {
  mockApi({
    "GET /api/linear": () => json(linearStatus()),
    "GET /api/repos": () =>
      json([
        repo({ alias: "app", linear_team: "ENG", linear_project: XSS }),
        repo({ alias: "api", linear_team: "OPS", linear_project: null }),
        repo({ alias: "docs" }),
      ]),
  });
  const { container } = renderPage(<LinearCard />);
  const table = await within(card()).findByRole("table", { name: "Repositories and Linear teams" });
  const rows = within(table).getAllByRole("row").map((r) => r.textContent);
  expect(rows).toEqual(["RepositoryTeamProject", `appENG${XSS}`, "apiOPSany"]);
  expect(container.querySelector("img")).toBeNull();
});

test("no repo mapped: says so and names repos.yaml", async () => {
  mockApi({
    "GET /api/linear": () => json(linearStatus()),
    "GET /api/repos": () => json([repo()]),
  });
  renderPage(<LinearCard />);
  expect(await within(card()).findByText(/No repository takes Linear issues yet/)).toBeInTheDocument();
  expect(within(card()).queryByRole("table")).toBeNull();
});

test("on comes from the API's `on`, not max_open", async () => {
  mockApi({ "GET /api/linear": () => json(linearStatus({ max_open: 0 })) });
  renderPage(<LinearCard />);
  expect(await screen.findByText("Connected as Mustafa (Acme)")).toBeInTheDocument();
  expect(within(card()).getByRole("button", { name: "Poll now" })).toBeEnabled();
});

test("issues waiting for a slot and the next poll are shown passively", async () => {
  mockApi({
    "GET /api/linear": () =>
      json(linearStatus({ waiting: 2, next_poll_at: "2026-10-01T12:31:00+00:00" })),
  });
  renderPage(<LinearCard />);
  await screen.findByText(/Connected as Mustafa/);
  expect(card()).toHaveTextContent("2 issues wait for a free slot");
  expect(card()).toHaveTextContent("Next poll 2026-10-01 12:31 (UTC)");
});

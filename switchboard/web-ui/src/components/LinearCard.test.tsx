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
import { linearOff, linearStatus } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { LinearCard } from "./LinearCard";

const XSS = "<img src=x onerror=alert(1)>";

function card(): HTMLElement {
  return screen.getByRole("region", { name: "Linear" });
}

test("off: 'Linear is off' and the login command as copyable code; no Poll now", async () => {
  mockApi({ "GET /api/linear": () => json(linearOff()) });
  renderPage(<LinearCard />);
  expect(await screen.findByText("Linear is off (linear_config_dir is not set)")).toBeInTheDocument();
  const command = within(card()).getByText("switchboard linear login, then restart the daemon");
  expect(command.tagName).toBe("CODE");
  expect(command.parentElement?.tagName).toBe("PRE");
  expect(command.parentElement).toHaveClass("command");
  expect(within(card()).queryByRole("button")).toBeNull();
});

test("on and signed in: who, workspace, last poll, open deliveries", async () => {
  mockApi({
    "GET /api/linear": () => json({ ...linearStatus(), api_key: "lin_api_SECRET", fingerprint: "abcd" }),
  });
  renderPage(<LinearCard />);
  expect(await screen.findByText("Linear: signed in as Mustafa (Acme)")).toBeInTheDocument();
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
  expect(await screen.findByText("Linear: not signed in")).toBeInTheDocument();
  expect(card()).toHaveTextContent("the Linear key was rejected");
  expect(
    within(card()).getByText("sudo -u switchboard switchboard linear login --config /etc/switchboard")
      .tagName,
  ).toBe("CODE");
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
  await screen.findByText(/Linear: signed in as Mustafa/);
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
  expect(await screen.findByText("Linear: signed in as Mustafa M (Acme)")).toBeInTheDocument();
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
});

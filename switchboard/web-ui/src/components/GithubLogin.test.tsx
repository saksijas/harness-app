/*
 * GithubLogin shows whether the daemon is signed in to GitHub (M3c github
 * login). The login itself is CLI-only: the token must never pass through
 * the web app.
 *
 * Failure modes, written before the component:
 * 1. Signed out, the page says nothing useful: the exact CLI command
 *    (`fix`, with its --config) must be shown, as text the operator can copy.
 * 2. Signed in, a stale fix or a "sign in" control is still shown.
 * 3. The page offers a login form or button (a token typed into, or passed
 *    through, the browser).
 * 4. A failing /api/github blanks Settings or raises an alert that hides the
 *    other sections' alerts; it must stay a quiet line in this section.
 * 5. A field the API might add (a token, a path) is rendered because the
 *    component dumps the whole payload; text is rendered as HTML.
 * 6. At phone width the long command widens the page (it must wrap).
 */
import { screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { GithubLogin } from "./GithubLogin";

const FIX = "sudo -u switchboard switchboard github login --config /etc/switchboard";

function section(): HTMLElement {
  return screen.getByRole("region", { name: "GitHub" });
}

test("signed in: the login name, no command and no controls", async () => {
  mockApi({
    "GET /api/github": () =>
      json({ configured: true, signed_in: true, login: "octo", fix: null, token: "gho_SECRET" }),
  });
  renderPage(<GithubLogin />);
  expect(await screen.findByText("Connected as @octo")).toBeInTheDocument();
  expect(section()).not.toHaveTextContent("github login");
  expect(section()).not.toHaveTextContent("gho_SECRET");
  expect(within(section()).queryByRole("button")).toBeNull();
  expect(within(section()).queryByRole("textbox")).toBeNull();
});

test("not signed in: the exact CLI command, as wrapping copyable text", async () => {
  mockApi({
    "GET /api/github": () =>
      json({ configured: true, signed_in: false, login: null, fix: FIX }),
  });
  renderPage(<GithubLogin />);
  expect(await screen.findByText("GitHub isn't connected. Connect it to add repositories and open pull requests.")).toBeInTheDocument();
  const command = within(section()).getByText(FIX);
  expect(command.tagName).toBe("CODE");
  expect(command.closest("pre")).toHaveClass("command");
  expect(section()).toHaveTextContent("in a terminal on the host");
  // Set up manually: a closed disclosure (failure mode: command visible by default).
  const details = command.closest("details");
  expect(details).not.toBeNull();
  expect(details).not.toHaveAttribute("open");
  expect(details?.querySelector("summary")).toHaveTextContent("Set up manually");
  expect(within(section()).queryByRole("button")).toBeNull();
  expect(within(section()).queryByRole("link")).toBeNull();
});

test("not configured: the command that also sets it up", async () => {
  const fix = "switchboard github login --config /home/me/sb, then restart the daemon";
  mockApi({
    "GET /api/github": () =>
      json({ configured: false, signed_in: false, login: null, fix }),
  });
  renderPage(<GithubLogin />);
  expect(await screen.findByText("GitHub isn't set up yet. Connect it to add repositories and open pull requests.")).toBeInTheDocument();
  expect(within(section()).getByText(fix)).toBeInTheDocument();
});

test("a failing endpoint is a quiet line, not an alert, and never says Connected", async () => {
  mockApi({ "GET /api/github": () => json({ detail: "boom" }, 500) });
  renderPage(<GithubLogin />);
  expect(await screen.findByText(/GitHub status could not be read/)).toBeInTheDocument();
  expect(section()).not.toHaveTextContent("Connected");
  expect(screen.queryByRole("alert")).toBeNull();
});

test("text from the server is never HTML", async () => {
  mockApi({
    "GET /api/github": () =>
      json({ configured: true, signed_in: true, login: "<b>octo</b>", fix: null }),
  });
  renderPage(<GithubLogin />);
  expect(await screen.findByText("Connected as @<b>octo</b>")).toBeInTheDocument();
  expect(section().querySelector("b")).toBeNull();
});

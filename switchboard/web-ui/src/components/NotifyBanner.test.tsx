/*
 * 086 T7: the shell's notification banner (spec §7, R48). Ways it can fail,
 * written first:
 * 1. it shows for `warn` or for info ("Telegram is off"): a false alarm;
 * 2. it hides on `fail`, or names a check that passes;
 * 3. its link goes somewhere other than Settings › Integrations;
 * 4. a failed health read shows a banner (or throws);
 * 5. a check's words are rendered as HTML.
 */
import { cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { NotifyBanner } from "./NotifyBanner";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const HOSTILE = "<img src=x onerror=alert(1)>";
const check = (id: string, status: string, words: string) => ({ id, status, words, since: null });
const health = (status: string, checks: ReturnType<typeof check>[]) => ({
  status,
  checks,
  last_test: null,
  job_last_run: "2026-11-12T10:00:00+00:00",
});

test("fail: the banner names the first failing check and links to Integrations", async () => {
  mockApi({
    "GET /api/notify/health": () =>
      json(
        health("fail", [
          check("configured", "ok", "Telegram is on"),
          check("reading", "ok", "Telegram replies are being read"),
          check("sending", "fail", `Telegram sends are failing (network)${HOSTILE}`),
          check("unsent", "fail", "2 notifications not sent for over 10 min"),
        ]),
      ),
  });
  renderPage(<NotifyBanner />);
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(
    `Notifications are not going out: Telegram sends are failing (network)${HOSTILE}.`,
  );
  expect(alert).not.toHaveTextContent("2 notifications");
  expect(alert.querySelector("img")).toBeNull();
  const link = screen.getByRole("link", { name: "Check them" });
  expect(link).toHaveAttribute("href", "/settings/integrations");
});

test.each([
  ["warn", health("warn", [check("rejected", "warn", "Telegram refused 1 message today")])],
  ["ok with Telegram off", health("ok", [check("configured", "info", "Telegram is off")])],
  ["ok", health("ok", [check("configured", "ok", "Telegram is on")])],
])("%s: no banner", async (_name, body) => {
  const calls = mockApi({ "GET /api/notify/health": () => json(body) });
  renderPage(<NotifyBanner />);
  await waitFor(() => expect(calls.some((c) => c.path === "/api/notify/health")).toBe(true));
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/Notifications are not going out/)).toBeNull();
});

test("a failed health read shows no banner", async () => {
  const calls = mockApi({ "GET /api/notify/health": () => json({ detail: "boom" }, 500) });
  renderPage(<NotifyBanner />);
  await waitFor(() => expect(calls.length).toBeGreaterThan(0));
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("alert")).toBeNull();
});

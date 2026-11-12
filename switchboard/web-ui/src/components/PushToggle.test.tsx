/*
 * 086 T8 (spec §5, R40): "Notify this device" in Settings › General. Ways it
 * can fail, written first:
 * 1. permission is asked without a tap (on render), or on iOS outside a Home
 *    Screen install (where it cannot work) instead of saying what to do;
 * 2. an unsupported browser or push off in the config shows a button that
 *    cannot work;
 * 3. the subscription Core gets is not the browser's (wrong endpoint or keys),
 *    or a refused POST leaves the browser subscribed anyway;
 * 4. "Stop notifying this device" leaves Core's row (no DELETE) or the
 *    browser's subscription;
 * 5. a denied permission or a failed call is swallowed.
 */
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { keyBytes } from "../api/push";
import { json, mockApi, renderPage } from "../test/utils";
import { PushToggle } from "./PushToggle";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const KEY = "BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U";
const ENDPOINT = "https://fcm.googleapis.com/fcm/send/device-token";
const CONFIG = { "GET /api/push/config": () => json({ enabled: true, vapid_public_key: KEY }) };
const ANDROID = "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36";
const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148";

function fakeSub() {
  return {
    endpoint: ENDPOINT,
    toJSON: () => ({ endpoint: ENDPOINT, keys: { p256dh: "p256dh-key", auth: "auth-secret" } }),
    unsubscribe: vi.fn(async () => true),
  };
}

/** A browser: its user agent, whether it is a Home Screen app, push support,
 * the subscription it already has, and the permission answer. */
function browser({
  ua = ANDROID,
  standalone = false,
  push = true,
  existing = null as ReturnType<typeof fakeSub> | null,
  permission = "granted" as NotificationPermission,
} = {}) {
  const made = fakeSub();
  const pushManager = {
    getSubscription: vi.fn(async () => existing),
    subscribe: vi.fn(async () => made),
  };
  const requestPermission = vi.fn(async () => permission);
  const nav: Record<string, unknown> = { userAgent: ua, platform: "Linux", maxTouchPoints: 5, standalone };
  if (push) nav.serviceWorker = { getRegistration: vi.fn(async () => ({ pushManager })) };
  vi.stubGlobal("navigator", nav);
  if (push) {
    vi.stubGlobal("PushManager", class {});
    vi.stubGlobal("Notification", { requestPermission, permission: "default" });
  } else {
    vi.stubGlobal("PushManager", undefined);
    // `"PushManager" in globalThis` must be false
    delete (globalThis as Record<string, unknown>).PushManager;
  }
  return { made, pushManager, requestPermission };
}

test("push off in the config: no button, says so", async () => {
  mockApi({});
  browser();
  renderPage(<PushToggle />);
  expect(await screen.findByText("Web push is not set up in the config file.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
});

test("unsupported browser: no button", async () => {
  mockApi(CONFIG);
  browser({ push: false });
  renderPage(<PushToggle />);
  expect(await screen.findByText("This browser cannot show notifications.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
});

test("iOS outside a Home Screen install: says what to do, never asks", async () => {
  mockApi(CONFIG);
  const b = browser({ ua: IPHONE, standalone: false });
  renderPage(<PushToggle />);
  expect(await screen.findByText("Add Switchboard to your Home Screen first.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
  expect(b.requestPermission).not.toHaveBeenCalled();
});

test("iOS installed: the button; asked only on the tap; Core gets the browser's subscription", async () => {
  const calls = mockApi({ ...CONFIG, "POST /api/push/subscribe": () => json({ id: "p_1" }, 201) });
  const b = browser({ ua: IPHONE, standalone: true });
  renderPage(<PushToggle />);
  const button = await screen.findByRole("button", { name: "Notify this device" });
  await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
  expect(b.requestPermission).not.toHaveBeenCalled();
  fireEvent.click(button);
  expect(await screen.findByText(/This device is notified/)).toBeInTheDocument();
  expect(b.requestPermission).toHaveBeenCalledTimes(1);
  const opts = b.pushManager.subscribe.mock.calls[0] as unknown as [PushSubscriptionOptionsInit];
  expect(opts[0].userVisibleOnly).toBe(true);
  expect(Array.from(opts[0].applicationServerKey as Uint8Array)).toEqual(Array.from(keyBytes(KEY)));
  const post = calls.find((c) => c.method === "POST");
  expect(post?.body).toEqual({ endpoint: ENDPOINT, keys: { p256dh: "p256dh-key", auth: "auth-secret" } });
  expect(screen.getByRole("button", { name: "Stop notifying this device" })).toBeInTheDocument();
});

test("subscribed: Stop drops the browser's subscription and Core's row", async () => {
  const existing = fakeSub();
  const calls = mockApi({ ...CONFIG, "DELETE /api/push/subscribe": () => new Response(null, { status: 204 }) });
  browser({ existing });
  renderPage(<PushToggle />);
  expect(await screen.findByText("On")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Stop notifying this device" }));
  expect(await screen.findByRole("button", { name: "Notify this device" })).toBeInTheDocument();
  expect(existing.unsubscribe).toHaveBeenCalledTimes(1);
  expect(calls.find((c) => c.method === "DELETE")?.body).toEqual({ endpoint: ENDPOINT });
});

test("permission denied: an error, no subscription, no POST", async () => {
  const calls = mockApi(CONFIG);
  const b = browser({ permission: "denied" });
  renderPage(<PushToggle />);
  const button = await screen.findByRole("button", { name: "Notify this device" });
  await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
  fireEvent.click(button);
  expect(await screen.findByText(/Notifications are blocked/)).toBeInTheDocument();
  expect(b.pushManager.subscribe).not.toHaveBeenCalled();
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("Core refuses the endpoint (422): an error, and the browser is unsubscribed again", async () => {
  mockApi({
    ...CONFIG,
    "POST /api/push/subscribe": () => json({ detail: "That endpoint is not a known push service." }, 422),
  });
  const b = browser();
  renderPage(<PushToggle />);
  const button = await screen.findByRole("button", { name: "Notify this device" });
  await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
  fireEvent.click(button);
  expect(await screen.findByText("That endpoint is not a known push service.")).toBeInTheDocument();
  expect(b.made.unsubscribe).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "Notify this device" })).toBeInTheDocument();
});

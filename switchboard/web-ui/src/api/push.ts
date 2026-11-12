// 086 T8 (spec §5, R39, R40): web push as a pointer. The server sends only
// "N need you" and the inbox link. This file asks the browser for a
// subscription (only from a tap: `subscribeDevice` is called from a click
// handler), sends it to Core, and drops it again. GET /api/push/config is 404
// while push is off in the config: `usePushConfig` then reads `null`.
import { useQuery } from "@tanstack/react-query";
import { ApiError, api, unwrap } from "./client";
import type { components } from "./schema";

export type PushConfig = components["schemas"]["PushConfigOut"];

export const pushKeys = { config: ["push", "config"] as const };

export const usePushConfig = () =>
  useQuery({
    queryKey: pushKeys.config,
    queryFn: async (): Promise<PushConfig | null> => {
      try {
        return await unwrap(api.GET("/api/push/config"));
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return null; // push is off
        throw e;
      }
    },
    staleTime: Infinity,
  });

/** What this browser can do: push, nothing, or (iOS outside a Home Screen
 * install) push only after "Add to Home Screen". */
export type PushSupport = "supported" | "unsupported" | "ios-install";

export function pushSupport(nav: Navigator = navigator, win: typeof globalThis = globalThis): PushSupport {
  const ios = /iPad|iPhone|iPod/.test(nav.userAgent) || (nav.platform === "MacIntel" && nav.maxTouchPoints > 1);
  const standalone = (nav as Navigator & { standalone?: boolean }).standalone === true;
  if (ios && !standalone) return "ios-install";
  if (!("serviceWorker" in nav) || !("PushManager" in win) || !("Notification" in win)) return "unsupported";
  return "supported";
}

/** The base64url VAPID public key as the bytes PushManager takes. */
export function keyBytes(base64url: string): Uint8Array<ArrayBuffer> {
  const b64 = base64url.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (base64url.length % 4)) % 4);
  const raw = atob(b64);
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

/** Thrown when the person said no (or the browser blocks the site). */
export class PushDenied extends Error {
  constructor() {
    super("Notifications are blocked for Switchboard in this browser's settings.");
  }
}

async function registration(): Promise<ServiceWorkerRegistration> {
  const reg = await navigator.serviceWorker.getRegistration("/app/");
  if (!reg) throw new Error("The app is still starting. Reload the page, then try again.");
  return reg;
}

/** This device's current subscription, without asking for anything. */
export async function currentSubscription(): Promise<PushSubscription | null> {
  const reg = await navigator.serviceWorker.getRegistration("/app/");
  return reg ? reg.pushManager.getSubscription() : null;
}

/** From a tap only: ask, subscribe, and tell Core. A refused POST drops the
 * browser's subscription again, so the two never disagree. */
export async function subscribeDevice(vapidPublicKey: string): Promise<PushSubscription> {
  const permission = await Notification.requestPermission();
  if (permission !== "granted") throw new PushDenied();
  const reg = await registration();
  const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(vapidPublicKey) });
  const raw = sub.toJSON();
  try {
    await unwrap(
      api.POST("/api/push/subscribe", {
        body: { endpoint: sub.endpoint, keys: { p256dh: raw.keys?.p256dh ?? "", auth: raw.keys?.auth ?? "" } },
      }),
    );
  } catch (e) {
    await sub.unsubscribe().catch(() => undefined);
    throw e;
  }
  return sub;
}

/** "Stop notifying this device": the browser's subscription and Core's row. */
export async function unsubscribeDevice(sub: PushSubscription): Promise<void> {
  const endpoint = sub.endpoint;
  await sub.unsubscribe();
  await unwrap(api.DELETE("/api/push/subscribe", { body: { endpoint } }));
}

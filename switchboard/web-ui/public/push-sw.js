/*
 * 086 T8 (spec §5, R37, R41): the service worker's one imported script
 * (workbox `importScripts` in vite.config.ts). It handles a push and a tap on
 * its notification, nothing else: no fetch handler, no caching
 * (scripts/check-sw.mjs refuses either).
 *
 * The payload is Declarative Web Push JSON from the daemon: a title, "N need
 * you" and the inbox URL, never task text. Safari 18.4+ shows it without this
 * script; elsewhere this shows the same JSON. A tap opens or focuses /app/.
 */
const INBOX = "/app/";

function sameOriginPath(url) {
  try {
    const u = new URL(url, self.location.origin);
    return u.origin === self.location.origin && u.pathname.startsWith(INBOX) ? u.href : INBOX;
  } catch {
    return INBOX;
  }
}

self.addEventListener("push", (event) => {
  let n = {};
  try {
    n = (event.data && event.data.json().notification) || {};
  } catch {
    n = {};
  }
  const title = typeof n.title === "string" ? n.title : "Switchboard";
  const body = typeof n.body === "string" ? n.body : "Something needs you";
  const badge = Number.parseInt(n.app_badge, 10);
  event.waitUntil(
    Promise.all([
      self.registration.showNotification(title, {
        body,
        tag: "needs-you",
        renotify: true,
        icon: "/app/icons/icon-192.png",
        data: { url: sameOriginPath(n.navigate) },
      }),
      Number.isFinite(badge) && self.navigator.setAppBadge ? self.navigator.setAppBadge(badge).catch(() => {}) : null,
    ]),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = sameOriginPath(event.notification.data && event.notification.data.url);
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      const open = windows.find((w) => new URL(w.url).pathname.startsWith(INBOX));
      if (open) return open.focus().then((w) => (w && "navigate" in w ? w.navigate(url) : w));
      return self.clients.openWindow(url);
    }),
  );
});

"""086 T8: web push as a pointer (spec §5, R36 to R41).

Off unless the config has a `push:` block (`PushConfig`) and the daemon got
SWITCHBOARD_VAPID_PRIVATE_KEY: `app.build` then makes one `Pusher`, binds it
to the Core (`bind`), mounts nothing new (the routes in `web/push_api.py` are
always in the schema and answer 404 while unbound) and registers the
`push_notify` job.

What a push says (R37): the title "Switchboard", the body "N need you" and
the inbox URL. Never a task title, agent text or an id. The payload is
Declarative Web Push JSON (`web_push: 8030`), which Safari 18.4+ shows
without the service worker; `push-sw.js` shows the same JSON elsewhere.

When it is sent (R38): `run_job`, every EVERY, sends when a blocking
interrupt item (`attention_store.blocking_since`) appeared since kv
`push.last_at`, at most one push per MIN_GAP (the items of the gap are
coalesced into the next push), and never while a dashboard stream is open
(the operator is looking; the items count as seen).

Where it goes (R39): only `https` endpoints on the push services' hosts
(`endpoint_allowed`), checked when a device subscribes and again before each
send. `httpx` with a 10 s timeout, no redirects and no proxy from the
environment. A 404 or 410 deletes the subscription; any other answer is
logged by status code only.

Secrets: the VAPID private key is never logged, returned or put in an
event. A subscription endpoint is a capability (whoever has it can push to
the device): logs and events name the subscription by its id only.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import http_ece
import httpx
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid02

from switchboard import attention_store
from switchboard.attention_store import Presence
from switchboard.config import PushConfig
from switchboard.core.models import PushSubscription
from switchboard.core.service import Core
from switchboard.core.store import iso

log = logging.getLogger(__name__)
# httpx logs each request URL at INFO: here that is a subscription endpoint
# (a capability), so never below WARNING, whichever entry point imports this
logging.getLogger("httpx").setLevel(logging.WARNING)

JOB = "push_notify"
EVERY = timedelta(seconds=30)
MIN_GAP = timedelta(minutes=2)
TIMEOUT = 10.0
# How long a push service keeps an undelivered push. The count goes stale,
# so an hour; the Topic replaces an undelivered older push with the newer.
TTL_SECONDS = 3600
TOPIC = "needs-you"
# The VAPID token's lifetime (RFC 8292: at most 24 h).
TOKEN_SECONDS = 12 * 3600

LAST_AT_KEY = "push.last_at"  # the newest item time the last push covered
COVERED_KEY = "push.covered"  # ids of the items at exactly LAST_AT
SENT_AT_KEY = "push.sent_at"  # when the last push went out (MIN_GAP)

TITLE = "Switchboard"

# R39: the push services' hosts. A new one is a one-line change.
EXACT_HOSTS = frozenset({"fcm.googleapis.com", "web.push.apple.com"})
SUFFIX_HOSTS = (".push.services.mozilla.com", ".notify.windows.com")
_PRINTABLE = re.compile(r"[\x21-\x7e]+")

# Tests put a local fake push service here (an httpx transport); None is the
# network.
TRANSPORT: httpx.AsyncBaseTransport | None = None


def endpoint_allowed(endpoint: str) -> bool:
    """An `https` URL on a known push service host, port 443, no user info,
    printable ASCII only (failure mode 8: no SSRF)."""
    if not isinstance(endpoint, str) or not _PRINTABLE.fullmatch(endpoint):
        return False
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower()
    if not _host_allowed(host):
        return False
    # The client must reach the same host the check saw.
    try:
        return httpx.URL(endpoint).host.lower() == host
    except (httpx.InvalidURL, ValueError):
        return False


def _host_allowed(host: str) -> bool:
    if host in EXACT_HOSTS:
        return True
    return any(host.endswith(s) and len(host) > len(s) for s in SUFFIX_HOSTS)


def body_words(n: int) -> str:
    return "1 needs you" if n == 1 else f"{n} need you"


def pointer(n: int, base_url: str) -> dict[str, Any]:
    """The payload (R37): the count and the inbox, nothing else."""
    return {
        "web_push": 8030,
        "notification": {
            "title": TITLE,
            "body": body_words(n),
            "navigate": f"{base_url.rstrip('/')}/app/",
            "lang": "en",
            "dir": "ltr",
            "silent": False,
            "app_badge": str(n),
        },
    }


def _b64url(raw: str) -> bytes:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


class PushKeyError(RuntimeError):
    """The VAPID private key is unreadable or not the config's public key.
    The message never carries the key."""


@dataclass
class Pusher:
    """The bound sender: the VAPID key pair, the contact and the base URL."""

    vapid: Vapid02
    public_key: str
    subject: str
    base_url: str

    @classmethod
    def from_settings(
        cls, push: PushConfig, private_key: str, *, base_url: str
    ) -> Pusher:
        try:
            vapid = Vapid02.from_string(private_key)
            raw = vapid.public_key.public_bytes(
                Encoding.X962, PublicFormat.UncompressedPoint
            )
        except Exception:
            raise PushKeyError(
                "SWITCHBOARD_VAPID_PRIVATE_KEY is not a P-256 private key"
                " (base64url raw or DER)"
            ) from None
        if raw != _b64url(push.vapid_public_key):
            raise PushKeyError(
                "SWITCHBOARD_VAPID_PRIVATE_KEY does not match push.vapid_public_key"
            )
        return cls(
            vapid=vapid,
            public_key=push.vapid_public_key,
            subject=push.subject,
            base_url=base_url,
        )

    def __repr__(self) -> str:  # never the key
        return f"Pusher(public_key={self.public_key!r})"

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            transport=TRANSPORT,
        )

    def encrypt(self, sub: PushSubscription, payload: dict[str, Any]) -> bytes:
        """RFC 8291 (aes128gcm) to the subscription's keys, a fresh sender
        key and salt per message."""
        return http_ece.encrypt(
            json.dumps(payload, separators=(",", ":")).encode(),
            salt=os.urandom(16),
            private_key=ec.generate_private_key(ec.SECP256R1()),
            dh=_b64url(sub.p256dh),
            auth_secret=_b64url(sub.auth),
            version="aes128gcm",
        )

    def headers(self, endpoint: str) -> dict[str, str]:
        parts = urlsplit(endpoint)
        signed = self.vapid.sign(
            {
                "aud": f"{parts.scheme}://{parts.hostname}",
                "sub": self.subject,
                "exp": int(time.time()) + TOKEN_SECONDS,
            }
        )
        return {
            "Authorization": signed["Authorization"],
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(TTL_SECONDS),
            "Urgency": "high",
            "Topic": TOPIC,
        }

    async def send(
        self,
        sub: PushSubscription,
        payload: dict[str, Any],
        client: httpx.AsyncClient | None = None,
    ) -> int | None:
        """POST one push. The status code, or None when the endpoint is
        refused or the request failed (logged by class name only)."""
        if not endpoint_allowed(sub.endpoint):
            log.warning("push: subscription %s is not on a push service host", sub.id)
            return None
        own = client is None
        http = client or self.client()
        try:
            body = self.encrypt(sub, payload)
            r = await http.post(
                sub.endpoint, content=body, headers=self.headers(sub.endpoint)
            )
            return r.status_code
        except Exception as exc:  # a bad key must not stop the other devices
            log.warning("push: subscription %s: %s", sub.id, type(exc).__name__)
            return None
        finally:
            if own:
                await http.aclose()


_BOUND: weakref.WeakKeyDictionary[Core, Pusher] = weakref.WeakKeyDictionary()


def bind(core: Core, pusher: Pusher | None) -> None:
    if pusher is None:
        _BOUND.pop(core, None)
    else:
        _BOUND[core] = pusher
        if core.get_kv(LAST_AT_KEY) is None:
            # the cursor starts now: items open before push was on are not new
            core.set_kv(LAST_AT_KEY, core.now())


def bound(core: Core) -> Pusher | None:
    """The Core's Pusher while push is on, else None (the routes 404)."""
    return _BOUND.get(core)


def _covered(core: Core) -> set[str]:
    raw = core.get_kv(COVERED_KEY)
    try:
        return set(json.loads(raw)) if raw else set()
    except (ValueError, TypeError):
        return set()


def new_items(core: Core) -> list[attention_store.Blocking]:
    """Blocking interrupts made since the last push's cursor and not
    covered by it."""
    last = core.get_kv(LAST_AT_KEY)
    at = datetime.fromisoformat(last) if last else None
    covered = _covered(core)
    return [i for i in attention_store.blocking_since(core, at) if i.id not in covered]


def _advance(
    core: Core, items: list[attention_store.Blocking], sent_at: str | None
) -> None:
    """Move the cursor past `items` (the newest one's time, and the ids made
    in that same second, so a later item of that second still counts)."""
    newest = max(i.created_at for i in items)
    ids = sorted(i.id for i in items if i.created_at == newest)
    if newest == core.get_kv(LAST_AT_KEY):
        ids = sorted(set(ids) | _covered(core))
    with core.tx():
        core.set_kv_tx(LAST_AT_KEY, newest)
        core.set_kv_tx(COVERED_KEY, json.dumps(ids))
        if sent_at is not None:
            core.set_kv_tx(SENT_AT_KEY, sent_at)


async def run_job(
    core: Core,
    now: datetime,
    *,
    presence: Presence,
    pusher: Pusher,
    count: Callable[[Core, datetime], int] | None = None,
) -> int:
    """One pass of `push_notify`. The number of pushes sent (devices)."""
    items = new_items(core)
    if not items:
        return 0
    if presence.watching():
        # R38: the operator is looking at the dashboard; these are seen
        _advance(core, items, None)
        return 0
    sent_at = core.get_kv(SENT_AT_KEY)
    if sent_at and now - datetime.fromisoformat(sent_at) < MIN_GAP:
        return 0  # coalesced into the push after the gap
    if count is None:
        from switchboard.inbox import needs_you_count

        def count(c: Core, at: datetime) -> int:
            return needs_you_count(c, now=at)

    n = count(core, now)
    subs = core.push_subscriptions()
    if n <= 0 or not subs:
        _advance(core, items, None)
        return 0
    payload = pointer(n, pusher.base_url)
    _advance(core, items, iso(now))  # before the sends: a slow one never repeats
    delivered = gone = failed = 0
    async with pusher.client() as client:
        for sub in subs:
            status = await pusher.send(sub, payload, client)
            if status in (404, 410):
                core.delete_push_subscription(sub.endpoint, reason=f"http {status}")
                gone += 1
            elif status is not None and 200 <= status < 300:
                delivered += 1
            else:
                failed += 1
                if status is not None:
                    log.warning("push: subscription %s answered %s", sub.id, status)
    core.record_event(
        "push", JOB, "push.sent", count=n, delivered=delivered, gone=gone, failed=failed
    )
    return delivered

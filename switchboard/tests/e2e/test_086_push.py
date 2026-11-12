"""086 §5: web push as a pointer (T8, R36 to R41).

The real daemon (P2World: manual tasks on the Claude fake ask decision
questions through the real RunManager path, the real job runner on the
world's clock), the real `/api/push/*` routes and the real `push_notify` job.
The fake stays at the boundary: a local fake push service (an httpx
transport in place of the network) that checks the VAPID signature against
the config's public key and decrypts each body (`http_ece`) with the test
device's own key pair, as a browser would.

The ways this fails, written before the code (spec §5's 7 to 11, and T8's):
1. push is on without being configured: a route answers or the job runs;
2. the push leaks a task title, agent text or an id (in the body or the
   headers) to the push service or the lock screen;
3. an endpoint off the push services' hosts (http, a private address, a
   look-alike host, user info, another port) is accepted: the daemon as an
   SSRF client;
4. a burst of questions makes a burst of pushes (no coalescing, no gap);
5. a dead subscription (410) is retried forever;
6. the operator is looking at the dashboard and still gets buzzed;
7. the VAPID private key or an endpoint reaches a log line, an event or a
   response; a wrong key starts the daemon anyway.

Each test owns one world and writes `push_086.e2e.json` (`worlds.<name>`).
"""

import base64
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import http_ece
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid02

from switchboard.config import VAPID_PRIVATE_KEY_ENV
from switchboard.core import web_push
from switchboard.core.store import iso
from tests.e2e import m4_harness
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "push_086"
FCM = "https://fcm.googleapis.com/fcm/send/device-a-token"
MOZ = "https://updates.push.services.mozilla.com/wpush/v2/device-b-token"
TITLE = "Rename the flux capacitor"
SUBJECT = "mailto:ops@example.com"
QUESTION = "Ship the flux rename today?"


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def point(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


# The daemon's VAPID key pair (the operator's `switchboard.yaml` and env).
VAPID = ec.generate_private_key(ec.SECP256R1())
VAPID_PRIVATE = b64(VAPID.private_numbers().private_value.to_bytes(32, "big"))
VAPID_PUBLIC = b64(point(VAPID))


class Device:
    """A browser's subscription: its own ECDH key and auth secret."""

    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)

    def body(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": b64(point(self.key)), "auth": b64(self.auth)},
        }

    def decrypt(self, content: bytes) -> dict:
        return json.loads(
            http_ece.decrypt(
                content,
                private_key=self.key,
                auth_secret=self.auth,
                version="aes128gcm",
            )
        )


def jwt_claims(auth: str) -> dict:
    """The claims of `vapid t=<jwt>,k=<key>` (the signature is checked apart)."""
    token = auth.split("t=", 1)[1].split(",", 1)[0]
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


class FakePushService:
    """The push services, local: every POST is checked, decrypted for its
    device and answered with that device's status (201 unless set)."""

    def __init__(self, devices: list[Device]) -> None:
        self.devices = {d.endpoint: d for d in devices}
        self.status: dict[str, int] = {}
        self.got: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        device = self.devices[url]
        auth = request.headers["authorization"]
        assert Vapid02.verify(auth), "the VAPID signature does not verify"
        assert auth.rsplit("k=", 1)[1] == VAPID_PUBLIC, "not the config's key"
        claims = jwt_claims(auth)
        origin = f"{request.url.scheme}://{request.url.host}"
        assert claims["aud"] == origin, claims
        assert claims["sub"] == SUBJECT, claims
        assert 0 < claims["exp"] - time.time() <= 24 * 3600, claims
        self.got.append(
            {
                "host": request.url.host,
                "headers": {
                    k: request.headers[k]
                    for k in ("content-encoding", "ttl", "urgency", "topic")
                },
                "raw_headers": dict(request.headers),
                "body": request.content,
                "payload": device.decrypt(request.content),
            }
        )
        return httpx.Response(self.status.get(url, 201))


class PushWorld(P2World):
    """P2World with the operator's `push:` block and the VAPID key in the
    daemon's environment (`push=False`: neither)."""

    def __init__(self, tmp_path: Path, monkeypatch: Any, *, push: bool) -> None:
        # one run per question, each on its own account (max_runs 1)
        accounts = (*(f"claude-{c}" for c in "abcdefgh"), "codex-a")
        super().__init__(tmp_path, monkeypatch, orchestrator=False, accounts=accounts)
        self.push = push
        self.vapid_private = VAPID_PRIVATE
        self.edit_settings(max_concurrent_runs=10)
        if push:
            self.edit_settings(
                push={
                    "vapid_public_key": VAPID_PUBLIC,
                    "subject": "mailto:ops@example.com",
                }
            )

    def start(self) -> Any:
        real = m4_harness.build
        env = {VAPID_PRIVATE_KEY_ENV: self.vapid_private} if self.push else {}

        def build(*args: Any, **kwargs: Any) -> Any:
            return real(*args, **{**kwargs, "environ": dict(env)})

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]


# --- helpers (this file's own; the harness is not edited) --------------------


def manual_task(w: P2World, title: str) -> tuple[str, str]:
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "body": f"{title}.", "start": True},
    )
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]

    def running() -> str | None:
        runs = w.call(w.core.list_runs)
        live = [x for x in runs if x.task_id == task_id and x.status == "running"]
        return live[0].id if live else None

    return task_id, w.wait(running, f"the run of {title}")


def ask(w: P2World, run_id: str, question: str) -> str:
    body = {
        "questions": [
            {
                "question": question,
                "options": [{"label": "yes"}, {"label": "no"}],
                "multiSelect": False,
            }
        ]
    }
    w.call(lambda: w.fake("claude").ask(run_id, "decision", body))

    def pending() -> str | None:
        q = w.call(w.core.pending_question_for, run_id)
        return q.id if q is not None else None

    return w.wait(pending, f"question {question!r}")


def blocking_item(w: P2World, qid: str) -> dict:
    return w.wait(
        lambda: next(
            iter(
                w.rows(
                    "SELECT decision, blocking, seeded FROM attention_items"
                    " WHERE key = ?",
                    f"question:{qid}",
                )
            ),
            None,
        ),
        "the question's attention item",
    )


def job_ran(w: P2World) -> None:
    """Advance 30 s (one job period) and wait for that run to finish."""
    w.tick(seconds=30)
    stamp = iso(w.clock.now)
    w.wait(
        lambda: w.call(w.core.get_kv, f"jobs.{web_push.JOB}.last_run") == stamp,
        "the push_notify run at the new time",
    )


def open_stream(w: P2World) -> Any:
    """A dashboard stream (the generator `/api/events/stream` serves) up to
    its `hello`: the operator is looking."""
    body = w.app.state.streams.stream(None)

    async def hello() -> None:
        for _ in range(2):
            frame = await anext(body)
            if frame.startswith("event: hello\n"):
                return
        raise AssertionError("the stream sent no hello frame")

    w.call(hello)
    return body


def subs(w: P2World) -> int:
    return w.rows("SELECT COUNT(*) AS n FROM push_subscriptions")[0]["n"]


def push_events(w: P2World) -> list[dict]:
    rows = w.rows(
        "SELECT kind, data_json FROM events WHERE subject_type = 'push' ORDER BY id"
    )
    return [{"kind": r["kind"], **json.loads(r["data_json"] or "{}")} for r in rows]


# --- push off: nothing answers, nothing runs ---------------------------------


def test_push_off_by_default(tmp_path, monkeypatch):
    w = PushWorld(tmp_path, monkeypatch, push=False)
    w.start()
    try:
        device = Device(FCM)
        got = {
            "config": w.api("GET", "/api/push/config").status_code,
            "subscribe": w.api(
                "POST", "/api/push/subscribe", device.body()
            ).status_code,
            "unsubscribe": w.client.request(
                "DELETE",
                "/api/push/subscribe",
                headers=m4_harness.H,
                json={"endpoint": FCM},
            ).status_code,
        }
        assert got == {"config": 404, "subscribe": 404, "unsubscribe": 404}, got
        jobs = sorted(w.app.state.jobs._jobs)
        assert web_push.JOB not in jobs and "notify_watch" in jobs, jobs
        assert web_push.bound(w.core) is None
        w.tick(seconds=30)
        assert w.call(w.core.get_kv, f"jobs.{web_push.JOB}.last_run") is None
        assert subs(w) == 0
        w.record(
            "1 push off: every route 404, no push_notify job",
            routes=got,
            job_registered=web_push.JOB in jobs,
            subscriptions=subs(w),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "off")


def test_a_wrong_vapid_key_refuses_startup(tmp_path, monkeypatch):
    w = PushWorld(tmp_path, monkeypatch, push=True)
    other = ec.generate_private_key(ec.SECP256R1())
    wrong = b64(other.private_numbers().private_value.to_bytes(32, "big"))
    w.vapid_private = wrong
    with pytest.raises(RuntimeError) as err:
        w.start()
    assert wrong not in str(err.value) and VAPID_PRIVATE not in str(err.value)
    assert "does not match push.vapid_public_key" in str(err.value)
    assert w.client is None


# --- push on: the allowlist, one pointer, coalescing, 410, presence ----------


def test_push_on_pointer_coalesce_gone_and_presence(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    a, b = Device(FCM), Device(MOZ)
    service = FakePushService([a, b])
    monkeypatch.setattr(web_push, "TRANSPORT", httpx.MockTransport(service.handle))
    w = PushWorld(tmp_path, monkeypatch, push=True)
    w.start()
    try:
        r = w.api("GET", "/api/push/config")
        assert r.status_code == 200, r.text
        assert r.json() == {"enabled": True, "vapid_public_key": VAPID_PUBLIC}
        assert web_push.JOB in w.app.state.jobs._jobs

        # (3) only https endpoints on the push services' hosts
        refused = {
            "http": "http://fcm.googleapis.com/fcm/send/x",
            "private host": "https://10.0.0.7/push/x",
            "localhost": "https://localhost/push/x",
            "look-alike": "https://fcm.googleapis.com.evil.example/x",
            "bare suffix": "https://push.services.mozilla.com/x",
            "user info": "https://evil@fcm.googleapis.com/x",
            "other port": "https://fcm.googleapis.com:8443/x",
            "backslash": "https://evil.example\\@fcm.googleapis.com/x",
        }
        codes = {}
        for name, endpoint in refused.items():
            body = {**a.body(), "endpoint": endpoint}
            codes[name] = w.api("POST", "/api/push/subscribe", body).status_code
        assert set(codes.values()) == {422}, codes
        assert subs(w) == 0
        ok = [w.api("POST", "/api/push/subscribe", d.body()) for d in (a, b)]
        assert [x.status_code for x in ok] == [201, 201], [x.text for x in ok]
        assert all(FCM not in x.text and MOZ not in x.text for x in ok)
        assert subs(w) == 2
        w.record(
            "1 push on: config has the public key; refused endpoints 422; two devices",
            refused=codes,
            subscribed=[x.status_code for x in ok],
            subscriptions=subs(w),
        )

        # at most 20 devices: the 21st is refused, a known one still refreshes
        extra = [Device(f"{FCM}-extra-{n}") for n in range(18)]
        for d in extra:
            assert w.api("POST", "/api/push/subscribe", d.body()).status_code == 201
        full = w.api("POST", "/api/push/subscribe", Device(f"{FCM}-21st").body())
        refresh = w.api("POST", "/api/push/subscribe", a.body())
        assert full.status_code == 422, full.text
        assert refresh.status_code == 201, refresh.text
        assert subs(w) == 20
        for d in extra:
            gone = w.client.request(
                "DELETE",
                "/api/push/subscribe",
                headers=m4_harness.H,
                json={"endpoint": d.endpoint},
            )
            assert gone.status_code == 204, gone.text
        assert subs(w) == 2
        w.record(
            "1b 20 devices: a 21st is 422, a known one refreshes (201)",
            twenty_first=full.status_code,
            detail=full.json()["detail"],
            refresh=refresh.status_code,
            subscriptions_after=subs(w),
        )

        # (3) a row saved before the allowlist (Core only asks for https):
        # skipped at send time, never POSTed (the fake would raise on it)
        stale = Device("https://10.0.0.7/push/stale-token")
        w.call(
            w.core.save_push_subscription,
            stale.endpoint,
            stale.body()["keys"]["p256dh"],
            stale.body()["keys"]["auth"],
        )

        # a bad key (65 bytes, not a P-256 point): 422 at subscribe; a row
        # that got in anyway (inserted directly) must not stop the others
        bad = Device(f"{FCM}-bad").body()
        bad["keys"] = {**bad["keys"], "p256dh": b64(b"\x04" + b"\x01" * 64)}
        bad_code = w.api("POST", "/api/push/subscribe", bad).status_code
        assert bad_code == 422, bad_code
        w.call(
            w.core.conn.execute,
            "INSERT INTO push_subscriptions (id, endpoint, p256dh, auth,"
            " created_at) VALUES ('pbad', ?, ?, ?, '2000-01-01T00:00:00Z')",
            (bad["endpoint"], bad["keys"]["p256dh"], bad["keys"]["auth"]),
        )
        w.record(
            "1c a bad p256dh: 422 at subscribe; a stored one is skipped at send",
            subscribe=bad_code,
        )

        # (2) a blocking question: one push per device, a pointer only
        job_ran(w)  # nothing new yet
        assert service.got == []
        task, run = manual_task(w, TITLE)
        qid = ask(w, run, QUESTION)
        item = blocking_item(w, qid)
        assert item == {"decision": "interrupt", "blocking": 1, "seeded": 0}, item
        job_ran(w)
        assert len(service.got) == 2, service.got
        payloads = [g["payload"] for g in service.got]
        assert (
            payloads[0]
            == payloads[1]
            == web_push.pointer(1, w.config.settings.base_url)
        )
        sent = service.got[0]
        plain = json.dumps(sent["payload"])
        everything = plain + json.dumps(sent["raw_headers"])
        for secret in (TITLE, "flux", QUESTION, task, run, qid):
            assert secret not in everything, secret
        assert sent["body"].find(TITLE.encode()) == -1  # encrypted on the wire
        w.record(
            "2 a blocking question: one push per device, the pointer only",
            item=item,
            hosts=[g["host"] for g in service.got],
            headers=sent["headers"],
            payload=sent["payload"],
            title_absent=True,
            stale_row_posted=any(g["host"] == "10.0.0.7" for g in service.got),
        )
        w.call(w.core.delete_push_subscription, stale.endpoint, reason="test")
        w.call(w.core.delete_push_subscription, bad["endpoint"], reason="test")

        # (4) three questions inside 30 s, inside the 2 min gap: no push
        # until the gap ends, then one push (per device) for all three
        service.got.clear()
        for n in range(3):
            _, r2 = manual_task(w, f"Second wave {n}")
            blocking_item(w, ask(w, r2, f"Go ahead with wave {n}?"))
        for _ in range(3):  # 30, 60 and 90 s after the first push
            job_ran(w)
            assert service.got == []
        job_ran(w)  # 120 s: the gap is over
        assert len(service.got) == 2, service.got
        body = service.got[0]["payload"]["notification"]["body"]
        assert body == "4 need you", body
        job_ran(w)  # nothing new since: no push
        assert len(service.got) == 2
        w.record(
            "3 three questions in 30 s, 2 min gap: one coalesced push",
            pushes_per_device=1,
            body=body,
        )

        # (5) device b is gone (410): its row is deleted, not retried
        service.got.clear()
        service.status[MOZ] = 410
        for _ in range(4):
            job_ran(w)  # past the gap
        _, r3 = manual_task(w, "Third wave")
        blocking_item(w, ask(w, r3, "Third wave go?"))
        job_ran(w)
        hosts = [g["host"] for g in service.got]
        assert hosts == ["fcm.googleapis.com", "updates.push.services.mozilla.com"]
        assert subs(w) == 1
        gone = [e for e in push_events(w) if e.get("reason", "").startswith("http")]
        assert gone == [{"kind": "push.unsubscribed", "reason": "http 410"}], gone
        service.got.clear()
        for _ in range(4):
            job_ran(w)
        _, r4 = manual_task(w, "Fourth wave")
        blocking_item(w, ask(w, r4, "Fourth wave go?"))
        job_ran(w)
        assert [g["host"] for g in service.got] == ["fcm.googleapis.com"]
        w.record(
            "4 a 410: the subscription deleted, the next push skips it",
            subscriptions=subs(w),
            unsubscribed=gone,
            next_push_hosts=[g["host"] for g in service.got],
        )

        # (6) a dashboard stream is open: no push; the item counts as seen
        service.got.clear()
        for _ in range(4):
            job_ran(w)
        stream = open_stream(w)
        _, r5 = manual_task(w, "Fifth wave")
        blocking_item(w, ask(w, r5, "Fifth wave go?"))
        job_ran(w)
        assert service.got == []
        w.call(stream.aclose)
        job_ran(w)
        assert service.got == []  # seen on the dashboard: no late buzz
        w.record(
            "5 a connected stream: no push, and none after it closes",
            pushes=len(service.got),
        )

        # the operator stops this device: 204, the row is gone
        r = w.client.request(
            "DELETE",
            "/api/push/subscribe",
            headers=m4_harness.H,
            json={"endpoint": FCM},
        )
        assert r.status_code == 204, r.text
        assert subs(w) == 0

        # (7) neither the private key nor an endpoint in any log line or event
        lines = "\n".join(rec.getMessage() for rec in caplog.records)
        events = json.dumps(
            w.rows("SELECT subject_id, data_json FROM events"), default=str
        )
        for secret in (
            VAPID_PRIVATE,
            FCM,
            MOZ,
            stale.endpoint,
            "device-a-token",
            "device-b-token",
        ):
            assert secret not in lines, secret
            assert secret not in events, secret
        w.record(
            "6 Stop notifying: 204, no row; no key or endpoint in logs or events",
            unsubscribe=r.status_code,
            subscriptions=subs(w),
            events=[e["kind"] for e in push_events(w)],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "on")


# --- enabling push: items open before it was on are not "new" ---------------


def test_the_first_push_ignores_items_open_before_enabling(tmp_path, monkeypatch):
    a = Device(FCM)
    service = FakePushService([a])
    monkeypatch.setattr(web_push, "TRANSPORT", httpx.MockTransport(service.handle))
    w = PushWorld(tmp_path, monkeypatch, push=True)
    w.start()
    try:
        pusher = web_push.bound(w.core)
        assert w.api("POST", "/api/push/subscribe", a.body()).status_code == 201
        # push was off (no cursor), a question was already waiting
        real_job = web_push.run_job

        async def off(*args: Any, **kwargs: Any) -> int:
            return 0

        monkeypatch.setattr(web_push, "run_job", off)
        web_push.bind(w.core, None)
        w.call(w.core.set_kv, web_push.LAST_AT_KEY, None)
        _, run = manual_task(w, "Old question task")
        blocking_item(w, ask(w, run, "An old question?"))
        w.tick(seconds=5)
        monkeypatch.setattr(web_push, "run_job", real_job)
        w.call(web_push.bind, w.core, pusher)  # push turned on now
        cursor = w.call(w.core.get_kv, web_push.LAST_AT_KEY)
        assert cursor is not None
        job_ran(w)
        assert service.got == []
        # a question made after enabling still pushes
        w.tick(seconds=130)
        _, run2 = manual_task(w, "New question task")
        blocking_item(w, ask(w, run2, "A new question?"))
        job_ran(w)
        assert len(service.got) == 1
        assert service.got[0]["payload"]["notification"]["body"] == "2 need you"
        w.record(
            "7 old open items do not push on enabling; a new one does",
            pushes_after_enabling=0,
            pushes_after_new_question=len(service.got),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "enable_cursor")

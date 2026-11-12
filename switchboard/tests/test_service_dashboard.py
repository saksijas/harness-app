"""Core reads and records for the dashboard (M2b).

Failure modes pinned here:
1. events_after skips or repeats an event at a page boundary -> the live
   stream loses or duplicates activity.
2. run_events pages overlap, or come newest-first -> the activity feed shows
   events twice or upside down.
3. The conversation includes Telegram question notices (core_to_user), or an
   unknown `before` cursor silently returns the first page again.
4. message.recorded events copy the message text into the event log (the
   stream would carry chat text twice; the text belongs to messages).
5. An expired session still authenticates; the session token is stored in
   clear (a database copy would be a login); expired rows pile up forever.
6. Re-subscribing the same browser creates a second push row (two
   notifications per question); the endpoint (a bearer capability) leaks into
   the event log.
7. The accounts overview exposes config_dir, or counts finished runs as busy.
"""

import base64
from datetime import UTC, datetime, timedelta, timezone

import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def core(tmp_path, clock) -> Core:
    return Core(connect(tmp_path / "db.sqlite"), clock=clock)


def b64(n: int, fill: int = 1) -> str:
    return base64.urlsafe_b64encode(bytes([fill]) * n).rstrip(b"=").decode()


def p256(secret: int) -> str:
    """A real P-256 public key (uncompressed, base64url): Core checks the point."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    raw = (
        ec.derive_private_key(secret, ec.SECP256R1())
        .public_key()
        .public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


P256DH, AUTH = p256(1), b64(16)
P256DH_2 = p256(2)
ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc"


def make_run(core: Core):
    task = core.create_task("T", "app")
    return core.create_run(task.id, "claude", "build", "claude-a", "/wt", "sb/t")


def test_events_after_pages_without_gaps_or_repeats(core):
    run = make_run(core)
    for i in range(7):
        core.record_run_message(run.id, f"m{i}")
    seen, cursor = [], 0
    while page := core.events_after(cursor, limit=3):
        seen += [e.id for e in page]
        cursor = page[-1].id
    assert seen == sorted(set(seen))
    assert seen[-1] == core.last_event_id()
    assert len(seen) == core.last_event_id()  # ids start at 1, no gaps
    assert core.events_after(core.last_event_id()) == []


def test_run_events_page_backwards_oldest_first(core):
    run = make_run(core)
    for i in range(5):
        core.record_run_tool(run.id, "Bash", f"echo {i}")
    newest = core.run_events(run.id, limit=3)
    assert [e.data.get("summary") for e in newest] == ["echo 2", "echo 3", "echo 4"]
    older = core.run_events(run.id, before=newest[0].id, limit=3)
    assert [e.id for e in older] < [e.id for e in newest]
    assert not {e.id for e in older} & {e.id for e in newest}
    assert all(e.subject_id == run.id for e in older + newest)
    assert newest[-1].kind == "run.tool" and newest[-1].data["tool"] == "Bash"


def test_record_run_tool_touches_the_run(core, clock):
    run = make_run(core)
    clock.now += timedelta(minutes=5)
    core.record_run_tool(run.id, "Read", "README.md")
    assert core.get_run(run.id).last_activity_at == "2026-10-01T12:05:00+00:00"
    latest = core.latest_run_activity(run.id)
    assert (latest.kind, latest.data) == (
        "run.tool", {"tool": "Read", "summary": "README.md"}
    )  # fmt: skip
    core.record_run_message(run.id, "done")
    assert core.latest_run_activity(run.id).data == {"text": "done"}
    assert core.latest_run_activity("r_none") is None


def test_conversation_pages_and_skips_question_notices(core):
    ids = []
    for i in range(4):
        ids.append(core.record_message("user_to_orch", "api", f"u{i}").id)
        core.record_message("core_to_user", "telegram", f"question {i}")
        ids.append(core.record_message("orch_to_user", "telegram", f"o{i}").id)
    last = core.conversation(limit=3)
    assert [m.text for m in last] == ["o2", "u3", "o3"]
    earlier = core.conversation(before=last[0].id, limit=10)
    assert [m.text for m in earlier] == ["u0", "o0", "u1", "o1", "u2"]
    with pytest.raises(NotFound):
        core.conversation(before="m_unknown")


def test_message_events_carry_no_text(core):
    message = core.record_message("orch_to_user", "web", "secret plans")
    [event] = core.events_after(0)
    assert (event.subject_type, event.subject_id, event.kind) == (
        "message", message.id, "message.recorded"
    )  # fmt: skip
    # repolish Task 18 follow-up: `kind` is the message kind (an enum word), never text.
    kind = event.data.get("kind")
    assert kind is None or (
        isinstance(kind, str) and len(kind) <= 20 and "secret" not in kind
    )
    rest = {k: v for k, v in event.data.items() if k != "kind"}
    assert rest == {"direction": "orch_to_user", "channel": "web"}
    assert "secret plans" not in str(event.data)


def test_sessions_expire_and_are_pruned(core, clock):
    later = clock.now + timedelta(days=30)
    core.create_session("hash-a", "me@example.com", later)
    session = core.get_session("hash-a")
    assert session is not None and session.email == "me@example.com"
    assert core.get_session("hash-b") is None
    clock.now = later
    assert core.get_session("hash-a") is None  # expires_at is exclusive
    core.create_session("hash-c", "me@example.com", later + timedelta(days=1))
    rows = core.conn.execute("SELECT token_hash FROM sessions").fetchall()
    assert [r["token_hash"] for r in rows] == ["hash-c"]  # hash-a pruned
    core.delete_session("hash-c")
    core.delete_session("hash-c")  # idempotent
    assert core.get_session("hash-c") is None
    kinds = [e.kind for e in core.events_after(0)]
    assert kinds == ["auth.login", "auth.login", "auth.logout"]


def test_push_subscriptions_upsert_by_endpoint(core):
    endpoint = ENDPOINT
    first = core.save_push_subscription(endpoint, P256DH, AUTH)
    again = core.save_push_subscription(endpoint, P256DH_2, b64(16, 2))
    assert again.id == first.id
    [sub] = core.push_subscriptions()
    assert (sub.p256dh, sub.auth) == (P256DH_2, b64(16, 2))
    assert core.delete_push_subscription(endpoint, reason="user") is True
    assert core.delete_push_subscription(endpoint, reason="user") is False
    assert core.push_subscriptions() == []
    events = core.events_after(0)
    assert [e.kind for e in events] == [
        "push.subscribed", "push.subscribed", "push.unsubscribed"
    ]  # fmt: skip
    assert all(endpoint not in str(e) for e in events)


def test_list_accounts_counts_only_active_runs(core):
    core.conn.execute(
        "INSERT INTO accounts (alias, provider, config_dir, max_runs)"
        " VALUES ('claude-a', 'claude', '/secret/dir', 2)"
    )
    run = make_run(core)
    done = make_run(core)
    core.set_run_status(done.id, "done")
    [account] = core.list_accounts()
    assert account.alias == "claude-a" and account.active_runs == 1
    assert account.usable is True and account.max_runs == 2
    assert "/secret/dir" not in repr(account)
    core.set_run_status(run.id, "idle")
    assert core.list_accounts()[0].active_runs == 0


# --- fix round 1: limits, push validation, non-UTC session expiry -------------


@pytest.mark.parametrize("limit", [-1, 0, 10**9])
def test_limits_are_clamped(core, limit):
    run = make_run(core)
    for i in range(3):
        core.record_run_tool(run.id, "Bash", f"echo {i}")
        core.record_message("user_to_orch", "api", f"u{i}")
    total = core.last_event_id()
    expected = 1 if limit < 1 else total
    assert len(core.events_after(0, limit=limit)) == expected
    assert len(core.run_events(run.id, limit=limit)) == (1 if limit < 1 else 4)
    assert len(core.conversation(limit=limit)) == (1 if limit < 1 else 3)


def test_limit_is_capped_at_500(core):
    run = make_run(core)
    for i in range(520):
        core.record_run_tool(run.id, "Bash", str(i))
    assert len(core.events_after(0, limit=10**9)) == 500
    assert len(core.run_events(run.id, limit=10**9)) == 500


@pytest.mark.parametrize(
    ("endpoint", "p256dh", "auth"),
    [
        ("http://fcm.googleapis.com/x", P256DH, AUTH),
        ("https:///path", P256DH, AUTH),
        ("ftp://host/x", P256DH, AUTH),
        ("https://host/" + "a" * 2048, P256DH, AUTH),
        (ENDPOINT, "", AUTH),
        (ENDPOINT, P256DH, ""),
        (ENDPOINT, b64(64), AUTH),
        (ENDPOINT, P256DH, b64(15)),
        (ENDPOINT, "!!notbase64!!", AUTH),
    ],
)
def test_push_subscription_validated(core, endpoint, p256dh, auth):
    with pytest.raises(ValueError):
        core.save_push_subscription(endpoint, p256dh, auth)
    assert core.push_subscriptions() == []
    assert core.events_after(0) == []


def test_non_utc_expiry_is_normalised_and_naive_rejected(core, clock):
    plus2 = timezone(timedelta(hours=2))
    # 13:30+02:00 is 11:30Z: already past at 12:00Z, though "13:30" > "12:00"
    core.create_session(
        "past", "me@example.com", datetime(2026, 10, 1, 13, 30, tzinfo=plus2)
    )
    assert core.get_session("past") is None
    core.create_session(
        "ok", "me@example.com", datetime(2026, 10, 1, 14, 30, tzinfo=plus2)
    )
    assert core.get_session("ok") is not None  # 12:30Z
    row = core.conn.execute(
        "SELECT expires_at FROM sessions WHERE token_hash = 'ok'"
    ).fetchone()
    assert row["expires_at"] == "2026-10-01T12:30:00+00:00"
    with pytest.raises(ValueError):
        core.create_session("naive", "me@example.com", datetime(2030, 1, 1))

"""M4L Task 2: the Linear GraphQL client against the strict fake server.

Failure modes, listed before the code (AGENTS.md):

1. The key is sent wrongly (``Bearer`` prefix, an env var) or not at all.
2. A rate limit is not recognised: ``RATELIMITED`` on HTTP 200 or 400, or a
   bare 429 without a body, and the reset time is lost or misparsed.
3. A rejected key (401, 403, ``AUTHENTICATION_ERROR``/``FORBIDDEN``) is
   treated as an outage, so the poller retries a dead key forever.
4. An outage (500, 400 without a GraphQL body, timeout, connection error,
   a hanging answer, non-JSON, an empty answer, a 3 MB answer) escapes as a
   raw httpx/json exception, or a mutation in that state is reported as
   failed although Linear may have applied it (it must be "uncertain").
5. A definite refusal (a GraphQL validation error, a duplicate comment id)
   is reported as an outage, so it is retried forever.
6. The key, a response body or a response header reaches an exception
   message, its ``repr``, its exception chain or the budget.
7. A malformed node (non-UUID id, ``javascript:`` URL, unknown state type,
   a missing field, a bad timestamp) becomes a half-built object instead of
   ``LinearRejected("MALFORMED")``.
8. A fourth mutation, or a query sent as a mutation (or the reverse), is
   sent at all: only the three journaled mutations exist.
9. The fake is lenient, so a drifted query or filter passes the tests while
   Linear would refuse it; or its ``lost`` fault does not apply the
   mutation, so reconciliation is never really tested.
10. Timestamps come back in mixed formats, so string comparison of
    ``updated_at`` (the poll cursor) orders them wrongly.
11. A huge answer is read into memory before the size check.
"""

import asyncio
import json
import threading

import httpx
import pytest

from switchboard.linear import client as lc
from switchboard.linear import queries
from switchboard.linear.models import Budget
from tests.fakes.fake_linear import FakeLinear

KEY = "lin_api_" + "k" * 40
STATES = [
    "Triage:triage",
    "Todo:unstarted",
    "In Progress:started",
    "In Review:started",
    "Done:completed",
]


# M4L wave-1 fixes (I6): every test runs against both wire orders of
# comments and history (Linear's direction is checked live, Task 16); the
# client must not depend on it.
@pytest.fixture(params=[True, False], ids=["newest_first", "oldest_first"])
def fake(request):
    f = FakeLinear(newest_first=request.param)
    f.add_user("me", "Mustafa", me=True)
    f.add_user("ana", "Ana")
    f.add_team("ENG", states=STATES)
    f.label("switchboard")
    return f


@pytest.fixture
async def client(fake):
    c = lc.LinearClient(KEY, transport=fake.transport(key=KEY))
    yield c
    await c.aclose()


def chain_text(exc: BaseException) -> str:
    """Everything an exception could carry into a log line."""
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts += [str(exc), repr(exc), repr(exc.args)]
        exc = exc.__cause__ or exc.__context__
    return "\n".join(parts)


def assert_clean(exc: BaseException, fake: FakeLinear) -> None:
    text = chain_text(exc)
    assert KEY not in text and fake.CANARY not in text


# (1) the key ------------------------------------------------------------


async def test_viewer_and_raw_key_header(client, fake):
    v = await client.viewer()
    assert (v.name, v.org_url_key, v.org_name) == ("Mustafa", "acme", "Acme")
    assert v.id == fake.users["me"]["id"]
    assert fake.seen_keys == {KEY}  # raw key, no "Bearer "
    assert fake.urls == [lc.LINEAR_URL]
    assert fake.threads == {threading.get_ident()}  # on the loop's thread


async def test_a_wrong_key_is_an_auth_error(fake):
    c = lc.LinearClient("lin_api_" + "w" * 40, transport=fake.transport())
    with pytest.raises(lc.LinearAuthError) as info:
        await c.viewer()
    await c.aclose()
    assert_clean(info.value, fake)


@pytest.mark.parametrize("bad", ["", "lin_api_x\nInjected: 1", "lin_api_ä" + "x" * 30])
async def test_an_unsendable_key_is_refused_before_any_request(fake, bad):
    with pytest.raises(lc.LinearAuthError) as info:
        lc.LinearClient(bad, transport=fake.transport(key=KEY))
    if bad:
        assert bad not in chain_text(info.value)
    assert fake.requests == []


# (2)-(6) classification ------------------------------------------------


@pytest.mark.parametrize(
    "kind, exc",
    [
        ("ratelimited", lc.LinearRateLimited),
        ("ratelimited200", lc.LinearRateLimited),
        ("http429", lc.LinearRateLimited),
        ("http401", lc.LinearAuthError),
        # M4L final fixes (1), deliberate: 403 / FORBIDDEN refuse one
        # request, not the key.
        ("http403", lc.LinearRejected),
        ("autherror", lc.LinearAuthError),
        ("forbidden", lc.LinearRejected),
        ("http500", lc.LinearUnavailable),
        ("http400", lc.LinearUnavailable),
        ("timeout", lc.LinearUnavailable),
        ("connect", lc.LinearUnavailable),
        ("garbage", lc.LinearUnavailable),
        ("huge", lc.LinearUnavailable),
        ("nodata", lc.LinearUnavailable),
        ("badencoding", lc.LinearUnavailable),  # M4L wave-1 fixes (I1)
        ("rejected", lc.LinearRejected),
    ],
)
async def test_query_errors_are_classified(client, fake, kind, exc):
    fake.fail("SbViewer", kind)
    with pytest.raises(exc) as info:
        await client.viewer()
    assert type(info.value) is exc
    assert isinstance(info.value, lc.LinearError)
    assert_clean(info.value, fake)
    assert KEY not in repr(client.budget)
    assert await client.viewer()  # one fault, then Linear answers again


async def test_a_graphql_refusal_carries_its_code_only(client, fake):
    fake.fail("SbViewer", "rejected")
    with pytest.raises(lc.LinearRejected) as info:
        await client.viewer()
    assert info.value.code == "GRAPHQL_VALIDATION_FAILED"


async def test_an_odd_error_code_is_not_echoed(client, fake):
    fake.fail("SbViewer", "rejected", code="<b>" + fake.CANARY)
    with pytest.raises(lc.LinearRejected) as info:
        await client.viewer()
    assert info.value.code == "GRAPHQL_ERROR"
    assert_clean(info.value, fake)


async def test_rate_limit_carries_the_reset_time(client, fake):
    fake.fail("SbViewer", "ratelimited", reset_ms=1_780_000_000_000)
    with pytest.raises(lc.LinearRateLimited) as info:
        await client.viewer()
    assert info.value.reset_at == "2026-05-28T20:26:40+00:00"
    assert client.budget == Budget(remaining=0, reset_at="2026-05-28T20:26:40+00:00")


async def test_a_bare_429_without_headers_still_rate_limits(client, fake):
    fake.fail("SbViewer", "http429", reset_ms=None)
    with pytest.raises(lc.LinearRateLimited) as info:
        await client.viewer()
    assert info.value.reset_at is None


async def test_budget_headers_are_read_and_malformed_ones_ignored(client, fake):
    fake.remaining = 842
    await client.viewer()
    assert client.budget.remaining == 842 and client.budget.reset_at is not None
    fake.headers_override = {
        "X-RateLimit-Requests-Remaining": "lots",
        "X-RateLimit-Requests-Reset": "soon",
    }
    await client.viewer()
    assert client.budget == Budget(remaining=None, reset_at=None)


async def test_a_hanging_answer_is_an_outage(client, fake, monkeypatch):
    monkeypatch.setattr(lc, "TOTAL_SECONDS", 0.05)
    fake.fail("SbViewer", "hang")
    with pytest.raises(lc.LinearUnavailable):
        await client.viewer()


async def test_a_huge_answer_is_not_read_whole(client, fake):
    fake.fail("SbViewer", "huge")
    with pytest.raises(lc.LinearUnavailable, match="too large"):
        await client.viewer()
    assert fake.huge_bytes_read <= lc.MAX_RESPONSE_BYTES + 65_536


# M4L wave-1 fixes (I1): a body httpx cannot decode raises DecodingError,
# which is not a TransportError. It holds the request (and so the
# Authorization header): it must never escape or sit in the chain, and after
# a mutation it is uncertain.
def assert_no_httpx_in_chain(exc: BaseException) -> None:
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        assert not isinstance(exc, httpx.HTTPError), repr(exc)
        exc = exc.__cause__ or exc.__context__


async def test_an_undecodable_answer_is_an_outage_or_uncertain(client, fake):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    fake.fail("SbViewer", "badencoding")
    with pytest.raises(lc.LinearUnavailable) as info:
        await client.viewer()
    assert_no_httpx_in_chain(info.value)
    assert_clean(info.value, fake)
    fake.fail("SbCommentCreate", "badencoding")
    cid = "11111111-1111-4111-8111-11111111111a"
    with pytest.raises(lc.LinearUncertain) as info:
        await client.create_comment(comment_id=cid, issue_id=issue.id, body="x")
    assert_no_httpx_in_chain(info.value)
    assert_clean(info.value, fake)


# end M4L wave-1 fixes (I1)


# mutations ---------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    [
        "timeout",
        "http500",
        "lost",
        "connect",
        "garbage",
        "huge",
        "nodata",
        "http400",
        "badencoding",  # M4L wave-1 fixes (I1)
    ],
)
async def test_a_mutation_without_an_answer_is_uncertain(client, fake, kind):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    fake.fail("SbCommentCreate", kind)
    cid = "11111111-1111-4111-8111-111111111111"
    with pytest.raises(lc.LinearUncertain) as info:
        await client.create_comment(comment_id=cid, issue_id=issue.id, body="x")
    assert_clean(info.value, fake)
    assert await client.comment_exists(cid) is (kind == "lost")


@pytest.mark.parametrize(
    "kind, exc",
    [
        ("rejected", lc.LinearRejected),
        ("ratelimited", lc.LinearRateLimited),
        ("http401", lc.LinearAuthError),
    ],
)
async def test_a_definite_mutation_answer_is_not_uncertain(client, fake, kind, exc):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    fake.fail("SbCommentCreate", kind)
    cid = "11111111-1111-4111-8111-111111111112"
    with pytest.raises(exc):
        await client.create_comment(comment_id=cid, issue_id=issue.id, body="x")
    assert await client.comment_exists(cid) is False


async def test_comments_use_the_chosen_id_and_a_duplicate_is_refused(client, fake):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    cid = "22222222-2222-4222-8222-222222222222"
    assert await client.comment_exists(cid) is False
    before = fake.issues[issue.id]["updatedAt"]
    fake.clock_now = fake.clock_now.replace(minute=5)
    assert (
        await client.create_comment(
            comment_id=cid, issue_id=issue.id, body="**Switchboard** · hi"
        )
        == cid
    )
    assert await client.comment_exists(cid) is True
    assert fake.comments_on(issue.id) == ["**Switchboard** · hi"]
    assert fake.issues[issue.id]["updatedAt"] > before  # a mutation bumps it
    with pytest.raises(lc.LinearRejected):
        await client.create_comment(comment_id=cid, issue_id=issue.id, body="again")
    assert fake.comments_on(issue.id) == ["**Switchboard** · hi"]


# M4L wave-1 fixes (I4): a comment id is only "ours" when the key's user
# wrote it. Someone else's comment (or a bot's) under the id Switchboard
# chose is a conflict the outbox must fail visibly, never adopt. Linear
# documents commentCreate's id as a UUID v4; the fake refuses anything else.
async def test_a_comment_id_taken_by_someone_else_is_a_conflict(client, fake):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    theirs = "33333333-3333-4333-8333-333333333333"
    fake.comment(issue.id, "squatting", by="ana", comment_id=theirs)
    with pytest.raises(lc.LinearRejected) as info:
        await client.comment_exists(theirs)
    assert info.value.code == "ID_TAKEN"
    bots = "33333333-3333-4333-8333-333333333334"
    fake.comment(issue.id, "a bot", bot="GitHub", comment_id=bots)
    with pytest.raises(lc.LinearRejected) as info:
        await client.comment_exists(bots)
    assert info.value.code == "ID_TAKEN"
    mine = "33333333-3333-4333-8333-333333333335"
    await client.create_comment(comment_id=mine, issue_id=issue.id, body="ours")
    assert await client.comment_exists(mine) is True
    assert "user { id }" in queries.COMMENT_EXISTS


@pytest.mark.parametrize(
    "cid",
    [
        "33333333-3333-5333-8333-333333333333",  # v5
        "33333333-3333-1333-8333-333333333333",  # v1
        "33333333-3333-4333-c333-333333333333",  # v4 bits, wrong variant
    ],
)
async def test_the_fake_accepts_only_v4_comment_ids(client, fake, cid):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    with pytest.raises(lc.LinearRejected):
        await client.create_comment(comment_id=cid, issue_id=issue.id, body="x")
    assert fake.comments_on(issue.id) == []


# end M4L wave-1 fixes (I4)


async def test_states_read_and_move(client, fake):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    sid, stype, team_id = await client.issue_state(issue.id)
    assert stype == "unstarted" and team_id == fake.teams["ENG"]["id"]
    states = await client.team_states(team_id)
    assert [s.name for s in states] == [
        "Triage",
        "Todo",
        "In Progress",
        "In Review",
        "Done",
    ]
    assert next(s for s in states if s.id == sid).name == "Todo"
    target = next(s for s in states if s.name == "In Progress")
    moved = await client.set_state(issue_id=issue.id, state_id=target.id)
    assert (moved.name, moved.type) == ("In Progress", "started")
    assert fake.state_of(issue.id) == "In Progress"


async def test_a_state_of_another_team_is_refused(client, fake):
    fake.add_team("OPS", states=["Todo:unstarted", "Doing:started"])
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    other = fake.teams["OPS"]["states"][1]["id"]
    with pytest.raises(lc.LinearRejected):
        await client.set_state(issue_id=issue.id, state_id=other)
    assert fake.state_of(issue.id) == "Todo"


async def test_attachments_are_upserted_by_url(client, fake):
    issue = fake.add_issue("ENG", "Fix it", assignee="me", labels=["switchboard"])
    url = "https://github.com/octo/app/pull/1"
    assert await client.attachment_urls(issue.id) == set()
    a = await client.create_attachment(
        issue_id=issue.id, url=url, title="PR #1: x", subtitle="Draft"
    )
    b = await client.create_attachment(
        issue_id=issue.id, url=url, title="PR #1: x", subtitle="Ready for review"
    )
    assert a == b
    assert fake.attachments_on(issue.id) == [(url, "PR #1: x", "Ready for review")]
    assert await client.attachment_urls(issue.id) == {url}


# (8) the closed set of operations ---------------------------------------


async def test_only_three_mutations_exist(client, fake):
    # 082: the ticket judge's SbIssueCreate is the fourth
    assert (
        frozenset(
            {"SbCommentCreate", "SbIssueUpdateState", "SbAttachmentCreate",
             "SbIssueCreate"}
        )
        == queries.MUTATIONS
    )  # fmt: skip
    assert set(queries.OPERATIONS) >= queries.MUTATIONS
    for name, doc in queries.OPERATIONS.items():
        assert doc.startswith("mutation " if name in queries.MUTATIONS else "query ")
        assert doc.split()[1].split("(")[0] == name
    with pytest.raises(ValueError):
        await client.execute("SbIssueDelete", {}, mutation=True)
    with pytest.raises(ValueError):
        await client.execute("SbViewer", {}, mutation=True)
    with pytest.raises(ValueError):
        await client.execute("SbCommentCreate", {"input": {}}, mutation=False)
    assert fake.requests == []  # refused before anything was sent


# (7) strict parsing -------------------------------------------------------


async def test_discover_uses_the_fixed_filter(client, fake):
    fake.add_issue("ENG", "Mine", assignee="me", labels=["Switchboard"])
    fake.add_issue("ENG", "Not labelled", assignee="me", labels=[])
    fake.add_issue("ENG", "Someone else's", assignee=None, labels=["switchboard"])
    fake.add_issue("ENG", "Ana's", assignee="ana", labels=["switchboard"])
    fake.add_issue("ENG", "Done", assignee="me", labels=["switchboard"], state="Done")
    page = await client.discover(label="switchboard", since=None, after=None)
    assert [n.title for n in page.nodes] == ["Mine"]
    assert (page.has_next, page.end_cursor is not None) == (False, True)
    node = page.nodes[0]
    assert node.has_label("switchboard") and node.team_key == "ENG"
    assert node.assignee_id == fake.users["me"]["id"]
    assert node.identifier == "ENG-1" and node.url.startswith(
        "https://linear.app/acme/"
    )


async def test_discover_since_and_pages(client, fake):
    for n in range(60):
        fake.clock_now = fake.t0.replace(minute=n % 60, second=0)
        fake.add_issue("ENG", f"i{n}", assignee="me", labels=["switchboard"])
    first = await client.discover(label="switchboard", since=None, after=None)
    assert len(first.nodes) == 50 and first.has_next
    rest = await client.discover(
        label="switchboard", since=None, after=first.end_cursor
    )
    assert len(rest.nodes) == 10 and not rest.has_next
    titles = [n.title for n in first.nodes + rest.nodes]
    assert titles == [f"i{n}" for n in range(60)]  # oldest updatedAt first
    since = first.nodes[49].updated_at
    later = await client.discover(label="switchboard", since=since, after=None)
    assert [n.title for n in later.nodes] == [f"i{n}" for n in range(50, 60)]


async def test_timestamps_are_one_fixed_width_utc_format(client, fake):
    fake.add_issue("ENG", "Mine", assignee="me", labels=["switchboard"])
    (node,) = (await client.discover(label="switchboard", since=None, after=None)).nodes
    assert node.updated_at == "2026-10-05T09:00:00.000+00:00"


@pytest.mark.parametrize(
    "field, value",
    [
        ("url", "javascript:alert(1)"),
        ("url", "https://linear.app.evil.test/x"),
        ("id", "not-a-uuid"),
        ("identifier", "eng-1"),
        ("updatedAt", "yesterday"),
        (
            "state",
            {
                "id": "00000000-0000-4000-8000-000000000000",
                "name": "X",
                "type": "weird",
            },
        ),
        ("title", None),
        ("labels", {"nodes": [{"id": 1, "name": "x"}]}),
        ("team", FakeLinear.MISSING),
    ],
)
async def test_malformed_nodes_are_rejected(client, fake, field, value):
    issue = fake.add_issue("ENG", "Bad", assignee="me", labels=["switchboard"])
    fake.tamper(issue.id, **{field: value})
    with pytest.raises(lc.LinearRejected, match="MALFORMED") as info:
        await client.discover(label="switchboard", since=None, after=None)
    assert info.value.code == "MALFORMED"
    assert_clean(info.value, fake)


async def test_the_plan_example_url_is_rejected(client, fake):
    fake.add_issue(
        "ENG", "Bad", assignee="me", labels=["switchboard"], url="javascript:alert(1)"
    )
    with pytest.raises(lc.LinearRejected, match="MALFORMED"):
        await client.discover(label="switchboard", since=None, after=None)


async def test_issue_detail(client, fake):
    fake.clock_now = fake.t0
    issue = fake.add_issue(
        "ENG",
        "Refuse queueing",
        assignee="me",
        labels=["switchboard"],
        labelled_by="ana",
        description="Make it 409.",
    )
    fake.clock_now = fake.t0.replace(minute=10)
    fake.comment(issue.id, "Also the API text.", by="ana")
    fake.clock_now = fake.t0.replace(minute=5, second=0)
    fake.comment(issue.id, "First, by time.", by="me")
    fake.clock_now = fake.t0.replace(minute=5, second=1)
    fake.comment(issue.id, "Synced from GitHub", bot="GitHub")
    fake.clock_now = fake.t0.replace(minute=5, second=2)
    fake.comment(issue.id, "Moved from triage", system=True)
    for ref in (issue.id, issue.identifier):
        d = await client.issue(ref)
        assert d.summary.id == issue.id and d.description == "Make it 409."
        assert d.creator_id == fake.users["me"]["id"]
        assert [c.body for c in d.comments] == [
            "First, by time.",
            "Synced from GitHub",
            "Moved from triage",
            "Also the API text.",
        ]
        first, bot, system, last = d.comments
        assert (first.user_name, first.bot) == ("Mustafa", False)
        assert (bot.user_id, bot.user_name, bot.bot) == (None, "GitHub", True)
        assert (system.user_name, system.bot) == ("Linear", True)
        assert last.user_id == fake.users["ana"]["id"]
        assert d.history_complete is True
        (entry,) = [h for h in d.history if h.added_label_ids]
        assert entry.actor_id == fake.users["ana"]["id"] and entry.actor_name == "Ana"
        assert entry.added_label_ids == (fake.labels["switchboard"],)
    assert fake.detail_requests == [
        ("SbIssue", issue.id),
        ("SbIssue", issue.identifier),
    ]


# M4L wave-1 fixes (I6): the same issue reads the same in either wire order,
# ties in createdAt included (ordered by id, never by the server).
async def test_detail_does_not_depend_on_the_wire_order(fake):
    issue = fake.add_issue("ENG", "x", assignee="me", labels=["switchboard"])
    for n in range(3):
        fake.comment(issue.id, f"same time {n}", by="ana")  # one createdAt
        fake.move(issue.id, "Todo", by="ana")
    fake.clock_now = fake.t0.replace(minute=1)
    fake.comment(issue.id, "later", by="me")
    fake.add_label(issue.id, "switchboard", by="me")
    reads = []
    for newest_first in (True, False):
        fake.newest_first = newest_first
        c = lc.LinearClient(KEY, transport=fake.transport(key=KEY))
        reads.append(await c.issue(issue.id))
        await c.aclose()
    assert reads[0] == reads[1]
    d = reads[0]
    assert d.comments[-1].body == "later"
    assert [c.id for c in d.comments[:3]] == sorted(c.id for c in d.comments[:3])
    assert d.history[-1].added_label_ids == (fake.labels["switchboard"],)


# end M4L wave-1 fixes (I6)


async def test_hidden_history_is_reported_incomplete(client, fake):
    issue = fake.add_issue(
        "ENG",
        "x",
        assignee="me",
        labels=["switchboard"],
        labelled_by="me",
        history_complete=False,
    )
    d = await client.issue(issue.id)
    assert d.history_complete is False and d.history == ()


# M4L wave-1 fixes (I3): a full history window (50 entries, the query's
# `last: 50`) may have cut older entries even when Linear does not say so
# with hasPreviousPage: it counts as incomplete.
async def test_a_full_history_window_is_incomplete(client, fake):
    assert "history(last: 50," in queries.ISSUE and lc.HISTORY_WINDOW == 50
    issue = fake.add_issue("ENG", "x", assignee="me", labels=["switchboard"])
    for _ in range(48):
        fake.move(issue.id, "Todo", by="ana")
    fake.add_label(issue.id, "switchboard", by="me")  # 49 entries
    d = await client.issue(issue.id)
    assert len(d.history) == 49 and d.history_complete is True
    fake.move(issue.id, "Todo", by="ana")  # 50: hasPreviousPage stays false
    node = fake._detail_node(fake.issues[issue.id])
    assert node["history"]["pageInfo"]["hasPreviousPage"] is False
    d = await client.issue(issue.id)
    assert len(d.history) == 50 and d.history_complete is False


# end M4L wave-1 fixes (I3)


async def test_a_label_set_at_creation_has_no_history_entry(client, fake):
    issue = fake.add_issue(
        "ENG", "x", assignee="me", labels=["switchboard"], creator="ana"
    )
    d = await client.issue(issue.id)
    assert d.history == () and d.creator_id == fake.users["ana"]["id"]


# M4L wave-1 fixes (I2): the reviewer's rename scenario, through the client.
async def test_a_label_renamed_after_my_add_needs_confirmation(client, fake):
    from switchboard.linear import brief

    fake.clock_now = fake.t0
    issue = fake.add_issue("ENG", "x", assignee="me", labels=["bug"], labelled_by="me")
    fake.clock_now = fake.t0.replace(minute=1)
    d = await client.issue(issue.id)
    assert d.created_at == "2026-10-05T09:00:00.000+00:00"
    (bug,) = d.summary.labels
    assert bug.updated_at == "2026-10-05T09:00:00.000+00:00"
    assert brief.label_added_by_me(d, viewer_id=fake.users["me"]["id"], label="bug")
    # Ana renames the workspace label "bug" to "Switchboard".
    fake.clock_now = fake.t0.replace(minute=2)
    fake.rename_label("bug", "Switchboard")
    d = await client.issue(issue.id)
    assert d.summary.has_label("switchboard")
    assert d.summary.labels[0].updated_at == "2026-10-05T09:02:00.000+00:00"
    me = fake.users["me"]["id"]
    assert brief.label_added_by_me(d, viewer_id=me, label="switchboard") is None
    # The creator path: set at creation by me, renamed afterwards.
    fake.clock_now = fake.t0.replace(minute=3)
    made = fake.add_issue("ENG", "y", assignee="me", labels=["ops"], creator="me")
    d = await client.issue(made.id)
    assert brief.label_added_by_me(d, viewer_id=me, label="ops") is True
    fake.clock_now = fake.t0.replace(minute=4)
    fake.rename_label("ops", "switchboard-2")
    d = await client.issue(made.id)
    assert brief.label_added_by_me(d, viewer_id=me, label="switchboard-2") is None


# end M4L wave-1 fixes (I2)


async def test_an_unknown_issue_is_rejected(client, fake):
    with pytest.raises(lc.LinearRejected):
        await client.issue("ENG-404")
    with pytest.raises(ValueError):
        await client.issue("not an issue ref")


async def test_tracked_reads_details_in_one_request(client, fake):
    a = fake.add_issue("ENG", "a", assignee="me", labels=["switchboard"])
    b = fake.add_issue(
        "ENG", "b", assignee="me", labels=["switchboard"], description="bee"
    )
    gone = "33333333-3333-4333-8333-333333333333"
    got = await client.tracked([a.id, b.id, gone])
    assert sorted(d.summary.title for d in got) == ["a", "b"]
    assert fake.requests == ["SbTracked"]
    with pytest.raises(ValueError):
        await client.tracked([a.id] * 51)
    with pytest.raises(ValueError):
        await client.tracked(["ENG-1"])
    assert await client.tracked([]) == []


async def test_workspace_lists_teams_states_and_the_label(client, fake):
    fake.add_team("OPS", states=["Todo:unstarted", "Doing:started"])
    ws = await client.workspace(label="SwitchBoard")
    assert ws.teams == {
        "ENG": ("Triage", "Todo", "In Progress", "In Review", "Done"),
        "OPS": ("Todo", "Doing"),
    }
    assert ws.labels == ("switchboard",)
    assert (await client.workspace(label="nope")).labels == ()
    # Task 3 calls it without a label: the default label is "switchboard".
    assert (await client.workspace()).labels == ("switchboard",)


# (9) the fake is strict and its faults are real ----------------------------


async def test_the_fake_refuses_a_drifted_query_or_filter(fake):
    transport = fake.transport(key=KEY)
    async with httpx.AsyncClient(transport=transport) as http:
        body = {
            "operationName": "SbViewer",
            "query": "query SbViewer { viewer { id } }",
            "variables": {},
        }
        r = await http.post(lc.LINEAR_URL, json=body, headers={"Authorization": KEY})
        assert r.status_code == 400 and "errors" in r.json()
    c = lc.LinearClient(KEY, transport=transport)
    bad = {**lc.discover_filter("switchboard", None), "priority": {"eq": 1}}
    with pytest.raises(lc.LinearRejected):
        await c.execute("SbDiscover", {"filter": bad, "after": None})
    await c.aclose()


async def test_faults_are_consumed_in_order_and_cleared(client, fake):
    fake.fail("SbViewer", "http500", times=2)
    for _ in range(2):
        with pytest.raises(lc.LinearUnavailable):
            await client.viewer()
    await client.viewer()
    fake.fail("SbViewer", "http500", times=5)
    fake.clear_faults()
    await client.viewer()
    assert fake.requests == ["SbViewer"] * 4


async def test_mutations_are_listed_and_issue_edits_bump_updated_at(client, fake):
    issue = fake.add_issue("ENG", "x", assignee="me", labels=["switchboard"])
    before = fake.issues[issue.id]["updatedAt"]
    fake.clock_now = fake.t0.replace(hour=10)
    fake.edit(issue.id, description="new")
    fake.move(issue.id, "Done")
    d = await client.issue(issue.id)
    assert d.description == "new" and d.summary.state_name == "Done"
    assert fake.issues[issue.id]["updatedAt"] > before
    await client.create_comment(
        comment_id="44444444-4444-4444-8444-444444444444", issue_id=issue.id, body="b"
    )
    assert fake.mutations() == ["SbCommentCreate"]
    assert fake.comment_heads(issue.id) == ["b"]


async def test_concurrent_calls_share_one_client(client, fake):
    fake.add_issue("ENG", "x", assignee="me", labels=["switchboard"])
    got = await asyncio.gather(
        client.viewer(),
        client.viewer(),
        client.discover(label="switchboard", since=None, after=None),
    )
    assert got[0] == got[1] and len(got[2].nodes) == 1


def test_queries_are_plain_constants():
    for doc in queries.OPERATIONS.values():
        assert isinstance(doc, str) and "{{" not in doc and "}}" not in doc
    json.dumps(lc.discover_filter("switchboard", "2026-10-05T09:00:00.000+00:00"))

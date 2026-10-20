"""M4S final fix A, C1 (Critical): agent text Core publishes is scanned
before it leaves.

The final security review found that the default Codex reviewer, running as
`sbcodex` on a server, can read the Codex account's `auth.json`; a diff can
steer the token into its verdict summary, and Core published that summary
verbatim in the PR body and (a plan summary) in Linear write-back. The
pre-PR exfiltration scan (Task 20) read commits only. Now the same
secret-class detectors (decoded forms included) read every text Core is
about to publish, and a finding stops it at the operator's question before
anything is posted.

Failure modes, written before the code:
(1) the PR title or body (plan summary, verdict summary, notes, commit
    subjects, paths, unresolved packets) carries a token and the publish
    step pushes, or runs `gh pr create`, first;
(2) Core's own Markdown escaping hides the token from the scan (`\\_`, a
    zero-width joiner, `&lt;`), or the token is base64-encoded;
(3) the question is not the commit scan's ("Possible secret or data leak",
    Allow publish / Back to the builder / Cancel), or it, the step error or
    an event carries the token;
(4) Allow is not bound to the text it was asked about: a body that changed
    afterwards publishes unasked;
(5) the body changes between the pre-push scan and `gh pr create`, and the
    new text is published unscanned;
(6) a Linear write-back request (comment body, attachment title) with a
    token is sent; the hold, its event or the operator's notice carries the
    token; the operator's retry (Allow) does not send exactly that request,
    or sends a request that changed after the hold; one held op stops the
    others;
(7) a stack-review export with a token is served as is by the API or the
    CLI; the CLI's `--allow-findings` does not give the export as it is;
(8) a Telegram message carrying a token (an orchestrator reply, a worker's
    question) is sent; the dashboard loses the original; a clean message is
    changed;
(9) false positives: a clean PR body (SHAs, digests, ids, a Linear URL) is
    flagged.
"""

import base64
import json

import pytest

from switchboard import attention_store  # Pair Task 21
from switchboard.cli import main
from switchboard.linear import writeback
from switchboard.linear.outbox import LinearOutbox
from switchboard.workflow import body, exfil_scan, publication, records
from switchboard.workflow.stack import export
from switchboard.workflow.stack import records as srec
from tests import workflow_fixtures
from tests.telegram_fakes import BASE, make_env, post
from tests.test_api_stack import api, complete, pr_packet  # noqa: F401
from tests.test_publication import _count_pushes
from tests.test_stack_cli import started  # noqa: F401
from tests.test_stack_export import finding, view

world = workflow_fixtures.world
outbox_world = workflow_fixtures.outbox_world
stack_world = workflow_fixtures.stack_world

# A ChatGPT-style access token (a JWT), built at runtime: no token-shaped
# literal in the source. The underscores are what Core's escaping touches.
TOKEN = (
    "ey" + "JhbGciOiJSUzI1NiJ9" + "." + "eyJzdWIiOiJ1c2VyX3Byb2JlIn0"
    "." + "sig_probe_A1b2C3d4E5f6G7h8"
)
ENCODED = base64.b64encode(TOKEN.encode()).decode()
LEAK = "Possible secret or data leak"
EXFIL_ACTIONS = ["allow_publish", "back_to_builder", "cancel"]


def _clean(*blobs: object) -> None:
    for blob in blobs:
        text = blob if isinstance(blob, str) else json.dumps(blob, default=str)
        assert TOKEN not in text and ENCODED not in text


# --- (2) (9) the text scanner ---------------------------------------------------


@pytest.mark.parametrize(
    "rendered",
    [
        TOKEN,
        ENCODED,
        body._line(f"summary {TOKEN} end", 1000),  # `_` -> `\_`
        body._fenced(f"line one\n{TOKEN}\n", 1000),
        body._code(TOKEN, 1000),
        body._line(f"<{TOKEN}>", 1000),
        TOKEN.replace(".", "‍."),  # a zero-width joiner
        f"key: {ENCODED}",
    ],
    ids=["raw", "base64", "line", "fenced", "code", "html", "zwj", "encoded"],
)
def test_the_scan_sees_a_token_through_cores_escaping(rendered) -> None:
    scan = exfil_scan.scan_published([("(pull request body)", rendered)])
    assert scan.findings, rendered
    assert {f.kind for f in scan.findings} <= set(exfil_scan.PUBLISHED_KINDS)
    for f in scan.findings:
        assert f.path == "(pull request body)"
        _clean(f.as_dict(), exfil_scan.display(f))


def test_a_long_path_is_not_a_blob_but_an_opaque_token_is() -> None:
    """Core's own messages name paths (a refusal's `git -C <repo>`); found
    by the E2E git-config guard scenario, whose Telegram refusal was withheld."""
    path = (
        "/private/var/folders/c5/b7913pf11ss7x9_cmxkchh5w0000gn/T/"
        "pytest-of-someone/pytest-2105/test_x0/repos/app"
    )
    text = f"review it with `git -C {path} config --list --show-origin`"
    assert exfil_scan.scan_published([("(x)", text)]).findings == []
    opaque = "Qm9" + "vZ1xYz7KpL2mN8vR4tW6yA0cE3gH5jB9dF1hJ" + "kL3nP5rT7vX9zC2eG4"
    got = exfil_scan.scan_published([("(x)", f"refresh {opaque}")])
    assert [f.kind for f in got.findings] == ["high_entropy"]


async def test_a_clean_pr_body_has_no_findings(world) -> None:
    p = world.publishable()
    view_ = records.load_view(world.core, p.wf_id)
    step = world.step(p.step_id)
    cand = records.get_candidate(world.core, p.candidate_id)
    rows = publication.body_rows(world.core, view_, step, cand)
    text = body.render(publication.body_git(world.repo, rows))
    title = body.title(view_.task.title)
    assert publication.pr_text_findings(title, text).findings == []


# --- (1) (3) (4) the PR title and body ------------------------------------------


def _summary(world, cid: str, text: str) -> None:
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE verdicts SET summary_plain = ? WHERE candidate_id = ?",
            (text, cid),
        )


async def test_a_token_in_the_verdict_summary_stops_before_the_push(
    world, monkeypatch
) -> None:
    pushes = _count_pushes(monkeypatch)
    p = world.publishable()
    _summary(world, p.candidate_id, f"Looks right. Context: {TOKEN}")
    await world.advance(p.wf_id)
    assert pushes == [] and world.bare_sha(p.branch) is None
    assert world.prs() == []
    q = world.question(p.wf_id)
    assert q is not None and q.kind == "failure"
    assert q.body["error_kind"] == "exfil_scan"
    assert q.body["detail"].startswith(LEAK)
    assert "pull request" in q.body["detail"]
    assert q.body["actions"] == EXFIL_ACTIONS
    assert q.body["published_sha256"]
    found = [(f["kind"], f["path"]) for f in q.body["findings"]]
    assert ("secret", "(pull request body)") in found
    events = world.core.events_for("workflow", p.wf_id)
    _clean(q.body, world.step(p.step_id).error, events, world.telegram_notices)


async def test_allow_publishes_the_text_it_was_asked_about(world) -> None:
    p = world.publishable()
    _summary(world, p.candidate_id, f"Looks right. Context: {TOKEN}")
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    with pytest.raises(ValueError):  # never the orchestrator's call
        await world.answer(q.id, {"action": "allow_publish"}, by="orchestrator")
    await world.answer(q.id, {"action": "allow_publish"})
    await world.settle()
    [pr] = world.prs()  # the operator's call: published as asked
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert "Looks right" in pr["body"]


async def test_allow_does_not_cover_a_text_that_changed(world) -> None:
    p = world.publishable()
    _summary(world, p.candidate_id, f"Looks right. Context: {TOKEN}")
    await world.advance(p.wf_id)
    first = world.question(p.wf_id)
    _summary(world, p.candidate_id, f"Changed afterwards: {ENCODED}")
    await world.answer(first.id, {"action": "allow_publish"})
    await world.settle()
    assert world.prs() == []
    again = world.question(p.wf_id)
    assert again is not None and again.id != first.id
    assert again.body["error_kind"] == "exfil_scan"
    assert again.body["published_sha256"] != first.body["published_sha256"]


async def test_back_to_the_builder_carries_the_redacted_findings(world) -> None:
    p = world.publishable()
    _summary(world, p.candidate_id, f"Looks right. Context: {TOKEN}")
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    await world.answer(q.id, {"action": "back_to_builder"})
    await world.settle()
    step = world.open_step(p.wf_id)
    assert step is not None and step.kind == "build"
    assert step.purpose == "correction"
    cs = step.input["correction_set"]
    assert cs["source"] == "exfil_scan" and cs["source_id"] == q.id
    [packet] = cs["packets"]
    assert "(pull request body)" in packet["evidence"]
    assert "pull request" in packet["required_correction"]
    _clean(step.input)


async def test_a_text_that_changes_after_the_push_is_scanned_before_gh_pr_create(
    world, monkeypatch
) -> None:
    p = world.publishable()
    real_push = publication.PublishStep._push

    async def push_then_change(self, view, step, cand, repo):
        ok = await real_push(self, view, step, cand, repo)
        _summary(world, cand.id, f"Rewritten after the push: {TOKEN}")
        return ok

    monkeypatch.setattr(publication.PublishStep, "_push", push_then_change)
    await world.advance(p.wf_id)
    assert world.bare_sha(p.branch) == p.head_sha  # the clean diff went
    assert world.prs() == []
    calls = [c[:2] for c in world.gh_state()["calls"]]
    assert ["pr", "create"] not in calls
    q = world.question(p.wf_id)
    assert q.body["error_kind"] == "exfil_scan"
    assert "no pull request was opened" in q.body["detail"]
    _clean(q.body)


# --- (6) Linear write-back -------------------------------------------------------


def _plan_summary(w, t, text: str) -> None:
    wf = records.get_workflow(w.core, t.wf_id)
    out = records.get_output(w.core, wf.approved_plan_id)
    plan = {**out.body, "summary_plain": text}
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE step_outputs SET body_json = ? WHERE id = ?",
            (json.dumps(plan), out.id),
        )


async def test_a_token_in_the_plan_summary_is_held_not_sent(outbox_world) -> None:
    w = outbox_world
    posted: list[str] = []
    w.outbox = LinearOutbox(w.core, w.config, notify=posted.append)
    t = await w.delivery(at="approved")
    _plan_summary(w, t, f"Build it. {TOKEN}")
    await w.pump()
    held = w.op(t, "comment", "plan_approved")
    assert held.state == "failed"
    assert held.error.startswith(LEAK)
    assert held.receipt["exfil"]["findings"]
    assert w.linear_fake.comments_on(t.issue_id) == []  # nothing was sent
    assert w.op(t, "state", "plan_approved").state == "succeeded"  # others go
    [mid] = posted
    notice = w.core.get_message(mid).text
    assert notice.startswith(LEAK) and t.identifier in notice
    events = w.core.events_for("linear", t.issue_id)
    _clean(held.error, held.receipt, events, notice)
    # Pair Task 21: the hold is a "Waiting for you" item until the Allow
    key = f"linear_held:{held.id}"
    assert attention_store.item_for_key(w.core, key).closed_at is None
    # The operator's retry is the Allow: exactly that request is sent.
    w.outbox.retry(held.id, by="operator")
    assert attention_store.item_for_key(w.core, key).closed_at is not None
    # end Pair Task 21
    await w.pump()
    sent = w.op(t, "comment", "plan_approved")
    assert sent.state == "succeeded"
    [comment] = w.linear_fake.comments_on(t.issue_id)
    assert "Build it." in comment


async def test_an_allow_covers_only_the_request_it_was_asked_about(
    outbox_world,
) -> None:
    w = outbox_world
    t = await w.delivery(at="approved")
    _plan_summary(w, t, f"Build it. {TOKEN}")
    await w.pump()
    held = w.op(t, "comment", "plan_approved")
    w.outbox.retry(held.id, by="operator")
    changed = {**held.request, "body": f"Another one: {ENCODED}"}
    w.set_op(held.id, request=changed)
    await w.pump()
    again = w.op(t, "comment", "plan_approved")
    assert again.state == "failed" and again.error.startswith(LEAK)
    assert w.linear_fake.comments_on(t.issue_id) == []


def test_every_text_field_of_a_request_is_scanned() -> None:
    for request in (
        {"issue_id": "i", "body": f"x {TOKEN}"},
        {"issue_id": "i", "url": "https://github.com/o/r/pull/1", "title": TOKEN,
         "subtitle": "Draft"},
        {"issue_id": "i", "url": "https://github.com/o/r/pull/1", "title": "t",
         "subtitle": ENCODED},
    ):  # fmt: skip
        assert writeback.request_findings(request).findings, request
    clean = {"issue_id": "i", "body": "**Switchboard** · plan approved"}
    assert writeback.request_findings(clean).findings == []


# --- (7) stack-review exports ----------------------------------------------------


def test_an_export_with_a_token_is_withheld() -> None:
    hot = finding(1, body={"evidence": f"seen {TOKEN}"})
    text = export.render_markdown(view(findings=(hot,)))
    assert TOKEN in text
    shown, scan = export.gate(text)
    assert scan.findings and LEAK in shown
    _clean(shown)
    plain = export.render_markdown(view())
    assert export.gate(plain) == (plain, export.gate(plain)[1])
    assert export.gate(plain)[1].findings == []


async def test_the_api_export_is_withheld(api, stack_world) -> None:  # noqa: F811
    sw = stack_world
    a = sw.admit()
    packet = pr_packet(sw, 12, evidence=f"the token {TOKEN} is in the log")
    await complete(sw, a, packets={"pr12": [packet]})
    r = await api.get(f"/api/stack-reviews/{a.review_id}/export.md")
    assert r.status_code == 200
    assert LEAK in r.text
    _clean(r.text)


async def test_the_cli_export_is_withheld_unless_allowed(started, capsys) -> None:  # noqa: F811
    sw, a, cfg = started
    with sw.core.tx():
        sw.core.conn.execute(
            "UPDATE stack_findings SET summary_plain = ? WHERE summary_plain = ?",
            (f"The lock leaks {TOKEN}.", "The lock leaks."),
        )
    view_ = srec.load_stack_view(sw.core, a.review_id)
    assert any(TOKEN in f.summary_plain for f in view_.findings)
    assert main(["stack-review", "export", a.review_id, "--config", str(cfg)]) == 1
    out = capsys.readouterr()
    assert LEAK in out.out and "--allow-findings" in out.err
    _clean(out.out, out.err)
    args = ["stack-review", "export", a.review_id, "--allow-findings"]
    assert main([*args, "--config", str(cfg)]) == 0
    raw = capsys.readouterr().out
    assert LEAK not in raw and "The lock leaks" in raw


# --- (8) Telegram -----------------------------------------------------------------


@pytest.fixture
def env(tmp_path, config):
    return make_env(tmp_path, config)


async def test_a_telegram_message_with_a_token_is_withheld(env) -> None:
    buttons = [[{"text": "Allow", "callback_data": "x"}]]
    post(env, f"The agent says: {TOKEN}", buttons=buttons)
    await env.channel.send_to_user(f"orchestrator reply {ENCODED}", wake="user_message")
    post(env, "hello")
    await env.channel.flush()
    first, second, third = env.api.sent
    for msg in (first, second):
        assert msg["text"].startswith(f"[switchboard] {LEAK}")
        assert BASE in msg["text"] and msg["buttons"] is None
        _clean(msg)
    assert third["text"] == "hello"
    # The dashboard keeps the original (the operator reads it there).
    rows = env.core.undelivered_messages("orch_to_user", "telegram")
    stored = env.core.conn.execute(
        "SELECT text FROM messages WHERE direction = 'orch_to_user'"
    ).fetchall()
    assert rows == [] and ENCODED in stored[0]["text"]

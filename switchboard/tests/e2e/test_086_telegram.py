"""086 §5: Telegram's Merge button and "Always allow" behind More (T5).

The real daemon (ComposeWorld for a composed task's PR, M4SWorld for the
approval cards: the real Telegram channel against the fake Bot API); the
test plays the operator's taps, a stranger's taps and the agents.

The ways this fails, written before the code (spec §5's list, the ones T5
owns):
1. someone other than the operator taps Merge: another chat, a group the
   bot sits in, an inline-mode press with no message;
2. a stale Merge acts: the PR's head moved since the notice;
3. a double tap merges (presses) twice;
4. the flag turned off still leaves a live Merge button on old messages;
5. the 64-byte callback limit cuts the head, and the press binds another;
6. More / Always edits the wrong message, Always on Telegram grants
   something other than Core's offer, Always is one tap away (a card, a
   batch) with the flag on, or More on an answered card edits it;
7. with the flag off, today's notice changes (a button nobody asked for);
8. a plan approval tapped after a newer plan was asked approves (R34).

Taps are callback updates the channel polls (the helpers below). The fake
Bot API has no editMessageReplyMarkup: each world's instance gets a
recording one here, so the shared fake (tests/telegram_fakes.py) is not
edited.
"""

import asyncio
import logging
from typing import Any

from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

from switchboard.channels.telegram import (
    INVALID_BUTTON,
    MERGE_PRESSED,
    MERGE_UNDER_WAY,
    NOT_WATCHED,
)
from switchboard.channels.telegram_api import TelegramError
from switchboard.compose import finish
from switchboard.core import approvals, grants
from switchboard.prwatch import actions
from tests.e2e.compose_harness import (
    PLAN,
    PLAN_PATH,
    ComposeWorld,
    acts_on_answers,
    composes_on_resume,
    publish_pr,
    settle_orchestrator,
)
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_harness import M4SWorld
from tests.telegram_fakes import CHAT

ARTIFACT = "telegram_086"
STRANGER = 999
SLUG = "octo/app"
CTX = ToolPermissionContext(tool_use_id="tu_086")
READ_A = "cat docs/ledger.md | head -40"
READ_B = "ls src && cat README.md"
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a")


# --- the operator's (and a stranger's) taps ----------------------------------


def _markup_edits(w: Any) -> list[tuple[int, int, list]]:
    """Give the world's fake Bot API a recording editMessageReplyMarkup
    (once); its calls: (chat id, message id, keyboard)."""
    api = w.telegram
    if not hasattr(api, "markup_edits"):
        api.markup_edits = []

        async def edit_message_reply_markup(chat_id, message_id, buttons):
            # Telegram refuses an edit that changes nothing (400)
            last = [e for e in api.markup_edits if e[:2] == (chat_id, message_id)]
            if last and last[-1][2] == buttons:
                raise TelegramError(
                    "editMessageReplyMarkup", 400,
                    "Bad Request: message is not modified: specified new message"
                    " content and reply markup are exactly the same",
                )  # fmt: skip
            api.markup_edits.append((chat_id, message_id, buttons))

        api.edit_message_reply_markup = edit_message_reply_markup
    return api.markup_edits


def tap(
    w: Any,
    data: str,
    *,
    message_id: int | None = 1,
    chat: int = CHAT,
    kind: str = "private",
    sender: int = CHAT,
) -> str | None:
    """A button press with `data` as Telegram delivers it (message_id None:
    an inline-mode press, which has no message). The channel's answer to
    the tap; None when it gave none (an ignored sender)."""
    n = w._t5_taps = getattr(w, "_t5_taps", 0) + 1
    before, polls = len(w.telegram.acks), len(w.telegram.offsets)
    callback: dict[str, Any] = {
        "id": f"cb-086-{n}", "from": {"id": sender}, "data": data,
    }  # fmt: skip
    if message_id is not None:
        callback["message"] = {
            "message_id": message_id, "chat": {"id": chat, "type": kind},
        }  # fmt: skip
    w.telegram.updates.append([{"update_id": 8600 + n, "callback_query": callback}])
    # handled once the poll after the one that took it has started
    w.wait(
        lambda: not w.telegram.updates and len(w.telegram.offsets) >= polls + 2,
        "the tap handled",
    )
    w.settle()
    return w.telegram.acks[before][1] if len(w.telegram.acks) > before else None


def message_of(w: Any, qid: str) -> dict | None:
    """The first Telegram message whose buttons name question `qid`."""
    for m in w.telegram.sent:
        if any(f":{qid}:" in d for d in datas(m.get("buttons") or [])):
            return m
    return None


def labels(buttons: list | None) -> list[list[str]] | None:
    return None if buttons is None else [[b["text"] for b in r] for r in buttons]


def datas(buttons: list) -> list[str]:
    return [b["callback_data"] for r in buttons for b in r if "callback_data" in b]


# --- the Merge button ---------------------------------------------------------


def published(w: ComposeWorld) -> tuple[str, dict, dict]:
    """A composed task that finished with its PR, through the real finish
    tool: (task, PR row, the "PR ready" Telegram message)."""
    composes_on_resume(w)
    t = w.open_composed("Add login", "Add a login page.")
    w.call(w.app.state.compose_waker.wake, (t,), "compose.resume", "go")
    settle_orchestrator(w)
    pr = publish_pr(w, t)
    sent = w.wait(
        lambda: next(
            (m for m in w.telegram.sent if m["text"].startswith("PR ready for review")),
            None,
        ),
        "the PR ready notice on Telegram",
    )
    return t, pr, sent


def read_watch(w: ComposeWorld, t: str, head: str | None) -> str:
    """The task's watch as a poll leaves it: open at `head`; its id."""

    def go() -> str:
        core = w.core
        with core.tx():
            row = core.conn.execute(
                "SELECT id FROM pr_watches WHERE task_id = ?", (t,)
            ).fetchone()
            core.conn.execute(
                "UPDATE pr_watches SET state = 'watching', pr_state = 'OPEN',"
                " head_sha = ? WHERE id = ?",
                (head, row["id"]),
            )
        return str(row["id"])

    return w.call(go)


def requests(w: Any) -> list[dict]:
    return w.rows(
        "SELECT watch_id, decided_head, head, state, requested_by, via"
        " FROM merge_requests ORDER BY rowid"
    )


def presses(w: Any) -> int:
    sql = "SELECT COUNT(*) AS n FROM events WHERE kind = 'merge_lane.pressed'"
    return w.rows(sql)[0]["n"]


def test_merge_button_off_leaves_the_notice_as_it_was(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, pr, sent = published(w)
        assert sent["buttons"] is None
        head = w.remote_sha(pr["head"])
        read_watch(w, t, head)
        # a Merge forged from an old message (the flag off): refused
        ack = tap(w, f"mg:{t}:{head}", message_id=sent["message_id"])
        assert ack == INVALID_BUTTON and requests(w) == [] and presses(w) == 0
        w.record(
            "1 flag off: the PR ready notice has no buttons; a Merge tap is refused",
            notice=sent["text"].splitlines()[0], buttons=sent["buttons"], ack=ack,
            requests=requests(w),
        )  # fmt: skip
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "merge_off")


def test_merge_button_presses_the_lane_once_at_the_notice_head(
    tmp_path, monkeypatch, caplog
):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(telegram={"merge_button": True})
    w.start()
    try:
        t, pr, sent = published(w)
        head = w.remote_sha(pr["head"])
        (data,) = datas(sent["buttons"])
        assert labels(sent["buttons"]) == [["Merge"]]
        assert data == f"mg:{t}:{head}" and len(data.encode()) == 58
        # an odd head (SHA-256, 82 bytes; not hex) gets no button, no failure
        odd = {
            "sha256": finish.merge_buttons(w.config, t, "a" * 64, 1),
            "not hex": finish.merge_buttons(w.config, t, "Z" * 40, 1),
            "a stack": finish.merge_buttons(w.config, t, head, 2),
        }
        assert odd == {"sha256": [], "not hex": [], "a stack": []}
        assert finish.merge_buttons(w.config, t, head, 1) == [("Merge", data)]
        w.record(
            "1 flag on: the PR ready notice carries Merge with the full head",
            buttons=labels(sent["buttons"]), data=data, data_bytes=len(data.encode()),
            odd_heads=odd,
        )  # fmt: skip

        # 2. the watch has not read the PR yet; a task with no watch
        watch = read_watch(w, t, None)
        early = tap(w, data, message_id=sent["message_id"])
        assert early == "The PR has not been read yet. Check it now, then try again."
        unwatched = tap(w, f"mg:t_000000000000:{head}", message_id=sent["message_id"])
        assert unwatched == NOT_WATCHED
        assert requests(w) == [] and presses(w) == 0
        w.record("2 not read yet, not watched: the lane's words, nothing written",
                 early=early, unwatched=unwatched)  # fmt: skip

        # 3. taps that are not the operator's: nothing written, no answer,
        # logged by chat id only
        read_watch(w, t, head)
        caplog.set_level(logging.WARNING, logger="switchboard.channels.telegram")
        caplog.clear()
        strangers = {
            "another chat": tap(w, data, chat=STRANGER, sender=STRANGER),
            "a group": tap(w, data, kind="group"),
            "a group, the operator in it": tap(w, data, chat=-100, kind="supergroup"),
            "no message (inline)": tap(w, data, message_id=None),
            "another sender in the chat": tap(w, data, sender=STRANGER),
        }
        assert set(strangers.values()) == {None}, strangers
        logged = [r.getMessage() for r in caplog.records]
        assert len(logged) == len(strangers) and all(
            m.startswith("ignored a Telegram button press from chat ") for m in logged
        ), logged
        assert not any(head in m or "mg:" in m for m in logged)
        assert requests(w) == [] and presses(w) == 0
        w.record("3 not the operator: no answer, nothing written, chat id logged",
                 answers=strangers, logged=logged)  # fmt: skip

        # 4. the head moved since the notice: the lane's head_moved
        read_watch(w, t, "e" * 40)
        moved = tap(w, data, message_id=sent["message_id"])
        assert moved == actions.REFUSALS["head_moved"]
        assert requests(w) == [] and presses(w) == 0
        # a forged head (or one cut short) binds nothing either
        read_watch(w, t, head)
        bad = [
            tap(w, f"mg:{t}:{head[:39]}", message_id=sent["message_id"]),
            tap(w, f"mg:{t}:{'f' * 40}", message_id=sent["message_id"]),
        ]
        assert bad[0] == INVALID_BUTTON and bad[1] == actions.REFUSALS["head_moved"]
        assert requests(w) == []
        w.record("4 a moved or forged head: refused, nothing written",
                 moved=moved, cut=bad[0], forged=bad[1])  # fmt: skip

        # 5. the operator's tap: one request; the same tap again: the same row
        first = tap(w, data, message_id=sent["message_id"])
        again = tap(w, data, message_id=sent["message_id"])
        assert (first, again) == (MERGE_PRESSED, MERGE_UNDER_WAY)
        rows = requests(w)
        assert len(rows) == 1 and presses(w) == 1
        assert rows[0] == {
            "watch_id": watch, "decided_head": head, "head": head,
            "state": "waiting", "requested_by": "operator", "via": "telegram",
        }  # fmt: skip
        w.record("5 one press through the lane, via telegram; twice is one row",
                 first=first, again=again, requests=rows)  # fmt: skip

        # 6. the flag turned off: the old button is refused
        w.call(w.core.conn.execute, "DELETE FROM merge_requests")
        w.edit_settings(telegram={"merge_button": False})
        w.restart()
        read_watch(w, t, head)
        off = tap(w, data, message_id=sent["message_id"])
        assert off == INVALID_BUTTON and requests(w) == []
        w.record("6 the flag turned off: the posted Merge is refused", ack=off)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "merge_on")


def test_a_plan_tap_after_a_newer_plan_was_asked_is_refused(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, agent = w.composed_with_build_agent(w.agents)
        acts_on_answers(w, t, agent)
        w.agents.commit_plan(agent, PLAN_PATH, PLAN)
        ref = {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"}
        assert not w.brain_call("request_plan_approval", ref)["is_error"]
        v1 = w.pending_question(t)
        msg = w.wait(lambda: message_of(w, v1.id), "plan v1 on Telegram")
        approve = next(
            b["callback_data"] for r in msg["buttons"] for b in r
            if b["text"] == "Approve"
        )  # fmt: skip
        r = w.answer(v1.id, {"action": "comment", "text": "Add a logout test"})
        assert r.status_code == 200, r.text
        w.agents.commit_plan(agent, PLAN_PATH, PLAN + "\nv2\n")
        assert not w.brain_call("request_plan_approval", ref)["is_error"]
        v2 = w.pending_question(t)
        assert v2.id != v1.id
        ack = tap(w, approve, message_id=msg["message_id"])
        assert ack is not None and ack.startswith("Already answered"), ack
        row = w.rows(
            "SELECT plan_question_id, plan_approved_at FROM composed_tasks"
            " WHERE task_id = ?", t,
        )[0]  # fmt: skip
        assert row == {"plan_question_id": v2.id, "plan_approved_at": None}
        assert w.pending_question(t).id == v2.id
        w.record("1 v1's Approve after v2 was asked: refused, v2 still waits",
                 ack=ack, composed=row)  # fmt: skip
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "plan_v1_after_v2")


# --- Always allow behind More -------------------------------------------------


def verdict(got: object) -> str:
    return "allow" if isinstance(got, PermissionResultAllow) else "deny"


def test_always_allow_sits_behind_more(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch, claude="capture", accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=4, telegram={"always_behind_more": True})
    w.start()
    try:
        edits = _markup_edits(w)
        runs = [
            w.start_task(title, mode="plan", body=body)[1]
            for title, body in (("Ledger 009", "Summarise the ledger."),
                                ("Readme 010", "Tidy the readme."))
        ]  # fmt: skip
        opts = [w.claude_client(r["id"]).options for r in runs]
        calls = [
            w.call(
                lambda o=o, c=c: asyncio.ensure_future(
                    o.can_use_tool("Bash", {"command": c}, CTX)
                )
            )
            for o, c in zip(opts, (READ_A, READ_B), strict=True)
        ]
        qs = [
            w.wait(
                lambda r=r: w.call(w.core.pending_question_for, r["id"]),
                "a permission question",
            )
            for r in runs
        ]

        # 1. the batch: no one-tap Always; a forged batch Always is refused
        batch = w.wait(
            lambda: next(
                (m for m in w.telegram.sent if m["text"].startswith("❓ 2 ")), None
            ),
            "the batch on Telegram",
        )
        assert labels(batch["buttons"]) == [["Allow all 2", "Review each"]]
        bid = datas(batch["buttons"])[0].split(":")[1]
        forged = tap(w, f"b:{bid}:w", message_id=batch["message_id"])
        assert forged == INVALID_BUTTON
        assert w.call(grants.stored, w.core) == []
        w.record("1 the batch has no Always; its forged Always is refused",
                 buttons=labels(batch["buttons"]), forged=forged)  # fmt: skip

        # 2. Review each: each card is Deny, Allow once, then More…
        posted = tap(w, f"b:{bid}:r", message_id=batch["message_id"])
        assert posted == "Posted 2 requests one by one below."
        card = w.wait(lambda: message_of(w, qs[0].id), "the first card")
        other = w.wait(lambda: message_of(w, qs[1].id), "the second card")
        assert labels(card["buttons"]) == [["Deny", "Allow once"], ["More…"]]
        assert datas(card["buttons"]) == [
            f"a:{qs[0].id}:n", f"a:{qs[0].id}:y", f"a:{qs[0].id}:m",
        ]  # fmt: skip
        w.record("2 a card: Deny, Allow once, More…", buttons=labels(card["buttons"]))

        # 3. More on another message than the card's own edits nothing
        wrong = tap(w, f"a:{qs[0].id}:m", message_id=other["message_id"])
        assert wrong == INVALID_BUTTON and edits == []

        # 4. More edits the card's own keyboard to the offer and Back
        more = tap(w, f"a:{qs[0].id}:m", message_id=card["message_id"])
        assert more == "" and len(edits) == 1
        (chat, mid, shown) = edits[0]
        web = next(
            c["offer"] for c in w.api("GET", "/api/approvals").json()["cards"]
            if c["question_id"] == qs[0].id
        )  # fmt: skip
        core_offer = w.call(
            lambda: approvals.card(w.manager, w.core.get_question(qs[0].id)).offer
        )
        offer = {"label": web["label"], "kinds": web["kinds"],
                 "role": core_offer.role, "repo": core_offer.repo}  # fmt: skip
        assert core_offer.label == web["label"]
        assert list(core_offer.kinds) == web["kinds"]
        assert (chat, mid) == (CHAT, card["message_id"])
        assert labels(shown) == [[offer["label"]], ["Back"]]
        assert datas(shown) == [f"a:{qs[0].id}:w", f"a:{qs[0].id}:b"]
        # a double tap on More: Telegram's "not modified" is no failure
        twice = tap(w, f"a:{qs[0].id}:m", message_id=card["message_id"])
        assert twice == "" and len(edits) == 1
        # 5. Back restores it
        back = tap(w, f"a:{qs[0].id}:b", message_id=card["message_id"])
        assert back == "" and edits[1][2] == card["buttons"]
        w.record("3 More shows the offer and Back on that message; Back restores",
                 wrong_message=wrong, after_more=labels(shown), more_twice=twice,
                 after_back=labels(edits[1][2]))  # fmt: skip

        # 6. More, then Always: Core's offer, field by field, as on the web
        tap(w, f"a:{qs[0].id}:m", message_id=card["message_id"])
        always = tap(w, f"a:{qs[0].id}:w", message_id=card["message_id"])
        assert always is not None and always.startswith("✓ Always allowing"), always
        (g,) = w.call(grants.stored, w.core)
        assert list(g.kinds) == offer["kinds"]
        assert list(g.roles) == [offer["role"]] and g.repo == offer["repo"]
        got = [
            w.wait(lambda c=c: w.call(c.done) and w.call(c.result), "a run goes on")
            for c in calls
        ]
        assert [verdict(x) for x in got] == ["allow", "allow"]
        w.record(
            "4 Always (after More) is Core's offer, field by field",
            ack=always, offer=offer,
            grant={"kinds": list(g.kinds), "roles": list(g.roles), "repo": g.repo,
                   "created_by": g.created_by},
            runs=[verdict(x) for x in got],
        )  # fmt: skip

        # 7. More and Back on an answered card edit nothing
        n = len(edits)
        late = [
            tap(w, f"a:{qs[0].id}:m", message_id=card["message_id"]),
            tap(w, f"a:{qs[1].id}:b", message_id=other["message_id"]),
        ]
        assert all(x is not None and x.startswith("Already answered") for x in late)
        assert len(edits) == n
        w.record("5 More / Back on an answered card: the answered text, no edit",
                 acks=late)  # fmt: skip
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "always_behind_more")

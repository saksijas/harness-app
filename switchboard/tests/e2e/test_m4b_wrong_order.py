"""M4b scenario 2 (plan Task 18; spec §2.2, §3.3, §4.2): wrong order and
dependency errors, refused before any row is written.

Failure modes, written down first:
(1) a refused request writes a row (review, task, workflow, snapshot, event);
(2) a stack listed top first is accepted, or refused without the order it
    should have been (`suggested_order`), or the suggestion is not a chain
    the API then accepts;
(3) the orchestrator retries a wrong order with its own guess in the same
    wake instead of relaying the suggestion and waiting for the user's yes;
(4) PRs that do not form one chain (all on main), a merged PR, two repos, an
    unregistered repo, a duplicate, too many PRs or a non-PR link are
    accepted, or refused with the wrong kind;
(5) a PR amended without restacking the PRs above it is reviewed against a
    base that is no longer its parent (`not_restacked` must name #12);
(6) a fork PR is refused at the top (where it is fine) or accepted below
    the top (where nothing can be stacked on it);
(7) a non-user wake starts (or drafts) a stack review; a draft cannot be
    started from the dashboard;
(8) anything is written to GitHub (forbidden gh calls, moved remote refs).
"""

import json

from tests.e2e.m4b_harness import (
    StackWorld,
    post_stack,
    refusal,
    set_pr_state,
    stack_brain,
    stack_call,
)

OTHER = "https://github.com/octo/other/pull/5"


def _close(w: StackWorld, task_id: str) -> str:
    r = w.api("POST", f"/api/tasks/{task_id}/close", json={"status": "cancelled"})
    assert r.status_code == 200, r.text
    w.settle()
    return r.json()["status"]


def _brain_turns(w: StackWorld, start: int) -> list[dict]:
    """The brain's tool calls since `start`: the tool, the PR numbers it
    passed, whether it was an error, and the result text."""
    out = []
    for c in w.brain_calls[start:]:
        args = dict(c["args"])
        if "pr_urls" in args:
            args["pr_urls"] = [int(u.rsplit("/", 1)[1]) for u in args["pr_urls"]]
        out.append({"tool": c["tool"], "args": args, "is_error": c["is_error"],
                    "result": c["result"]})  # fmt: skip
    return out


def _chat_turn(w: StackWorld, text: str) -> list[dict]:
    """The operator writes in the chat; the brain's tool calls of that wake
    (it always ends with `reply_to_user`)."""
    start = len(w.brain_calls)
    w.chat(text)
    w.wait(
        lambda: any(c["tool"] == "reply_to_user" for c in w.brain_calls[start:]),
        "the orchestrator's reply",
    )
    w.settle()
    return _brain_turns(w, start)


def test_m4b_wrong_order(tmp_path, monkeypatch):
    stack_brain(monkeypatch)
    w = StackWorld(tmp_path, monkeypatch)
    w.start()
    try:
        _scenario(w)
    finally:
        w.stop()


def _scenario(w: StackWorld) -> None:
    r = w.remote
    refused: list[dict] = []

    # (2) top first: the suggestion, then the suggestion accepted.
    case = refusal(w, "top first", (12, 11, 13))
    assert (case["status"], case["kind"]) == (422, "wrong_order")
    assert case["suggested_order"] == [11, 12, 13]
    refused.append(case)
    resp = post_stack(w, case["suggested_order"])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert [p["number"] for p in body["snapshot"]["prs"]] == [11, 12, 13]
    w.record("resubmitted", status=resp.status_code, review=body["id"],
             snapshot=body["snapshot"]["id"],
             workflow_status=body["snapshot"]["workflow_status"],
             closed=_close(w, body["snapshot"]["task_id"]))  # fmt: skip

    # (3) through the orchestrator: relay the suggestion, retry after "yes".
    reviews = w.row_counts()["stack_reviews"]
    first = _chat_turn(w, f"review this stack: {r.url(12)} {r.url(11)} {r.url(13)}")
    create, reply = first
    assert create["tool"] == "create_stack_review" and create["is_error"]
    assert create["args"]["pr_urls"] == [12, 11, 13]
    assert "(wrong_order)" in create["result"]
    assert (
        "suggested order: #11, #12, #13 (tell the user and ask before "
        in (create["result"])
    )
    assert reply["tool"] == "reply_to_user"
    assert "Suggested order: #11, #12, #13." in reply["args"]["text"]
    assert w.row_counts()["stack_reviews"] == reviews  # nothing until the yes
    second = _chat_turn(w, "yes")
    create2, reply2 = second
    assert reply2["tool"] == "reply_to_user"
    assert reply2["args"]["text"].startswith("Started the stack review: ")
    assert create2["tool"] == "create_stack_review" and not create2["is_error"]
    assert create2["args"]["pr_urls"] == [11, 12, 13]
    started = json.loads(create2["result"])
    assert started["started"] is True and started["prs"] == [11, 12, 13]
    assert started["status"] == "active"
    w.record("orchestrator", first=first, second=second,
             closed=_close(w, started["task_id"]))  # fmt: skip

    # (4) dependency and input errors.
    r.set_base(12, "main")
    r.set_base(13, "main")
    refused.append(refusal(w, "all on main", (11, 12, 13)))
    r.set_base(12, "stack-a")
    r.set_base(13, "stack-b")
    set_pr_state(w, 11, "MERGED")
    refused.append(refusal(w, "merged bottom", (11, 12, 13)))
    set_pr_state(w, 11, "OPEN")
    refused.append(refusal(w, "two repos", raw=[r.url(11), OTHER, r.url(13)]))
    refused.append(refusal(w, "unregistered repo", raw=[OTHER, OTHER[:-1] + "6"]))
    refused.append(refusal(w, "duplicate", (11, 11)))
    refused.append(refusal(w, "too many", tuple(range(11, 20))))
    refused.append(
        refusal(w, "an issue link", raw=["https://github.com/octo/app/issues/11"])
    )

    # (6) a fork PR: fine at the top, refused below it.
    r.add_fork_pr(14, "stack-b", {"api/fork.py": "FORK = 1\n"})
    top = post_stack(w, (11, 12, 14))
    assert top.status_code == 201, top.text
    tsnap = top.json()["snapshot"]
    assert [p["number"] for p in tsnap["prs"]] == [11, 12, 14]
    assert tsnap["prs"][2]["is_cross_repo"] is True
    assert tsnap["prs"][2]["head_sha"] == r.pull_sha(14)
    w.record("fork on top", status=top.status_code, snapshot=tsnap["id"],
             prs=[[p["number"], p["is_cross_repo"], p["head_sha"]]
                  for p in tsnap["prs"]],
             closed=_close(w, tsnap["task_id"]))  # fmt: skip
    refused.append(refusal(w, "fork in the middle", (11, 12, 14, 13)))

    # (7) a non-user wake creates nothing; a dashboard draft starts on /start.
    rows = w.row_counts()
    idle = w.call(
        w.brain.call_in_wake,
        "run_idle",
        "create_stack_review",
        {"pr_urls": [r.url(n) for n in (11, 12, 13)], "start": True},
    )
    assert idle.get("is_error") is True
    assert "only during a wake caused by a user message" in idle["content"][0]["text"]
    # Only the orchestrator's own tool-call audit event is new.
    after = w.row_counts()
    assert after == {**rows, "events": rows["events"] + 1}, (rows, after)
    audit = w.call(
        lambda: w.core.conn.execute(
            "SELECT subject_type, kind FROM events ORDER BY id DESC LIMIT 1"
        ).fetchone()
    )
    assert audit["subject_type"] == "orchestrator", tuple(audit)
    draft = post_stack(w, (11, 12, 13), start=False)
    assert draft.status_code == 201, draft.text
    dbody = draft.json()
    assert dbody["snapshot"] is None and dbody["draft_task_id"]
    started = stack_call(w, "start")
    assert started.status_code == 200, started.text
    sbody = started.json()
    assert sbody["draft_task_id"] is None
    assert sbody["snapshot"]["seq"] == 1
    assert sbody["snapshot"]["task_id"] == dbody["draft_task_id"]
    again = w.api("POST", f"/api/stack-reviews/{dbody['id']}/start")
    assert again.status_code == 409 and again.json()["detail"]["kind"] == "not_draft"
    w.record("run_idle wake then draft",
             idle=idle["content"][0]["text"], draft_task=dbody["draft_task_id"],
             started_snapshot=sbody["snapshot"]["id"],
             workflow_status=sbody["snapshot"]["workflow_status"],
             second_start=[again.status_code, again.json()["detail"]["kind"]],
             closed=_close(w, sbody["snapshot"]["task_id"]))  # fmt: skip

    # (5) #11 amended, #12 and #13 not restacked.
    r.amend(11, {"core/queue.py": "class Queue:\n    pass\n"})
    case = refusal(w, "amended without restacking", (11, 12, 13))
    assert case["kind"] == "not_restacked" and case["reason"].startswith("PR #12 ")
    refused.append(case)

    kinds = [[c["case"], c["status"], c["kind"]] for c in refused]
    assert kinds == [
        ["top first", 422, "wrong_order"],
        ["all on main", 422, "not_a_stack"],
        ["merged bottom", 422, "not_open"],
        ["two repos", 422, "mixed_repos"],
        ["unregistered repo", 422, "not_registered"],
        ["duplicate", 422, "duplicate"],
        ["too many", 422, "too_many"],
        ["an issue link", 422, "bad_url"],
        ["fork in the middle", 422, "fork_below_top"],
        ["amended without restacking", 422, "not_restacked"],
    ]
    assert w.forbidden_gh_calls() == []  # (8)
    assert w.remote_refs_unchanged()
    w.record("refusals", refusals=refused, gh_calls=w.gh_call_shapes(),
             forbidden_gh_calls=w.forbidden_gh_calls(),
             remote_refs_unchanged=w.remote_refs_unchanged())  # fmt: skip
    w.write_artifact("m4b_wrong_order")

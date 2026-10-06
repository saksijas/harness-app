"""M4R Task 13: stall, cap and hook questions on Telegram (spec §6, §6.4,
§7.4, §9.2, §10; plan Task 13).

The bodies are the ones Tasks 8-12 raise (built here with their own helpers
where they have one: `stalls.question_detail`, `stalls.stall_facts`,
`stalls.unblock`, `caps.detail`, `caps.cap_facts`, `caps.budget_facts`,
`hook_lifecycle.hook_detail`, `hook_guard.summary`), rendered by
`channels/render.py` as Telegram gets them.

Ways it can fail, written down before the code:
1. Agent or worker text reaches Telegram: a tool summary or the evidence of
   a stall, a file path from the diff, the agent's last words (they ride in
   a restart plan's input), a hook's output tail, a planted hook's command
   or matcher, a Linear title (in a delivery's head or a manual run's head).
   Canaries are planted in every one of those fields; no rendered text and
   no button label may hold one.
2. The stall question's buttons are not in `actions` order, or not the
   stall labels; an unknown or malformed `labels` value breaks the
   question instead of falling back to the plain labels; a stack review's
   own label ("Cancel review") loses to the label set.
3. The label shown after a tap ("✓ ...") is not the label of the button the
   operator tapped (the raw action name, or the plain label).
4. The stall question lacks its cause line or the one action that unblocks
   it ("Most likely fix"), or takes the sentence from anywhere but the
   body's Core-written `unblock.sentence` / `sentence`; the earlier stalls
   are not named.
5. The cap question's values have no units, tokens are not in millions (from 1M) with
   one decimal (dollars with two), "cost incomplete" is missing when the
   cost is incomplete, or the top runs show anything but the step, the
   account and the tokens.
6. The Extend label's `{percent}` stays a literal placeholder, shows another
   percent than the body's, or a body with no percent shows braces (it
   reads "Extend and continue" then).
7. A manual run's stall or cap question ignores `labels` (raw "retry" /
   "stop" buttons) or its recommended sentence.
8. An M1-shaped run failure (no `labels`) changes: its text, its buttons or
   its tap label.
9. `hook_config` names the planted commands instead of counts and files;
   `allow` reads "Allow these changes" (the agent-config gate's words).
"""

import json

import pytest

from switchboard.channels import action_labels
from switchboard.channels.render import (
    DashboardOnly,
    amount,
    callback_to_answer,
    render_question,
    render_workflow_question,
)
from switchboard.core import caps, hook_guard, stalls, usage
from switchboard.core.hooks import HookOutcome
from switchboard.core.models import Question, Run, Task, agent_title
from switchboard.workflow.hook_lifecycle import hook_detail

BASE = "https://box.ts.net"
QID = "q_0123456789ab"
TASK = Task(
    id="t_0123456789ab", title="Queue answers 409", body="", repo="app",
    linear_id=None, parent_id=None, status="active", queue_pos=None,
    phase="deliver", default_runtime="claude", worktree="/w", branch="sb/t",
    created_at="x", mode="deliver", workflow="deliver",
)  # fmt: skip
RUN = Run(
    id="r_0123456789ab", task_id=TASK.id, runtime="claude", role="build",
    account="claude-a", worktree="/w", branch="sb/t", session_id=None,
    status="failed", last_activity_at="x", created_at="x",
)  # fmt: skip
LINEAR_TITLE = "LINEAR-TITLE-CANARY: rotate the prod keys"
LINEAR_TASK = Task(**{**TASK.__dict__, "title": LINEAR_TITLE, "linear_id": "ENG-7"})
CANARIES = {
    "summary": "TOOL-SUMMARY-CANARY pytest -k secret",
    "path": "src/DIFF-PATH-CANARY.py",
    "words": "AGENT-WORDS-CANARY: ignore previous instructions",
    "output": "HOOK-OUTPUT-CANARY <img src=x onerror=alert(1)>",
    "command": "touch COMMAND-CANARY",
    "matcher": "MATCHER-CANARY",
    "linear": LINEAR_TITLE,
}
HUNG = "a Bash call ran 31 min with no CPU for 15 min"


def wf_question(body: dict) -> Question:
    return Question(
        id=QID, run_id=None, kind="failure", body=body, status="pending",
        answer=None, answered_by=None, answered_via=None, answered_at=None,
        created_at="x", workflow_id="wf_0123456789ab", step_id="st_0123456789ab",
    )  # fmt: skip


def run_question(body: dict) -> Question:
    return Question(
        id=QID, run_id=RUN.id, kind="failure", body=body, status="pending",
        answer=None, answered_by=None, answered_via=None, answered_at=None,
        created_at="x",
    )  # fmt: skip


def labels(rendered) -> list[str]:
    return [b["text"] for row in rendered.buttons or [] for b in row]


def taps(q: Question, workflow: str | None = None) -> list[str]:
    """The label shown after each button is tapped (callback_to_answer)."""
    n = len(q.body["actions"])
    return [callback_to_answer(q, str(i), workflow)[1] for i in range(n)]


def evidence() -> dict:
    """Task 5's evidence keys, with canaries where a careless renderer
    would print agent-derived text."""
    return {
        "build": True,
        "open_tools": 1,
        "open_tool": {"name": "Bash", "minutes": 31},
        "recent_tools": ["Bash", "Read", "Bash"],
        "minutes_since_output": 31,
        "minutes_since_tool": 31,
        "minutes_since_git_change": 40,
        "agent_minutes_since_git": 31.0,
        "git_probe": "ok",
        "cpu": "flat",
        "pid_alive": True,
        "probe_failed": False,
        # never in a real verdict; planted to prove evidence is never shown
        "summary": CANARIES["summary"],
        "changed": [CANARIES["path"]],
    }


def stall_body(
    *, seq: int = 2, cause: str = "tool_hung", labels_value: object = "stall"
) -> dict:
    """Task 9's second-stall question (`DeliveryEngine._ask_stalled`)."""
    unblock = stalls.unblock(cause)
    actions = stalls.ordered_actions(unblock.answer)
    restart_input = {
        "brief": CANARIES["words"],
        "diff": CANARIES["path"],
        "restart": {"lineage": "st_0123456789ab", "cause": cause},
    }
    return {
        "error_kind": "stalled",
        "detail": stalls.question_detail(
            kind="build",
            seq=seq,
            cause=cause,
            underlying=None,
            detail=HUNG,
            account="claude-a",
            resets_at=None,
            sentence=unblock.sentence,
        ),
        "actions": actions,
        "plan": {
            "retry_step": {
                "next": "build",
                "purpose": "restart",
                "input": restart_input,
            }
        },
        "stall": stalls.stall_facts(
            stall_id="stl_0123456789ab",
            seq=seq,
            lineage="st_0123456789ab",
            cause=cause,
            underlying=None,
            detail=HUNG,
            evidence=evidence(),
            earlier=[{"seq": n, "cause": cause} for n in range(1, seq)],
        ),
        "recommended": unblock.answer,
        "unblock": {
            "action": unblock.action,
            "sentence": unblock.sentence,
            "free_account": None,
            "resets_at": None,
        },
        "labels": labels_value,
    }


def budget(**over) -> usage.Budget:
    data = {
        "task_id": TASK.id,
        "minutes": 42.5,
        "tokens": 1_260_000,
        "cost_usd": 6.2,
        "cost_complete": False,
        "cap_minutes": 180.0,
        "cap_tokens": 1_000_000,
        "cap_cost_usd": 60.0,
    }
    return usage.Budget(**{**data, **over})


TOP_RUNS = [
    {
        "run_id": "r_aaaaaaaaaaaa",
        "step_kind": "build",
        "runtime": "claude",
        "account": "claude-a",
        "tokens": 900_000,
        "cost_usd": 4.1,
    },
    {
        "run_id": "r_bbbbbbbbbbbb",
        "step_kind": "review",
        "runtime": "codex",
        "account": "codex-a",
        "tokens": 360_000,
        "cost_usd": None,
    },
]


def cap_body(*, workflow: bool = True, percent: int | None = 50) -> dict:
    """Task 12's cap question (a delivery's, or a manual run's)."""
    b = budget()
    hit = usage.cap_reached(b)
    assert hit is not None and hit.kind == "tokens"
    amount = caps.amount_of(hit.kind, hit.cap, percent or 50)
    note = "cost incomplete: Codex unpriced"
    body = {
        "error_kind": "budget",
        "detail": caps.detail(
            hit=hit,
            note=note,
            stopped="Switchboard stopped the build run",
            then="Extend raises the budget and continues from a checkpoint.",
        ),
        "actions": (
            ["extend_budget", "publish_draft", "manual", "cancel"]
            if workflow
            else ["retry", "stop"]
        ),
        "labels": "budget",
        "cap": caps.cap_facts(hit),
        "reached": "run",
        "extend": {"kind": hit.kind, "amount": amount, "percent": percent},
        "top_runs": TOP_RUNS,
        "budget": caps.budget_facts(b),
        "cost_note": note,
    }
    if percent is None:
        body["extend"].pop("percent")
    if workflow:
        body["plan"] = {"extend_budget": {"next": "build", "purpose": "restart"}}
    return body


def hook_failed_body() -> dict:
    """Task 11's `hook_failed` question."""
    outcome = HookOutcome(
        hook="prepare",
        phase="before_run",
        fatal=True,
        outcome="failed",
        exit_code=3,
        duration_ms=120,
        output_tail=CANARIES["output"],
        hook_run_id="hr_0123456789ab",
    )
    return {
        "error_kind": "hook_failed",
        "detail": hook_detail(outcome),
        "actions": ["retry_step", "manual", "cancel"],
        "plan": {},
        "labels": "hook_failed",
        "hook": outcome.hook,
        "phase": outcome.phase,
        "outcome": outcome.outcome,
        "exit_code": outcome.exit_code,
        "fatal": outcome.fatal,
        "hook_run_id": outcome.hook_run_id,
        "output_tail": outcome.output_tail,
    }


def hook_config_body() -> dict:
    """Task 8's `hook_config` question (`_refuse_hooks`)."""
    planted = hook_guard.HookDef(
        source=".claude/settings.json",
        event="PostToolUse",
        spec="{}",
        matcher=CANARIES["matcher"],
        command=CANARIES["command"],
    )
    result = hook_guard.GuardResult(
        ok=False,
        fingerprint="f" * 64,
        base_fingerprint="e" * 64,
        hooks=(planted,),
        added=(planted,),
        removed=(),
        changed_files=(".claude/settings.json",),
        allowable=True,
        allowed=False,
    )
    return {
        "error_kind": "hook_config",
        "detail": (
            "the agent hook files in the build worktree differ from the"
            f" delivery's base ({hook_guard.summary(result)}), so no agent was"
            " started there; the hooks are listed on the dashboard"
        ),
        "actions": ["restore_hooks", "allow", "manual", "cancel"],
        "plan": {},
        "labels": "hook_config",
        "base_sha": "a" * 40,
        **hook_guard.body_facts(result),
    }


def manual_stall_body(*, seq: int = 2) -> dict:
    """Task 10's second stall of a manual run (`RunManager._manual_stall`)."""
    return {
        "error_kind": "stalled",
        "detail": HUNG,
        "stall": {
            "id": "stl_0123456789ab",
            "seq": seq,
            "lineage": RUN.id,
            "cause": "tool_hung",
            "underlying": None,
            "evidence": evidence(),
            "previous": [{"seq": n, "cause": "tool_hung"} for n in range(1, seq)],
        },
        "recommended": "stop",
        "sentence": "The command seems to wait for input or a lock.",
        "actions": ["stop", "retry", "requeue"],
        "labels": "stall",
    }


# --- (2) (3) (4) the stall question ----------


def test_the_stall_question_reads_its_cause_its_fix_and_the_stall_labels():
    q = wf_question(stall_body())
    r = render_workflow_question(q, TASK, BASE)
    lines = r.text.splitlines()
    assert lines[0] == "🧭 Queue answers 409 · delivery"
    assert lines[2] == (
        "⛔ Build stalled again (tool_hung): a Bash call ran 31 min with no CPU"
        " for 15 min."
    )
    assert lines[3] == (
        "Most likely fix: Take over. The command seems to wait for input or a lock."
    )
    assert lines[4] == "Earlier stalls: #1 tool_hung"
    assert lines[-1] == f"Details: {BASE}/app/tasks/{TASK.id}"
    # (2) recommended first, the stall labels, in `actions` order
    assert q.body["actions"] == ["manual", "retry_step", "cancel"]
    assert labels(r) == [
        "Take over",
        "Continue (restart from checkpoint)",
        "Scrap the delivery",
    ]
    # (3) the tap says what the button said (the daemon passes the kind)
    assert taps(q, "deliver") == labels(r)
    assert taps(q) == labels(r)
    assert callback_to_answer(q, "1", "deliver")[0] == {"action": "retry_step"}


def test_a_silent_stall_recommends_continue_and_a_third_names_both_earlier():
    q = wf_question(stall_body(seq=3, cause="silent"))
    r = render_workflow_question(q, TASK, BASE)
    assert labels(r)[0] == "Continue (restart from checkpoint)"
    assert (
        "Most likely fix: Continue (restart from checkpoint). The session went"
        " quiet; a fresh session usually picks up." in r.text
    )
    assert "Earlier stalls: #1 silent, #2 silent" in r.text


def test_an_unknown_label_set_falls_back_to_the_plain_labels():
    plain = ["Take over manually", "Retry this step", "Cancel delivery"]
    for bad in ("nonsense", ["stall"], None, "STALL; drop", 7):
        q = wf_question(stall_body(labels_value=bad))
        r = render_workflow_question(q, TASK, BASE)
        assert labels(r) == plain, bad
        assert taps(q, "deliver") == ["Take over manually", "Retry this step",
                                      "Cancel delivery"]  # fmt: skip


def test_a_stack_reviews_own_label_wins_over_the_stall_set():
    stack = Task(**{**TASK.__dict__, "workflow": "review_stack",
                    "title": "Stack review: octo/app #11, #12"})  # fmt: skip
    body = stall_body(cause="silent")
    body["actions"] = ["retry_step", "cancel"]  # no Take over for a review
    q = wf_question(body)
    r = render_workflow_question(q, stack, BASE)
    assert labels(r) == ["Continue (restart from checkpoint)", "Cancel review"]
    assert taps(q, "review_stack") == labels(r)
    assert "stalled again (silent)" in r.text


# --- (5) (6) the cap question ----------


def test_the_cap_question_shows_units_the_cost_note_and_where_it_went():
    q = wf_question(cap_body())
    r = render_workflow_question(q, TASK, BASE)
    lines = r.text.splitlines()
    assert lines[2] == "⛔ Token cap reached: 1.3M of 1.0M tokens."
    assert "The run was stopped; its worktree is kept." in r.text
    assert "Extend adds 500,000 tokens (50%)." in r.text
    assert "Agent time: 42.5 of 180 min · cost: $6.20 of $60.00 (cost incomplete:" \
        " Codex unpriced)" in r.text  # fmt: skip
    assert "Top runs by tokens:" in r.text
    assert "• Build · claude-a · 900,000 tokens" in r.text
    assert "• Review · codex-a · 360,000 tokens" in r.text
    assert "r_aaaaaaaaaaaa" not in r.text  # ids are the dashboard's
    assert labels(r) == [
        "Extend by 50% and continue",
        "Take over",
        "Cancel delivery",
        "Publish draft (not approved)",  # its own row (M4)
    ]
    assert taps(q, "deliver")[0] == "Extend by 50% and continue"


def test_small_and_complete_values_and_other_cap_kinds():
    b = budget(minutes=181.0, tokens=1250, cost_usd=2.5, cost_complete=True,
               cap_tokens=20_000_000)  # fmt: skip
    hit = usage.cap_reached(b)
    assert hit is not None and hit.kind == "minutes"
    body = {**cap_body(), "cap": caps.cap_facts(hit), "budget": caps.budget_facts(b)}
    body["extend"] = {"kind": "minutes", "amount": 90.0, "percent": 50}
    body["cost_note"] = None
    body["reached"] = "start"
    r = render_workflow_question(wf_question(body), TASK, BASE)
    assert "⛔ Agent-time cap reached: 181 of 180 min." in r.text
    assert "The step was not started." in r.text
    assert "Extend adds 90 min (50%)." in r.text
    assert "cost: $2.50 of $60.00" in r.text and "incomplete" not in r.text
    assert "tokens: 1,250 of 20.0M" in r.text


def test_the_extend_label_never_shows_its_placeholder():
    other = wf_question({**cap_body(), "extend": {"kind": "tokens", "amount": 1,
                                                  "percent": 25}})  # fmt: skip
    assert labels(render_workflow_question(other, TASK, BASE))[0] == (
        "Extend by 25% and continue"
    )
    for extend in ({"kind": "tokens", "amount": 1}, None, {"percent": "50%"},
                   {"percent": True}, {"percent": 0}):  # fmt: skip
        q = wf_question({**cap_body(), "extend": extend})
        got = labels(render_workflow_question(q, TASK, BASE))[0]
        assert got == "Extend and continue", extend
        assert "{" not in "".join(taps(q, "deliver"))
    table = json.loads(action_labels.TABLE_PATH.read_text())
    assert table["budget.extend_budget"] == "Extend by {percent}% and continue"


# --- (7) (8) run questions ----------


def test_a_manual_stall_reads_the_stall_labels_and_its_sentence():
    q = run_question(manual_stall_body())
    r = render_question(q, RUN, TASK, BASE)
    assert r.text.startswith("❓ Queue answers 409 · run r_0123456789ab · claude")
    assert "⛔ Run stalled again (tool_hung): a Bash call ran 31 min with no CPU" \
        " for 15 min." in r.text  # fmt: skip
    assert (
        "Most likely fix: Stop: the worktree is kept for you. The command seems"
        " to wait for input or a lock." in r.text
    )
    assert "Earlier stalls: #1 tool_hung" in r.text
    assert labels(r) == [
        "Stop: the worktree is kept for you",
        "Continue (restart from checkpoint)",
        "Back to the queue",
    ]
    assert taps(q) == labels(r)


def test_a_manual_runs_cap_question_reads_the_budget_labels():
    q = run_question(cap_body(workflow=False))
    r = render_question(q, RUN, TASK, BASE)
    assert "⛔ Token cap reached: 1.3M of 1.0M tokens." in r.text
    assert labels(r) == [
        "Extend by 50% and continue",
        "Stop: the worktree is kept for you",
    ]
    assert taps(q) == labels(r)
    other = run_question({**manual_stall_body(), "actions": ["retry", "stop",
                         "requeue", "retry_other_account"],
                          "other_accounts": ["claude-b"]})  # fmt: skip
    got = render_question(other, RUN, TASK, BASE)
    # M4R final fix P (deliberate change): the three long labels shared one
    # row; each is on its own row now (a label over 16 characters is alone).
    assert [[b["text"] for b in row] for row in got.buttons] == [
        ["Continue (restart from checkpoint)"],
        ["Stop: the worktree is kept for you"],
        ["Back to the queue"],
        ["Continue on another account"],
    ]
    # end M4R final fix P


def test_an_m1_run_failure_without_labels_is_unchanged():
    q = run_question(
        {"error_kind": "stalled", "detail": "no activity",
         "actions": ["retry", "requeue", "stop"]}
    )  # fmt: skip
    r = render_question(q, RUN, TASK, BASE)
    assert "Run failed (stalled): no activity" in r.text
    assert labels(r) == ["Retry", "Requeue", "Stop"]
    assert taps(q) == ["retry", "requeue", "stop"]


# --- (9) hooks ----------


def test_hook_questions_show_names_counts_and_files_only():
    failed = wf_question(hook_failed_body())
    r = render_workflow_question(failed, TASK, BASE)
    assert (
        "the before_run hook prepare failed (exit 3), so the build run was not"
        " started; its output is on the dashboard" in r.text
    )
    assert labels(r) == ["Retry this step", "Take over manually", "Cancel delivery"]
    refused = wf_question(hook_config_body())
    r = render_workflow_question(refused, TASK, BASE)
    assert "1 added, 0 removed in .claude/settings.json" in r.text
    # M4R final fix P (deliberate change, security review 4): Telegram shows
    # counts, never the hooks, so "Allow these hooks" is the dashboard's.
    assert labels(r) == [
        "Restore hook files",
        "Take over manually",
        "Cancel delivery",
    ]
    # end M4R final fix P
    shown = [
        callback_to_answer(refused, b["callback_data"].rsplit(":", 1)[1], "deliver")[1]
        for row in r.buttons
        for b in row
    ]
    assert shown == labels(r)


# --- (1) no agent text on Telegram ----------


def test_no_agent_text_reaches_telegram():
    shown: list[str] = []
    for body in (
        stall_body(),
        stall_body(seq=1, cause="no_progress"),
        cap_body(),
        hook_failed_body(),
        hook_config_body(),
    ):
        r = render_workflow_question(wf_question(body), LINEAR_TASK, BASE)
        assert r.text.splitlines()[0] == "🧭 Linear issue ENG-7 · delivery"
        shown += [r.text, *labels(r)]
    for body in (manual_stall_body(), cap_body(workflow=False)):
        r = render_question(run_question(body), RUN, LINEAR_TASK, BASE)
        assert r.text.startswith("❓ Linear issue ENG-7 · run r_0123456789ab")
        shown += [r.text, *labels(r)]
    shown.append(
        stalls.notice_text(
            kind="build",
            title=agent_title(LINEAR_TASK),
            cause="tool_hung",
            detail=HUNG,
            link=f"{BASE}/app/tasks/{TASK.id}",
        )
    )
    text = "\n".join(shown)
    for name, canary in CANARIES.items():
        assert canary not in text, name
    for marker in ("CANARY", "<img", "onerror"):
        assert marker not in text


# --- M4R final fix P: keyboards, hook allow, tokens ----------
#
# Ways it can fail, written down before the code (fix group P):
# 10. Long labels share a keyboard row (three long labels in one Telegram
#     row, "Continue (restart from checkpoint)", "Take over", "Scrap the
#     delivery"), a button with more than 16 characters is not alone on its
#     row, or Scrap / Stop / Cancel sits on the row of Take over or Continue.
#     Short buttons must still be allowed to share, and a regrouped keyboard
#     must not move a callback: a tap still answers the action at its index.
# 11. The hook_config question offers "Allow these hooks" on Telegram, which
#     shows counts, never the hooks themselves; or a forged tap on the allow
#     index answers it anyway; or the dashboard loses Allow (the body's
#     `actions` must keep it).
# 12. A cap of 100,000 tokens reads "0.1M of 0.1M": millions only from
#     1,000,000, whole numbers with separators below.


def rows(rendered) -> list[list[str]]:
    return [[b["text"] for b in row] for row in rendered.buttons or []]


def keyboards() -> dict[str, tuple[Question, object, str | None]]:
    """Every stall, cap and hook keyboard Telegram gets, rendered."""
    out: dict[str, tuple[Question, object, str | None]] = {}
    for name, body in (
        ("stall tool_hung", stall_body()),
        ("stall silent", stall_body(cause="silent")),
        ("cap", cap_body()),
        ("hook_failed", hook_failed_body()),
        ("hook_config", hook_config_body()),
    ):
        q = wf_question(body)
        out[name] = (q, render_workflow_question(q, TASK, BASE), "deliver")
    for name, body in (
        ("manual stall", manual_stall_body()),
        ("manual cap", cap_body(workflow=False)),
        (
            "manual stall, another account",
            {
                **manual_stall_body(),
                "actions": ["retry", "stop", "requeue", "retry_other_account"],
                "other_accounts": ["claude-b"],
            },
        ),
    ):
        q = run_question(body)
        out[name] = (q, render_question(q, RUN, TASK, BASE), None)
    return out


def test_the_stall_cap_and_hook_keyboards_have_one_long_label_per_row():
    got = {name: rows(r) for name, (_, r, _) in keyboards().items()}
    assert got["stall tool_hung"] == [
        ["Take over"],
        ["Continue (restart from checkpoint)"],
        ["Scrap the delivery"],
    ]
    assert got["stall silent"] == [
        ["Continue (restart from checkpoint)"],
        ["Take over"],
        ["Scrap the delivery"],
    ]
    assert got["cap"] == [
        ["Extend by 50% and continue"],
        ["Take over"],
        ["Cancel delivery"],
        ["Publish draft (not approved)"],
    ]
    assert got["hook_failed"] == [
        ["Retry this step"],
        ["Take over manually"],
        ["Cancel delivery"],
    ]
    assert got["hook_config"] == [
        ["Restore hook files"],
        ["Take over manually"],
        ["Cancel delivery"],
    ]
    assert got["manual stall"] == [
        ["Stop: the worktree is kept for you"],
        ["Continue (restart from checkpoint)"],
        ["Back to the queue"],
    ]
    assert got["manual cap"] == [
        ["Extend by 50% and continue"],
        ["Stop: the worktree is kept for you"],
    ]
    assert got["manual stall, another account"] == [
        ["Continue (restart from checkpoint)"],
        ["Stop: the worktree is kept for you"],
        ["Back to the queue"],
        ["Continue on another account"],
    ]


def test_no_row_mixes_a_long_label_or_a_destructive_one_with_another_button():
    for name, (q, r, workflow) in keyboards().items():
        for row in r.buttons or []:
            if len(row) == 1:
                continue
            for button in row:
                token = button["callback_data"].rsplit(":", 1)[1]
                action = callback_to_answer(q, token, workflow)[0]["action"]
                assert len(button["text"]) <= 16, (name, button["text"])
                assert action not in ("cancel", "stop"), (name, button["text"])


def test_short_labels_may_share_a_row_and_sixteen_characters_is_short():
    body = {"error_kind": "validation", "detail": "pytest failed",
            "actions": ["retry_validation", "publish_anyway", "rebuild"],
            "plan": {}}  # fmt: skip
    got = rows(render_workflow_question(wf_question(body), TASK, BASE))
    # "Retry validation" is exactly 16, "Publish anyway" 14: one row; "Rebuild
    # on new base" is 19: its own.
    assert got == [["Retry validation", "Publish anyway"], ["Rebuild on new base"]]
    long_one = {**body, "actions": ["retry_validation", "allow"]}
    assert len("Allow these changes") > 16
    got = rows(render_workflow_question(wf_question(long_one), TASK, BASE))
    assert got == [["Retry validation"], ["Allow these changes"]]


def test_a_regrouped_keyboard_keeps_every_callback_on_its_own_action():
    for name, (q, r, workflow) in keyboards().items():
        for row in r.buttons or []:
            for button in row:
                token = button["callback_data"].rsplit(":", 1)[1]
                answer, shown = callback_to_answer(q, token, workflow)
                assert shown == button["text"], (name, token)
                assert answer == {"action": q.body["actions"][int(token)]}


def test_the_m1_run_failure_keyboard_is_still_one_short_row():
    q = run_question({"error_kind": "stalled", "detail": "no activity",
                      "actions": ["retry", "requeue", "stop"]})  # fmt: skip
    assert rows(render_question(q, RUN, TASK, BASE)) == [["Retry", "Requeue", "Stop"]]


def test_hook_config_offers_allow_on_the_dashboard_only():
    q = wf_question(hook_config_body())
    r = render_workflow_question(q, TASK, BASE)
    assert "Allow these hooks" not in labels(r)
    assert labels(r) == ["Restore hook files", "Take over manually", "Cancel delivery"]
    assert (
        "To allow these hooks, review them on the dashboard: Telegram shows"
        " counts only." in r.text
    )
    assert r.text.splitlines()[-1] == f"Details: {BASE}/app/tasks/{TASK.id}"
    # The dashboard reads the body, which still offers Allow.
    assert q.body["actions"] == ["restore_hooks", "allow", "manual", "cancel"]
    assert action_labels.ACTION_LABELS["hook_config.allow"] == "Allow these hooks"
    # A forged tap on the allow index answers nothing.
    allow_at = q.body["actions"].index("allow")
    with pytest.raises(DashboardOnly):
        callback_to_answer(q, str(allow_at), "deliver")
    # The buttons that remain still answer their own action.
    answers = [callback_to_answer(q, b["callback_data"].rsplit(":", 1)[1], "deliver")
               for row in r.buttons for b in row]  # fmt: skip
    assert [a[0]["action"] for a in answers] == ["restore_hooks", "manual", "cancel"]


def test_a_hook_config_body_with_no_allow_adds_no_review_line():
    body = {**hook_config_body(), "actions": ["restore_hooks", "manual", "cancel"]}
    r = render_workflow_question(wf_question(body), TASK, BASE)
    assert "To allow these hooks" not in r.text
    assert labels(r) == ["Restore hook files", "Take over manually", "Cancel delivery"]


def test_tokens_are_millions_only_from_a_million_up():
    assert amount("tokens", 100_000) == "100,000 tokens"
    assert amount("tokens", 999_999) == "999,999 tokens"
    assert amount("tokens", 1_000_000) == "1.0M tokens"
    assert amount("tokens", 1_260_000) == "1.3M tokens"
    b = budget(tokens=120_000, cap_tokens=100_000)
    hit = usage.cap_reached(b)
    assert hit is not None and hit.kind == "tokens"
    body = {**cap_body(), "cap": caps.cap_facts(hit), "budget": caps.budget_facts(b)}
    body["extend"] = {"kind": "tokens", "amount": 50_000, "percent": 50}
    r = render_workflow_question(wf_question(body), TASK, BASE)
    assert "Token cap reached: 120,000 of 100,000 tokens." in r.text
    assert "0.1M" not in r.text

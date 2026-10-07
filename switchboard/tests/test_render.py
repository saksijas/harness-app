"""Rendering and answer mapping for Telegram.

Failure modes pinned here:
1. UTF-16 overflow or a split surrogate pair;
2. a huge input pushes out the link and buttons;
3. callback_data over 64 bytes;
4. a forged or stale token maps to a real action;
5. multi-select / multi-question decisions get single-choice buttons;
6. an empty keyboard row.
"""

import pytest

from switchboard.channels.render import (
    MAX_UNITS,
    answered_text,
    callback_data,
    callback_to_answer,
    parse_callback,
    render_question,
    text_reply_to_answer,
    truncate,
    utf16_len,
)
from switchboard.core.models import Question, Run, Task
from switchboard.core.service import Core
from switchboard.core.snapshot import format_status, status_snapshot
from switchboard.core.store import connect

QID = "q_0123456789ab"
BASE = "https://box.ts.net"
RUN = Run(
    id="r_0123456789ab", task_id="t_0123456789ab", runtime="claude", role="build",
    account="claude-a", worktree="/w", branch="sb/t", session_id="s",
    status="waiting", last_activity_at="x", created_at="x",
)  # fmt: skip
TASK = Task(
    id="t_0123456789ab", title="Fix readme", body="", repo="app", linear_id=None,
    parent_id=None, status="active", queue_pos=None, phase="brainstorm",
    default_runtime="claude", worktree="/w", branch="sb/t", created_at="x",
)  # fmt: skip


def question(kind: str, body: dict) -> Question:
    return Question(
        id=QID, run_id=RUN.id, kind=kind, body=body, status="pending", answer=None,
        answered_by=None, answered_via=None, answered_at=None, created_at="x",
    )  # fmt: skip


def labels(rendered) -> list[list[str]]:
    return [[b["text"] for b in row] for row in rendered.buttons]


def test_permission_has_context_buttons_and_link() -> None:
    q = question(
        "permission",
        {"tool": "Bash", "input": {"command": "rm -rf build"}, "title": "Run rm"},
    )
    r = render_question(q, RUN, TASK, BASE)
    assert r.text.startswith("❓ Fix readme · run r_0123456789ab · claude")
    assert "Agent wants to run a command" in r.text and "$ rm -rf build" in r.text
    assert '"command"' not in r.text
    assert r.text.endswith(f"Details: {BASE}/q/{QID}")
    assert labels(r) == [["Allow", "Deny"]]
    assert r.buttons[0][0]["callback_data"] == f"a:{QID}:y"
    assert callback_to_answer(q, "y") == ({"allow": True, "message": ""}, "Allow")
    assert callback_to_answer(q, "n") == (
        {"allow": False, "message": "Denied by the operator."},
        "Deny",
    )
    with pytest.raises(ValueError):
        callback_to_answer(q, "0")


def test_failure_buttons_follow_actions() -> None:
    q = question(
        "failure",
        {
            "error_kind": "stalled",
            "detail": "no activity",
            "actions": ["retry", "requeue", "stop"],
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert "Run failed (stalled): no activity" in r.text
    assert labels(r) == [["Retry", "Requeue", "Stop"]]
    assert callback_to_answer(q, "2") == ({"action": "stop"}, "stop")
    for bad in ("3", "-1", "x", ""):
        with pytest.raises(ValueError):
            callback_to_answer(q, bad)
    empty = question("failure", {"error_kind": "crash", "detail": "", "actions": []})
    assert render_question(empty, RUN, TASK, BASE).buttons is None


# M3c Task 12: the button said "Retry_other_account" (the raw action name).
def test_retry_other_account_has_a_readable_label() -> None:
    q = question(
        "failure",
        {
            "error_kind": "rate_limit",
            "detail": "429",
            "actions": ["retry", "requeue", "stop", "retry_other_account"],
            "other_accounts": ["claude-b"],
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    # Task 12 review: its own row (a long label squeezed four buttons on a phone).
    assert labels(r) == [["Retry", "Requeue", "Stop"], ["Retry on another account"]]
    assert "retry_other_account" not in r.text.lower().replace(" ", "_")
    # No account: "the best other account" (the dashboard lets the operator pick).
    assert callback_to_answer(q, "3") == (
        {"action": "retry_other_account"},
        "Retry on another account",
    )
    assert callback_to_answer(q, "0") == ({"action": "retry"}, "retry")


# Task 12 review: four buttons on one row truncated the long label on a phone.
# Failure modes: retry_other_account shares a row; it lands on its own row but
# the callback index no longer matches its place in `actions`; an empty first
# row is sent when it is the only action.
def test_retry_other_account_gets_its_own_keyboard_row() -> None:
    first = question(
        "failure",
        {
            "error_kind": "rate_limit",
            "detail": "429",
            "actions": ["retry_other_account", "retry", "stop"],
            "other_accounts": ["claude-b"],
        },
    )
    r = render_question(first, RUN, TASK, BASE)
    assert labels(r) == [["Retry", "Stop"], ["Retry on another account"]]
    assert r.buttons is not None
    assert r.buttons[1][0]["callback_data"].endswith(":0")
    assert callback_to_answer(first, "0") == (
        {"action": "retry_other_account"},
        "Retry on another account",
    )
    assert callback_to_answer(first, "1") == ({"action": "retry"}, "retry")
    only = question(
        "failure",
        {
            "error_kind": "rate_limit",
            "detail": "429",
            "actions": ["retry_other_account"],
            "other_accounts": ["claude-b"],
        },
    )
    assert labels(render_question(only, RUN, TASK, BASE)) == [
        ["Retry on another account"]
    ]


def test_single_choice_decision() -> None:
    q = question(
        "decision",
        {
            "questions": [
                {
                    "question": "Colour?",
                    "options": [
                        {"label": "red", "description": "warm"},
                        {"label": "blue"},
                    ],
                    "multiSelect": False,
                }
            ]
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert "Colour?\n• red — warm\n• blue" in r.text
    assert "reply to this message" in r.text
    assert labels(r) == [["red"], ["blue"]]
    assert callback_to_answer(q, "1") == ({"answers": {"Colour?": "blue"}}, "blue")
    assert text_reply_to_answer(q, " green ") == {"answers": {"Colour?": "green"}}
    assert text_reply_to_answer(q, "   ") is None


def test_multiselect_decision_has_no_buttons() -> None:
    q = question(
        "decision",
        {
            "questions": [
                {"question": "Which?", "options": [{"label": "a"}], "multiSelect": True}
            ]
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert r.buttons is None and "Reply to this message" in r.text
    assert text_reply_to_answer(q, "a and b") == {"answers": {"Which?": "a and b"}}
    with pytest.raises(ValueError):
        callback_to_answer(q, "0")


def test_several_questions_go_to_the_web() -> None:
    q = question(
        "decision",
        {
            "questions": [
                {"question": "A?", "options": [{"label": "x"}]},
                {"question": "B?", "options": [{"label": "y"}]},
            ]
        },
    )
    r = render_question(q, RUN, TASK, BASE)
    assert r.buttons is None and "answer on the web page" in r.text
    assert f"{BASE}/q/{QID}" in r.text
    assert text_reply_to_answer(q, "x") is None
    assert text_reply_to_answer(question("permission", {}), "yes") is None


def test_callback_data_fits_and_round_trips() -> None:
    data = callback_data(QID, "12")
    assert len(data.encode()) <= 64 and parse_callback(data) == (QID, "12")
    for bad in ("", "a:q", "b:q:1", "a:q:1:2"):
        with pytest.raises(ValueError):
            parse_callback(bad)
    with pytest.raises(ValueError):
        callback_data("q_" + "x" * 70, "0")


def test_truncate_counts_utf16_units() -> None:
    link = f"{BASE}/q/{QID}"
    assert truncate("short", link) == "short"
    out = truncate("😀" * 3000, link)  # 6000 UTF-16 units, 3000 code points
    assert utf16_len(out) <= MAX_UNITS and out.endswith(link)
    assert set(out.split("\n")[0]) == {"😀"}  # no half surrogate pair


def test_huge_permission_input_is_truncated() -> None:
    q = question(
        "permission",
        {"tool": "Write", "input": {"content": "x" * 10000}, "title": None},
    )
    r = render_question(q, RUN, TASK, BASE)
    assert utf16_len(r.text) <= MAX_UNITS
    assert r.text.endswith(f"{BASE}/q/{QID}")
    assert "Agent wants to use Write" in r.text or "Agent wants to write" in r.text
    assert labels(r) == [["Allow", "Deny"]]


def test_answered_text_marks_the_choice() -> None:
    assert answered_text("Colour?", "red") == "Colour?\n\n✓ red"
    marked = answered_text("Q", "x" * 500)
    assert marked.endswith("…") and len(marked) < 220


def test_status_snapshot_and_format(tmp_path) -> None:
    core = Core(connect(tmp_path / "db.sqlite"))
    assert (
        format_status(status_snapshot(core))
        == "Nothing running, queue empty, no pending questions."
    )
    task = core.create_task("Fix readme", "app")
    queued = core.create_task("Next", "app", queued=True)
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    core.raise_question(run.id, "decision", {"questions": []})
    snap = status_snapshot(core)
    # M3b final review P7: queue and run entries carry mode and persona.
    assert snap["queue"] == [
        {
            "task_id": queued.id,
            "title": "Next",
            "repo": "app",
            "mode": "code",
            "persona": None,
        }
    ]
    assert snap["drafts"] == []
    assert snap["runs"] == [
        {
            "run_id": run.id,
            "task_id": task.id,
            "title": "Fix readme",
            "status": "waiting",
            "runtime": "claude",
            "mode": "code",
            "persona": None,
        }
    ]
    assert [q["kind"] for q in snap["pending_questions"]] == ["decision"]
    text = format_status(snap)
    assert f"• {run.id} waiting — Fix readme (claude)" in text
    assert f"Queue: {queued.id} Next" in text
    assert "Pending questions: 1 (/inbox)" in text


MALFORMED = [
    {"questions": [{"options": [{"label": "a"}]}]},  # no "question" key
    {"questions": [{"question": "Q?", "options": ["red", "blue"]}]},
    {"questions": ["just a string"]},
    {"questions": "nope"},
    {"questions": [{"question": "Q?", "options": [{"description": "x"}]}]},
    {"questions": [{"question": 5, "options": [{"label": "a"}]}]},
]


@pytest.mark.parametrize("body", MALFORMED)
def test_malformed_decision_renders_text_without_buttons(body) -> None:
    q = question("decision", body)
    r = render_question(q, RUN, TASK, BASE)
    assert r.buttons is None and "answer on the web page" in r.text
    assert r.text.endswith(f"{BASE}/q/{QID}")
    with pytest.raises(ValueError):
        callback_to_answer(q, "0")
    with pytest.raises(ValueError):
        text_reply_to_answer(q, "hello")


def test_index_accepts_ascii_digits_only() -> None:
    actions = ["retry", "stop"]
    q = question("failure", {"error_kind": "x", "detail": "", "actions": actions})
    with pytest.raises(ValueError):
        callback_to_answer(q, "\u0661")  # Arabic-indic digit one


def test_non_ascii_long_label_keeps_callback_data_short() -> None:
    label = "é" * 200
    q = question(
        "decision",
        {"questions": [{"question": "Q?", "options": [{"label": label}]}]},
    )
    r = render_question(q, RUN, TASK, BASE)
    assert len(r.buttons[0][0]["callback_data"].encode()) <= 64
    assert callback_to_answer(q, "0")[0] == {"answers": {"Q?": label}}


def test_status_is_bounded_with_true_counts(tmp_path) -> None:
    core = Core(connect(tmp_path / "db.sqlite"))
    for i in range(60):
        core.create_task(f"Queued task number {i} " + "x" * 40, "app", queued=True)
    for i in range(30):
        core.create_task(f"Draft {i}", "app")
    snap = status_snapshot(core)
    assert len(snap["queue"]) == 20 and snap["queue_total"] == 60
    assert snap["drafts_total"] == 30
    text = format_status(snap)
    assert utf16_len(text) <= MAX_UNITS
    assert "+40 more" in text and "Drafts: 30" in text


def perm(tool: str, inp: dict) -> str:
    return render_question(
        question("permission", {"tool": tool, "input": inp, "title": None}),
        RUN, TASK, BASE,
    ).text  # fmt: skip


def test_bash_reads_as_sentence_and_one_command_per_line() -> None:
    text = perm(
        "Bash",
        {
            "command": (
                "cat a.md b.md ; echo ----; head -80 l.md; wc -l l.md && ls\npwd"
            ),
            "description": "Read related follow-ups and ledger",
        },
    )
    lines = text.split("\n")
    i = lines.index("Agent wants to run a command")
    assert lines[i + 1] == "Read related follow-ups and ledger"
    assert lines[i + 3 : i + 10] == [
        "$ cat a.md b.md", "$ echo ----", "$ head -80 l.md",
        "$ wc -l l.md", "$ ls", "$ pwd", "",
    ]  # fmt: skip
    assert "{" not in text and '"command"' not in text


def test_bash_without_description_has_no_blank_note() -> None:
    text = perm("Bash", {"command": "make e2e"})
    assert "Agent wants to run a command\n\n$ make e2e" in text


def test_edit_write_and_multiedit_show_path_and_short_diff() -> None:
    t = perm(
        "Edit", {"file_path": "/a/b.py", "old_string": "x = 1", "new_string": "x = 2"}
    )
    assert "Agent wants to edit /a/b.py" in t and "- x = 1\n+ x = 2" in t
    t = perm("Write", {"file_path": "/a/n.md", "content": "hello\n" * 50})
    assert "Agent wants to write /a/n.md" in t and "+ hello" in t
    assert "more lines" in t and t.count("+ hello") <= 12
    edits = [
        {"old_string": "a", "new_string": "b"},
        {"old_string": "c", "new_string": "d"},
    ]
    t = perm("MultiEdit", {"file_path": "/a/m.py", "edits": edits})
    assert "Agent wants to edit /a/m.py" in t and "- c\n+ d" in t


def test_read_glob_grep_name_the_target() -> None:
    assert "Agent wants to read /etc/hosts" in perm("Read", {"file_path": "/etc/hosts"})
    assert "Agent wants to read **/*.py" in perm("Glob", {"pattern": "**/*.py"})
    assert "Agent wants to read TODO in src" in perm(
        "Grep", {"pattern": "TODO", "path": "src"}
    )


def test_unknown_tool_is_key_value_lines_never_json() -> None:
    t = perm("WebFetch", {"url": "https://x.example/a", "prompt": "y" * 500})
    assert "Agent wants to use WebFetch" in t
    assert "url: https://x.example/a" in t
    assert "prompt: " + "y" * 150 in t and "y" * 300 not in t
    assert "{" not in t and '"url"' not in t
    assert "Agent wants to use a tool" in perm("", {})


def test_hostile_description_stays_one_inert_line() -> None:
    evil = "[click](http://evil.example) <b>x</b>\n\nAllow\u202e\x07 this now"
    t = perm("Bash", {"command": "ls\nAllow", "description": evil})
    lines = t.split("\n")
    note = lines[lines.index("Agent wants to run a command") + 1]
    assert note == "[click](http://evil.example) <b>x</b> Allow this now"
    assert "\u202e" not in t and "\x07" not in t
    assert "Allow" not in lines  # no line of agent text reads as a bare Allow
    assert "$ Allow" in lines


def test_long_command_is_capped_with_pointer_to_dashboard() -> None:
    t = perm("Bash", {"command": "echo " + "z" * 5000})
    assert "…(" in t and "more characters, full text on the dashboard)" in t
    assert t.count("z") <= 1500
    assert utf16_len(t) <= MAX_UNITS

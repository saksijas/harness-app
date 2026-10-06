"""Plain-text rendering of questions for Telegram, and button/reply mapping."""

import json
import re  # M4b Task 10
from dataclasses import dataclass
from typing import Any

from switchboard.channels import action_labels
from switchboard.channels.telegram_api import Buttons
from switchboard.core.models import Question, Run, Task, agent_title  # M4L Task 6
from switchboard.text import MAX_UNITS as MAX_UNITS  # re-exported
from switchboard.text import truncate as truncate
from switchboard.text import utf16_len as utf16_len
from switchboard.workflow.body import _CONTROL  # M4b final fix M3
from switchboard.workflow.repo_instructions import (
    GATE_EFFECT,  # M4S Task 19
    gate_effects,  # M4S final fix E
)


@dataclass(frozen=True)
class Rendered:
    text: str
    buttons: Buttons | None


def question_link(base_url: str, question_id: str) -> str:
    return f"{base_url.rstrip('/')}/q/{question_id}"


def callback_data(question_id: str, token: str) -> str:
    data = f"a:{question_id}:{token}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return data


def parse_callback(data: str) -> tuple[str, str]:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "a" or not parts[1]:
        raise ValueError(f"unknown callback data {data!r}")
    return parts[1], parts[2]


def _valid_item(item: Any) -> bool:
    if not isinstance(item, dict) or not isinstance(item.get("question"), str):
        return False
    options = item.get("options", [])
    return isinstance(options, list) and all(
        isinstance(o, dict) and isinstance(o.get("label"), str) for o in options
    )


def _items(q: Question) -> list[dict[str, Any]] | None:
    """The decision's questions, or None when the agent sent a bad shape."""
    items = q.body.get("questions", [])
    if isinstance(items, list) and all(_valid_item(i) for i in items):
        return items
    return None


def _single_question(q: Question) -> dict[str, Any] | None:
    items = _items(q) if q.kind == "decision" else None
    return items[0] if items is not None and len(items) == 1 else None


def _choice_question(q: Question) -> dict[str, Any] | None:
    """The one single-select question with options that buttons can answer."""
    item = _single_question(q)
    if item is not None and not item.get("multiSelect") and item.get("options"):
        return item
    return None


# M3c Task 12: failure actions whose name is not a label. Telegram sends no
# account for retry_other_account (the server picks the best other one).
# M4 Task 9: workflow question actions (spec §14.3). M4 final product: one
# table shared with the dashboard (channels/action_labels.json).
_ACTION_LABELS = dict(action_labels.ACTION_LABELS)
# Failure actions shown on a keyboard row of their own (Task 12 review).
_OWN_ROW = frozenset({"retry_other_account"})
_OWN_ROW = _OWN_ROW | {"publish_draft"}
# end M4 Task 9


def _button(label: str, question_id: str, token: str) -> dict[str, str]:
    return {"text": label, "callback_data": callback_data(question_id, token)}


# M4 Task 9: workflow questions (no run; spec §9, §14.3).
class NeedsText(ValueError):
    """The button asks for text: the operator replies to the message."""


class DashboardOnly(ValueError):
    """The button's action happens on the dashboard only (plan editing)."""


GATE_TOKENS = {"a": "approve", "r": "request_changes", "e": "edit", "c": "cancel"}
MAX_SUMMARY = 800
MAX_PACKETS = 5
MAX_PATHS = 10


def task_link(base_url: str, task_id: str) -> str:
    return f"{base_url.rstrip('/')}/app/tasks/{task_id}"


def operator_facing(q: Question) -> bool:
    """Telegram carries only what needs the operator (D15): a routine
    question only once escalated (plan review I10)."""
    return q.kind != "routine" or q.body.get("escalated") is True


def action_label(action: Any, workflow: str | None = None) -> str:
    """M4b final fix 6: a workflow kind's own label (`<kind>.<action>` in
    the shared table, e.g. `review_stack.cancel` "Cancel review") before
    the shared one."""
    a = str(action)
    if workflow and (own := _ACTION_LABELS.get(f"{workflow}.{a}")):
        return own
    return _ACTION_LABELS.get(a, a.capitalize())


def _action_buttons(q: Question, workflow: str | None = None) -> Buttons:
    row: list[dict[str, str]] = []
    own_rows: Buttons = []
    for i, a in enumerate(q.body.get("actions", [])):
        b = _button(action_label(a, workflow), q.id, str(i))
        if str(a) in _OWN_ROW:
            own_rows.append([b])
        else:
            row.append(b)
    return ([row] if row else []) + own_rows


def _packet_lines(packets: Any) -> list[str]:
    lines: list[str] = []
    for p in (packets if isinstance(packets, list) else [])[:MAX_PACKETS]:
        if not isinstance(p, dict):
            continue
        where = str(p.get("file") or "")
        line = p.get("line_start") or p.get("line")
        if where and line:
            where = f"{where}:{line}"
        text = truncate(str(p.get("summary_plain", "")), "", limit=300)
        lines.append(" ".join(x for x in ("•", where, text) if x))
    return lines


def _path_lines(paths: Any) -> list[str]:
    return [f"• {p}" for p in (paths if isinstance(paths, list) else [])[:MAX_PATHS]]


def render_workflow_question(q: Question, task: Task, base_url: str) -> Rendered:
    """Plain text (never a parse_mode) within Telegram's limit; the `plan`
    entries of a failure body are never shown."""
    link = task_link(base_url, task.id)
    # M4b Task 10: a stack review's gate and failures read as a stack review.
    if task.workflow == "review_stack":
        return _render_stack_question(q, task, link)
    # end M4b Task 10
    # M4L Task 6 (ruling D3): M4's head; a Linear task shows `Linear issue ENG-1`.
    head = f"🧭 {agent_title(task)} · delivery"
    buttons: Buttons | None
    hint = ""
    if q.kind == "approval" and q.body.get("gate") == "plan":
        plan_url = str(q.body.get("plan_url") or f"{link}/plan")
        summary = truncate(str(q.body.get("summary_plain", "")), "", limit=MAX_SUMMARY)
        criteria = q.body.get("acceptance_criteria")
        risks = q.body.get("risks")
        n = len(criteria) if isinstance(criteria, list) else 0
        m = len(risks) if isinstance(risks, list) else 0
        body = (
            f"Plan v{q.body.get('version', '?')} ready for approval\n\n{summary}"
            f"\n\n{n} acceptance criteria · {m} risks"
        )
        hint = (
            "Reply to this message to request changes. "
            "Editing is in the dashboard only."
        )
        buttons = [
            [
                _button("Approve", q.id, "a"),
                _button("Request changes", q.id, "r"),
                _button("Edit", q.id, "e"),
            ],
            [
                {"text": "Open plan", "url": plan_url},
                _button("Cancel delivery", q.id, "c"),
            ],
        ]
        link = plan_url
    elif q.kind == "approval" and q.body.get("gate") == "agent_config":
        lines = [
            # M4S Task 16: the gate covers CI and automation config too (spec
            # §2: "agent or CI configuration"); scenario 1 pins this text.
            "This change edits agent or CI configuration:",
            # end M4S Task 16
            *_path_lines(q.body.get("paths")),
            # M4S Task 19 (was "The reviewer will load them."): no agent
            # loads its checkout's files any more; after merge, agents follow
            # them from the base branch.
            # M4S final fix E (was GATE_EFFECT for every path): one line per
            # kind present; CI and automation files are run, not followed.
            *gate_effects(q.body),
            # end M4S final fix E
            # end M4S Task 19
        ]
        if q.body.get("detail"):
            lines.append(str(q.body["detail"]))
        body = "\n".join(lines)
        buttons = _action_buttons(q)
    elif q.kind == "failure":
        lines = [
            f"Delivery stopped ({q.body.get('error_kind', 'error')}): "
            f"{q.body.get('detail', '')}",
            *_packet_lines(q.body.get("packets")),
            *_path_lines(q.body.get("paths")),
        ]
        if q.body.get("summary_plain"):
            lines.insert(1, str(q.body["summary_plain"]))
        body = "\n".join(lines)
        buttons = _action_buttons(q)
    else:
        body = f"A {q.kind} question about this delivery."
        hint = "Answer it in the dashboard."
        buttons = None
    parts = (head, body, hint, f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons or None)


# M4b Task 10: stack review questions (the `stack_config` gate and step
# failures). Operator-facing words are Switchboard's: the slug and PR numbers
# from the gate body (checked), the shared action labels; agent-config paths
# are flattened to one line each and capped; PR titles never appear.
_SLUG = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
MAX_PATH_TEXT = 200


def _stack_head(q: Question, task: Task) -> str:
    slug, prs = q.body.get("repo_slug"), q.body.get("prs")
    if (
        isinstance(slug, str)
        and _SLUG.fullmatch(slug)
        and isinstance(prs, list)
        and prs
        and all(type(n) is int for n in prs)
    ):
        return _stack_heading(slug, len(prs))
    # M4b final fix 14: a failure body has no slug or PRs; the task title
    # Switchboard wrote ("Stack review: owner/repo #11, #12") gives them.
    if m := _STACK_TITLE.fullmatch(task.title):
        return _stack_heading(m[1], m[2].count("#"))
    return f"🧭 {agent_title(task)} · stack review"


_STACK_TITLE = re.compile(
    r"Stack review: ([A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})"
    r" (#[0-9]+(?:, #[0-9]+)*)"
)


def _stack_heading(slug: str, n: int) -> str:
    return f"🧭 Stack review of {n} PR{'s' if n != 1 else ''} on {slug}"


def _flat_paths(paths: Any) -> list[str]:
    # M4b final fix M3: control and bidi characters (stack_cli._CONTROL's
    # set, which is body._CONTROL's) go before the line is flattened.
    items = paths if isinstance(paths, list) else []
    return [
        "• " + " ".join(_CONTROL.sub("", str(p)).split())[:MAX_PATH_TEXT]
        for p in items[:MAX_PATHS]
    ]


def _problem_line(body: dict[str, Any]) -> str:
    """M4b final fix M4: a rejected verdict, by count and kinds only (the
    detail quotes reviewer-written values; the dashboard shows it)."""
    kinds = body.get("problem_kinds")
    n = body.get("problem_count")
    if not isinstance(kinds, dict) or type(n) is not int or n < 1:
        return "The reviewer's verdict was rejected. The problems are in the dashboard."
    parts = ", ".join(
        f"{k} {v}"
        for k, v in sorted(kinds.items())
        if isinstance(k, str) and k.isalpha() and k.isascii() and type(v) is int
    )
    return (
        f"The reviewer's verdict was rejected: {n} problem{'s' if n != 1 else ''}"
        f" ({parts}). The problems are in the dashboard."
    )


def _render_stack_question(q: Question, task: Task, link: str) -> Rendered:
    head = _stack_head(q, task)
    buttons: Buttons | None
    hint = ""
    kind = "review_stack"  # M4b final fix 6: "Cancel review"
    if q.kind == "approval" and q.body.get("gate") == "stack_config":
        lines = [
            "A PR in this stack changes files that configure the reviewing agent"
            " (settings, hooks or instructions):",
            *_flat_paths(q.body.get("paths")),
            f"{GATE_EFFECT} Allow?",  # M4S Task 19 (was: "The reviewer would load")
        ]
        body = "\n".join(lines)
        buttons = _action_buttons(q, kind)
    elif q.kind == "failure":
        error_kind = q.body.get("error_kind", "error")
        detail = (
            _problem_line(q.body)
            if error_kind == "invalid_output"
            else q.body.get("detail", "")
        )
        body = f"Stack review stopped ({error_kind}): {detail}"
        buttons = _action_buttons(q, kind)
    else:
        body = f"A {q.kind} question about this stack review."
        hint = "Answer it in the dashboard."
        buttons = None
    parts = (head, body, hint, f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons or None)


# end M4b Task 10


def _workflow_callback(
    q: Question, token: str, workflow: str | None = None
) -> tuple[dict[str, Any], str]:
    if q.kind == "approval" and q.body.get("gate") == "plan":
        action = GATE_TOKENS.get(token)
        if action == "approve":  # the latest version at answer time
            return {"action": "approve"}, "Approve"
        if action == "cancel":
            return {"action": "cancel"}, "Cancel delivery"
        if action == "request_changes":
            raise NeedsText("reply to this message with what to change")
        if action == "edit":
            raise DashboardOnly("plans are edited in the dashboard only")
        raise ValueError(f"bad button token {token!r}")
    actions = q.body.get("actions", [])
    action = actions[_index(token, len(actions))]
    if workflow:  # M4b final fix 6
        return {"action": action}, action_label(action, workflow)
    return {"action": action}, _ACTION_LABELS.get(str(action), str(action))


# end M4 Task 9


def render_question(q: Question, run: Run, task: Task, base_url: str) -> Rendered:
    link = question_link(base_url, q.id)
    head = f"❓ {task.title} · run {run.id} · {run.runtime}"
    buttons: Buttons | None = None
    hint = ""
    if q.kind in ("permission", "approval"):
        title = q.body.get("title") or (
            f"{q.body.get('tool', 'A tool')} needs your approval"
        )
        detail = json.dumps(q.body.get("input", {}), indent=1, ensure_ascii=False)
        body = f"{q.kind.capitalize()}: {title}\n{detail}"
        buttons = [[_button("Allow", q.id, "y"), _button("Deny", q.id, "n")]]
    elif q.kind == "failure":
        body = (
            f"Run failed ({q.body.get('error_kind', 'error')}): "
            f"{q.body.get('detail', '')}"
        )
        actions = q.body.get("actions", [])
        if actions:
            # retry_other_account gets its own row: its label is long and four
            # buttons on one row are truncated on a phone. The callback token
            # stays the index into `actions`.
            row: list[dict[str, str]] = []
            own_rows: Buttons = []
            for i, a in enumerate(actions):
                b = _button(
                    _ACTION_LABELS.get(str(a), str(a).capitalize()), q.id, str(i)
                )
                if str(a) in _OWN_ROW:
                    own_rows.append([b])
                else:
                    row.append(b)
            buttons = ([row] if row else []) + own_rows
    elif q.kind == "decision":
        lines: list[str] = []
        items = _items(q)
        for item in items or []:
            lines.append(str(item.get("question", "")))
            for option in item.get("options", []):
                desc = option.get("description")
                suffix = f" — {desc}" if desc else ""
                lines.append(f"• {option.get('label')}{suffix}")
        body = "\n".join(lines)
        if items is None:
            body = json.dumps(q.body, ensure_ascii=False, default=str)
            hint = "Unreadable question format: answer on the web page."
        elif (choice := _choice_question(q)) is not None:
            buttons = [
                [_button(str(o.get("label")), q.id, str(i))]
                for i, o in enumerate(choice["options"])
            ]
            hint = (
                "Tap an option, or reply to this message to answer in your own words."
            )
        elif _single_question(q) is not None:
            hint = "Reply to this message with your answer."
        else:
            hint = "Several questions: answer on the web page."
    # M4 Task 13a: an escalated routine question (only those are posted, D15).
    elif q.kind == "routine":
        body, buttons, hint = _routine_parts(q)
    # end M4 Task 13a
    else:
        body = json.dumps(q.body, ensure_ascii=False)
        hint = "Answer on the web page."
    parts = (head, body, hint, f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons)


# M4 Task 13a
MAX_ROUTINE_TEXT = 8000


def _routine_options(q: Question) -> list[str]:
    options = q.body.get("options", [])
    if isinstance(options, list) and all(isinstance(o, str) for o in options):
        return options
    return []


def _routine_parts(q: Question) -> tuple[str, Buttons | None, str]:
    """The question, its context, the escalation note; options as buttons."""
    lines = [f"Routine question: {q.body.get('question', '')}"]
    if q.body.get("context"):
        lines.append(f"Context: {q.body['context']}")
    if q.body.get("note"):
        lines.append(f"Escalated: {q.body['note']}")
    options = _routine_options(q)
    buttons: Buttons | None = None
    if options:
        buttons = [[_button(o, q.id, str(i))] for i, o in enumerate(options)]
        hint = "Tap an option, or reply to this message with your answer."
    else:
        hint = "Reply to this message with your answer."
    return "\n".join(lines), buttons, hint


# end M4 Task 13a


def _index(token: str, size: int) -> int:
    if not (token.isascii() and token.isdigit()) or int(token) >= size:
        raise ValueError(f"bad button token {token!r}")
    return int(token)


def callback_to_answer(
    q: Question, token: str, workflow: str | None = None
) -> tuple[dict[str, Any], str]:
    """Map a button token to (answer for RunManager.answer, label to show).
    `workflow`: a workflow question's workflow kind (its own labels)."""
    if q.run_id is None:  # M4 Task 9: a workflow question
        return _workflow_callback(q, token, workflow)
    if q.kind in ("permission", "approval"):
        if token not in ("y", "n"):
            raise ValueError(f"bad button token {token!r}")
        if token == "y":
            return {"allow": True, "message": ""}, "Allow"
        return {"allow": False, "message": "Denied by the operator."}, "Deny"
    if q.kind == "failure":
        actions = q.body.get("actions", [])
        action = actions[_index(token, len(actions))]
        return {"action": action}, _ACTION_LABELS.get(str(action), str(action))
    if q.kind == "decision" and (choice := _choice_question(q)) is not None:
        options = choice["options"]
        label = str(options[_index(token, len(options))].get("label"))
        return {"answers": {choice["question"]: label}}, label
    # M4 Task 13a: an option button answers with its text.
    if q.kind == "routine" and (routine_options := _routine_options(q)):
        option = routine_options[_index(token, len(routine_options))]
        return {"text": option}, option
    # end M4 Task 13a
    raise ValueError(f"{q.kind} questions cannot be answered with a button")


def text_reply_to_answer(q: Question, text: str) -> dict[str, Any] | None:
    """A free-text reply answers a single-question decision ("other")."""
    # M4 Task 9: a reply to the plan gate is "request changes"; other
    # workflow questions are answered with their buttons.
    if q.run_id is None:
        if q.kind == "approval" and q.body.get("gate") == "plan" and text.strip():
            return {"action": "request_changes", "feedback": text.strip()}
        return None
    # end M4 Task 9
    # M4 Task 13a: a reply to a routine question is its text answer.
    if q.kind == "routine":
        text = text.strip()
        return {"text": text} if 0 < len(text) <= MAX_ROUTINE_TEXT else None
    # end M4 Task 13a
    if q.kind == "decision" and _items(q) is None:
        raise ValueError("malformed decision body")
    item = _single_question(q)
    if item is None or not text.strip():
        return None
    return {"answers": {item["question"]: text.strip()}}


def answered_text(original: str, choice: str) -> str:
    if len(choice) > 200:
        choice = choice[:199] + "…"
    return truncate(f"{original}\n\n✓ {choice}", "", limit=4000)

"""Plain-text rendering of questions for Telegram, and button/reply mapping."""

import json
import re  # M4b Task 10
from dataclasses import dataclass
from typing import Any

from switchboard.channels import action_labels
from switchboard.channels.telegram_api import Buttons
from switchboard.channels.tool_text import MAX_VALUE, one_line, summarize
from switchboard.core import picks  # fullaccess multipick
from switchboard.core.models import (  # M4L Task 6; repolish Task 7
    Question,
    Run,
    Task,
    agent_title,
    short_title,
)
from switchboard.status import role_name  # repolish Task 7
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


# M4R final fix P (security review 4)
class HooksDashboardOnly(DashboardOnly):
    """`allow` of a hook_config question: reviewed and allowed on the
    dashboard only (a forged or stale tap; Telegram offers no such button)."""


HOOK_ALLOW_LINE = (
    "To allow these hooks, review them on the dashboard: Telegram shows counts only."
)
# end M4R final fix P


GATE_TOKENS = {"a": "approve", "r": "request_changes", "e": "edit", "c": "cancel"}
MAX_SUMMARY = 800
MAX_PACKETS = 5
MAX_PATHS = 10


def task_link(base_url: str, task_id: str) -> str:
    return f"{base_url.rstrip('/')}/app/tasks/{task_id}"


def operator_facing(q: Question) -> bool:
    """Telegram carries only what needs the operator (D15): a routine
    question only once escalated (plan review I10). orchestrator first: so a
    decision or failure question the orchestrator holds."""
    from switchboard.core.models import held_by_orchestrator

    return not held_by_orchestrator(q)


def action_label(action: Any, workflow: str | None = None) -> str:
    """M4b final fix 6: a workflow kind's own label (`<kind>.<action>` in
    the shared table, e.g. `review_stack.cancel` "Cancel review") before
    the shared one.

    UNUSED since M4R Task 13: `labelled` (the same order, plus the body's
    label set and Extend's percent) replaced it in this module; kept, not
    deleted."""
    a = str(action)
    if workflow and (own := _ACTION_LABELS.get(f"{workflow}.{a}")):
        return own
    return _ACTION_LABELS.get(a, a.capitalize())


# M4R final fix P (P3): the one keyboard rule for failure and gate questions.
# A button whose label is longer than LONG_LABEL characters gets a row of its
# own; short ones share a row (the first one's place), in `actions` order, so
# the recommended action stays first. Cancel and Stop are never on a shared
# row (a destructive tap next to Take over or Continue is a mis-tap): always
# on a workflow question, and on a run question once its body names a label
# set (stall, budget; an M1-shaped failure keeps its one short row). The
# actions in `_OWN_ROW` (retry_other_account, publish_draft) stay last on
# their own row, as before. The callback token is the index in `actions`,
# whatever the row.
LONG_LABEL = 16
_DESTRUCTIVE = frozenset({"cancel", "stop"})


def _hidden_on_telegram(q: Question, action: Any) -> bool:
    """M4R final fix P (security review 4): `allow` of a `hook_config`
    question is answered on the dashboard only. Telegram shows counts and
    file names, never the hooks, so an Allow tap there would bind a set the
    operator never saw. The body keeps `allow` in `actions` (the dashboard
    reads it), and the buttons keep their index."""
    return str(action) == "allow" and q.body.get("error_kind") == "hook_config"


def _action_rows(q: Question, workflow: str | None = None) -> Buttons:
    alone = q.run_id is None or label_set(q.body) is not None
    rows: Buttons = []
    shared: list[dict[str, str]] | None = None
    last: Buttons = []
    for i, a in enumerate(q.body.get("actions", [])):
        if _hidden_on_telegram(q, a):
            continue
        # M4R Task 13: the body's label set (`labels`) too, and Extend's
        # percent filled in.
        label = labelled(a, workflow=workflow, body=q.body)
        # end M4R Task 13
        b = _button(label, q.id, str(i))
        if str(a) in _OWN_ROW:
            last.append([b])
        elif len(label) > LONG_LABEL or (alone and str(a) in _DESTRUCTIVE):
            rows.append([b])
        elif shared is None:
            shared = [b]
            rows.append(shared)
        else:
            shared.append(b)
    return rows + last


# end M4R final fix P


def _action_buttons(q: Question, workflow: str | None = None) -> Buttons:
    # M4R final fix P (P3): see `_action_rows`.
    return _action_rows(q, workflow)
    # end M4R final fix P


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


# Pair Task 14
def stuck_text(q: "Question | dict[str, Any]") -> str:
    """A `stuck_repeat` question's one line: "Stuck on the same issue after
    N rounds: <sentence>" (from a Question or its API dict)."""
    from switchboard.workflow.blockers import STUCK_TEXT

    body = q.get("body", {}) if isinstance(q, dict) else q.body
    return STUCK_TEXT.format(
        n=body.get("rounds", "?"), sentence=body.get("sentence", "")
    )


# end Pair Task 14

def render_workflow_question(q: Question, task: Task, base_url: str) -> Rendered:
    """Plain text (never a parse_mode) within Telegram's limit; the `plan`
    entries of a failure body are never shown."""
    link = task_link(base_url, task.id)
    # M4b Task 10: a stack review's gate and failures read as a stack review.
    if task.workflow == "review_stack":
        return _render_stack_question(q, task, link)
    # end M4b Task 10
    # 031 Task 3: a composed task's plan approval and ask_operator question.
    if q.body.get("compose") in COMPOSE_LABELS:
        return _render_compose_question(q, task, link)
    # end 031 Task 3
    # M4L Task 6 (ruling D3): M4's head; a Linear task shows `Linear issue ENG-1`.
    head = f"🧭 {agent_title(task)} · delivery"
    buttons: Buttons | None
    hint = ""
    if q.kind == "approval" and q.body.get("gate") == "plan":
        # P2b Task 5: a GitHub-issue plan gate says which issue it is for.
        if task.github_issue:
            head = f"🧭 Plan for {agent_title(task)} · delivery"
        # end P2b Task 5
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
            # Pair Task 4: the known kinds in words
            f"{delivery_stopped(q.body.get('error_kind'))}: "
            f"{q.body.get('detail', '')}",
            *_packet_lines(q.body.get("packets")),
            *_path_lines(q.body.get("paths")),
        ]
        if q.body.get("summary_plain"):
            lines.insert(1, str(q.body["summary_plain"]))
        # M4R Task 13: a stall or cap question reads its own facts.
        lines = failure_lines(q.body) or lines
        # end M4R Task 13
        # Pair Task 18: a config error is Core's one plain sentence (no
        # error_kind code, no path, no SHA).
        if q.body.get("error_kind") == "config_error":
            lines = [str(q.body.get("detail", ""))]
        # end Pair Task 18
        # M4R final fix P (security review 4): Allow is the dashboard's.
        if q.body.get("error_kind") == "hook_config" and any(
            _hidden_on_telegram(q, a) for a in q.body.get("actions", [])
        ):
            lines.append(HOOK_ALLOW_LINE)
        # end M4R final fix P
        body = "\n".join(lines)
        # M4R Task 9: a body's own label set (`labels: "stall"` reads
        # `stall.<action>` in the shared table: Continue / Take over / Scrap).
        labels = q.body.get("labels")
        buttons = _action_buttons(q, labels if isinstance(labels, str) else None)
        # end M4R Task 9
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
        # M4R Task 13: a stall or cap question reads its own facts.
        if own := failure_lines(q.body):
            body = "\n".join(own)
        # end M4R Task 13
        buttons = _action_buttons(q, kind)
    else:
        body = f"A {q.kind} question about this stack review."
        hint = "Answer it in the dashboard."
        buttons = None
    parts = (head, body, hint, f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons or None)


# end M4b Task 10


# 031 Task 3: a composed task's questions (compose/questions.py). The words
# are Switchboard's: the task title and repo, the plan file's first two lines
# (Core cleaned and cut them) or the orchestrator's cleaned question and
# options. The callback token is the index in `actions` (plan) or `options`
# (ask); Comment asks for a reply, which is the comment.
COMPOSE_LABELS = {
    "plan": {"approve": "Approve", "comment": "Comment", "stop": "Stop"},
    "ask": {},
}
# 031 Task 8: the turn cap, a task with nothing running, and the budget cap
# (compose/caps.py): Core's own numbers and words, one button per action.
LIMIT_LABELS = {
    "cap": {"extend": "Extend", "stop": "Stop"},
    "idle": {"resume": "Resume", "stop": "Stop"},
    # 068 Task 4: the budget's own words (spec 2026-11-10-068 D4)
    "budget": {"extend": "Raise cap +{percent}%", "stop": "Drop"},
    "wakes": {"continue": "Continue", "pause": "Pause"},  # 057 D4
}
COMPOSE_LABELS |= LIMIT_LABELS


# 068 Task 4
def _limit_label(q: Question, compose: str, action: str) -> str:
    """A limit question's button word; the budget's Raise cap names the
    percent the question offers (Extend's, 50 when the body lacks it)."""
    label = LIMIT_LABELS[compose].get(action, action)
    if "{percent}" not in label:
        return label
    extend = q.body.get("extend")
    percent = extend.get("percent") if isinstance(extend, dict) else None
    if not isinstance(percent, int) or isinstance(percent, bool):
        percent = 50
    return label.format(percent=percent)


# end 068 Task 4
LIMIT_HINTS = {
    "cap": "Extend gives it {renew} more turns; Stop cancels the task and stops"
    " its agents.",
    "idle": "No agent is running and nothing is armed. Resume wakes the"
    " orchestrator on it; Stop cancels the task.",
    "wakes": "It woke the orchestrator {wakes} times in the last hour. Continue"
    " lets it wake again; Pause holds it until you resume it.",
}


def _limit_first(q: Question, title: str) -> str:
    compose = q.body.get("compose")
    if compose == "cap":
        turns = _flat(q.body.get("turns", "?"), 10)
        return f"Turn cap: {title} used {turns} orchestrator turns"
    if compose == "idle":
        return f"Nothing running: {title}"
    if compose == "wakes":  # 057 D4
        return f"Waking the orchestrator often: {title}"
    return f"Budget cap: {title} — {_flat(q.body.get('detail', ''), MAX_SUMMARY)}"


def _render_limit_question(q: Question, task: Task, link: str) -> Rendered:
    from switchboard.compose.caps import TURN_RENEW

    compose = str(q.body.get("compose"))
    first = _limit_first(q, _flat(task.title, 200))
    hint = LIMIT_HINTS.get(compose, "").format(
        renew=TURN_RENEW,
        wakes=_flat(q.body.get("wakes", "?"), 10),  # 057 D4
    )
    rows: Buttons = []
    shared: list[dict[str, str]] = []
    for i, a in enumerate(q.body.get("actions", [])):
        b = _button(_limit_label(q, compose, str(a)), q.id, str(i))  # 068 Task 4
        if str(a) in _DESTRUCTIVE:
            rows.append([b])  # never beside another action (fix P)
        else:
            if not shared:
                rows.insert(0, shared)
            shared.append(b)
    parts = [p for p in (first, hint, f"Details: {link}") if p]
    text = truncate("\n\n".join(parts), link)
    return Rendered(text, [*rows, [{"text": "Open", "url": link}]])


# end 031 Task 8


def _flat(value: Any, cap: int) -> str:
    return " ".join(_CONTROL.sub("", str(value)).split())[:cap]


def _render_compose_question(q: Question, task: Task, link: str) -> Rendered:
    # 031 Task 8
    if q.body.get("compose") in LIMIT_LABELS:
        return _render_limit_question(q, task, link)
    # end 031 Task 8
    title = _flat(task.title, 200)
    open_row = [{"text": "Open", "url": link}]
    rows: Buttons = []
    if q.body.get("compose") == "plan":
        # plan view: the button and the link open the plan itself
        link = f"{link}/plan"
        open_row = [{"text": "Read the plan", "url": link}]
        # end plan view
        summary = _flat(q.body.get("summary_plain", ""), MAX_SUMMARY)
        first = f"Plan ready: {title} ({_flat(task.repo, 100)}) — {summary}".rstrip()
        hint = "Tap Comment, or reply to this message, to comment on the plan."
        shared: list[dict[str, str]] = []
        for i, a in enumerate(q.body.get("actions", [])):
            label = COMPOSE_LABELS["plan"].get(str(a), str(a).capitalize())
            b = _button(label, q.id, str(i))
            if str(a) in _DESTRUCTIVE:
                rows.append([b])  # never beside another action (fix P)
            else:
                if not shared:
                    rows.append(shared)
                shared.append(b)
    else:
        question = str(q.body.get("question", ""))
        first = f"Question: {title} — {_CONTROL.sub('', question)}"
        # orchestrator first: why it reached the operator, its recommendation
        if q.body.get("why"):
            first += f"\nWhy it reached you: {_flat(q.body['why'], 300)}"
        if q.body.get("recommendation"):
            first += f"\nRecommended: {_flat(q.body['recommendation'], 500)}"
        # end orchestrator first
        hint = "Tap an option, or reply to this message with your answer."
        options = q.body.get("options", [])
        rows = [[_button(_flat(o, 80), q.id, str(i))] for i, o in enumerate(options)]
    parts = (first, hint, f"Details: {link}")
    text = truncate("\n\n".join(parts), link)
    return Rendered(text, [*rows, open_row])


def _compose_callback(q: Question, token: str) -> tuple[dict[str, Any], str]:
    # 031 Task 8: one of the actions, by its index
    if (compose := q.body.get("compose")) in LIMIT_LABELS:
        actions = q.body.get("actions", [])
        action = str(actions[_index(token, len(actions))])
        return {"action": action}, _limit_label(q, str(compose), action)  # 068 Task 4
    # end 031 Task 8
    if q.body.get("compose") == "plan":
        actions = q.body.get("actions", [])
        action = str(actions[_index(token, len(actions))])
        if action == "comment":
            raise NeedsText("reply to this message with your comment")
        return {"action": action}, COMPOSE_LABELS["plan"].get(action, action)
    options = q.body.get("options", [])
    choice = options[_index(token, len(options))]
    return {"action": "answer", "choice": choice}, str(choice)


# end 031 Task 3


def _workflow_callback(
    q: Question, token: str, workflow: str | None = None
) -> tuple[dict[str, Any], str]:
    # 031 Task 3
    if q.body.get("compose") in COMPOSE_LABELS:
        return _compose_callback(q, token)
    # end 031 Task 3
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
    # M4R final fix P (security review 4): no Allow from Telegram.
    if _hidden_on_telegram(q, action):
        raise HooksDashboardOnly("review and allow the hooks on the dashboard")
    # end M4R final fix P
    # M4R Task 13: the label of the button tapped: the workflow kind's own
    # (M4b final fix 6), the body's label set, the shared one; an unknown
    # action reads capitalised for a workflow kind, else as sent (as before).
    default = None if workflow else str(action)
    return {"action": action}, labelled(
        action, workflow=workflow, body=q.body, default=default
    )
    # end M4R Task 13


# end M4 Task 9


MAX_TOOL_TEXT = 1500
_MORE = "\n…({n} more characters, full text on the dashboard)"


def _permission_body(q: Question) -> str:
    """A sentence, the agent's own description as plain data, and the command
    or preview one item per line; the whole body is capped."""
    s = summarize(q.body.get("tool"), q.body.get("input"))
    head = s.heading
    if not q.body.get("tool") and q.body.get("title"):
        head = one_line(q.body["title"], MAX_VALUE)
    lines = [head, s.note] if s.note else [head]
    block = "\n".join(s.prefix + c for c in s.lines)
    if len(block) > MAX_TOOL_TEXT:
        block = block[:MAX_TOOL_TEXT] + _MORE.format(n=len(block) - MAX_TOOL_TEXT)
    return "\n".join(lines) + ("\n\n" + block if block else "")


def render_question(q: Question, run: Run, task: Task, base_url: str) -> Rendered:
    link = question_link(base_url, q.id)
    # M4R Task 13: `agent_title`, never a Linear title (spec §6.4); the
    # same text as before for every other task.
    # repolish Task 7 (Ruling C30): the role and the short title, never a run id.
    head = f"❓ {role_name(run.role)} · {short_title(agent_title(task))}"
    # end repolish Task 7
    # end M4R Task 13
    buttons: Buttons | None = None
    hint = ""
    tail = ""  # Pair Task 4: text after the Details link
    if q.kind in ("permission", "approval"):
        body = _permission_body(q)
        buttons = [[_button("Allow", q.id, "y"), _button("Deny", q.id, "n")]]
    elif q.kind == "failure":
        body = (
            f"Run failed ({q.body.get('error_kind', 'error')}): "
            f"{q.body.get('detail', '')}"
        )
        # M4R Task 13: a manual run's stall or cap question.
        if own := failure_lines(q.body, run=True):
            body = "\n".join(own)
        # end M4R Task 13
        actions = q.body.get("actions", [])
        if actions:
            # retry_other_account gets its own row: its label is long and four
            # buttons on one row are truncated on a phone. The callback token
            # stays the index into `actions`.
            # M4R final fix P (P3): the body's label set (stall, budget) and
            # the one row rule, `_action_rows`.
            buttons = _action_rows(q)
            # end M4R final fix P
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
        # Pair Task 4 (noise fix 7): the note leads, the raw question after
        # the link
        if q.body.get("note"):
            body, _, tail = body.partition("\n")
    # end M4 Task 13a
    else:
        body = json.dumps(q.body, ensure_ascii=False)
        hint = "Answer on the web page."
    # orchestrator first: why it reached the operator, and what it recommends
    lead = escalation_lines(q)
    if lead and q.kind == "routine" and q.body.get("note"):
        body = "\n".join([body, *lead[1:]])  # its note leads the body already
    elif lead:
        body = "\n".join([*lead, body])
    # end orchestrator first
    parts = (head, body, hint, f"Details: {link}", tail)  # Pair Task 4: tail
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons)


# orchestrator first
def escalation_lines(q: Question) -> list[str]:
    """An escalated question's lead: the note, `Why it reached you: <why>`
    and `Recommended: <recommendation>` (each only when set)."""
    body = q.body if isinstance(q.body, dict) else {}
    if body.get("escalated") is not True:
        return []
    lines = [str(body["note"])] if body.get("note") else []
    if body.get("why"):
        lines.append(f"Why it reached you: {body['why']}")
    if body.get("recommendation"):
        lines.append(f"Recommended: {body['recommendation']}")
    return lines


# end orchestrator first


# mockups Task 5: what a question's text says about its mockups on Telegram
# (Switchboard's words only; the photos went before it).
def mockup_lines(total: int, sent: int, withheld: int) -> list[str]:
    """`🖼 N mockups above` when every one not withheld was sent, else
    `🖼 N mockups on the dashboard`; one line more for the withheld."""
    lines: list[str] = []
    shown = total - withheld
    if shown > 0:
        word = "mockup" if shown == 1 else "mockups"
        where = "above" if sent == shown else "on the dashboard"
        lines.append(f"🖼 {shown} {word} {where}")
    if withheld > 0:
        word = "mockup" if withheld == 1 else "mockups"
        lines.append(
            f"{withheld} {word} withheld from Telegram (possible secret):"
            " see the dashboard"
        )
    return lines


# end mockups Task 5


# Pair Task 4 (audit item 12): a delivery's stop reason in words, never the
# raw `error_kind`; another kind keeps the old "(kind)" form.
ERROR_WORDS = {
    "cycle_cap": "hit its correction limit",
    "blockers": "the builder is blocked",
    "stuck_repeat": "is stuck on the same issue",
    "run_stopped": "stopped",
    "crash": "stopped after an error",
    # Pair Task 18 (ruling F23)
    "config_error": "can't run as configured",
    # end Pair Task 18
}


def delivery_stopped(error_kind: Any) -> str:
    """The failure question's first words: "Delivery hit its correction
    limit", "Delivery stopped: the builder is blocked", "Delivery stopped
    (validation)"."""
    kind = str(error_kind or "error")
    words = ERROR_WORDS.get(kind)
    if words is None:
        return f"Delivery stopped ({kind})"
    if words.startswith("the "):
        return f"Delivery stopped: {words}"
    return f"Delivery {words}"


# end Pair Task 4


# M4 Task 13a
MAX_ROUTINE_TEXT = 8000


def _routine_options(q: Question) -> list[str]:
    options = q.body.get("options", [])
    if isinstance(options, list) and all(isinstance(o, str) for o in options):
        return options
    return []


def _routine_parts(q: Question) -> tuple[str, Buttons | None, str]:
    """The escalation note as the headline; the worker's question and
    context after it; options as buttons.

    Pair Task 4 (noise fix 7): the orchestrator's plain note leads; the
    worker's raw question follows as `Question: …` (render_question puts it
    after the Details link), and the word "Routine" is gone."""
    lines = [str(q.body["note"])] if q.body.get("note") else []
    lines.append(f"Question: {q.body.get('question', '')}")
    if q.body.get("context"):
        lines.append(f"Context: {q.body['context']}")
    # end Pair Task 4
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
        # M4R Task 13: the label of the button tapped (the body's label set).
        return {"action": action}, labelled(action, body=q.body, default=str(action))
        # end M4R Task 13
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
        # 031 Task 3: a reply to a composed task's plan approval is a
        # Comment; to its ask_operator question, the answer in words.
        compose = q.body.get("compose")
        if compose == "plan" and text.strip():
            return {"action": "comment", "text": text.strip()}
        if compose == "ask" and text.strip():
            return {"action": "answer", "text": text.strip()}
        # end 031 Task 3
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
    # fullaccess multipick: "1 & 2", "1,2", "both", "all" name the options
    return {"answers": {item["question"]: picks.resolve_text(item, text.strip())}}
    # end fullaccess multipick


def answered_text(original: str, choice: str) -> str:
    if len(choice) > 200:
        choice = choice[:199] + "…"
    return truncate(f"{original}\n\n✓ {choice}", "", limit=4000)


# M4R Task 13: stall, cap and hook questions (spec §6, §6.4, §7.4, §9.2, §10).
# Telegram gets Switchboard's words only: the Core-written `detail` and the
# unblock `sentence` (Tasks 9, 10), cap numbers, step kinds, causes and
# account aliases. Never a stall's evidence, a hook's output tail or a
# planted hook's command (the dashboard shows those, as text), and never a
# plan entry's input (it carries the stalled step's input).
_LABEL_SET = re.compile(r"[a-z][a-z_]{0,39}")
_IDENT = re.compile(r"[a-z][a-z_]{0,39}")
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
PERCENT = "{percent}"
MAX_LINE = 400
MAX_EARLIER = 5
MAX_TOP_RUNS = 3
_CAP_WORDS = {
    "minutes": "Agent-time cap",
    "tokens": "Token cap",
    "cost_usd": "Cost cap",
}
_OTHER_CAPS = (("minutes", "Agent time"), ("tokens", "tokens"), ("cost_usd", "cost"))
# M4R final fix P: millions only from 1,000,000 (100,000 read "0.1M of 0.1M").
_TOKENS_IN_MILLIONS = 1_000_000
# end M4R final fix P


def label_set(body: dict[str, Any]) -> str | None:
    """The body's own label set (`labels: "stall"` reads `stall.<action>`),
    or None when it names none or something that is not a plain name."""
    value = body.get("labels")
    return value if isinstance(value, str) and _LABEL_SET.fullmatch(value) else None


def _percent(body: dict[str, Any]) -> int | None:
    extend = body.get("extend")
    value = extend.get("percent") if isinstance(extend, dict) else None
    return value if type(value) is int and 0 < value <= 1000 else None


def labelled(
    action: Any,
    *,
    workflow: str | None = None,
    body: dict[str, Any] | None = None,
    default: str | None = None,
) -> str:
    """An action's label: the workflow kind's own (`review_stack.cancel`),
    then the body's label set (`stall.retry_step`), then the shared one.
    A label holding `{percent}` takes Extend's percent from the body; with
    none, " by {percent}%" is dropped ("Extend and continue"), never shown as
    a placeholder. An action with no label: `default`, else the name
    capitalised."""
    a = str(action)
    body = body or {}
    for prefix in (workflow, label_set(body)):
        text = _ACTION_LABELS.get(f"{prefix}.{a}") if prefix else None
        if text is None:
            continue
        if PERCENT in text:
            percent = _percent(body)
            if percent is None:
                text = text.replace(f" by {PERCENT}%", "")
            else:
                text = text.replace(PERCENT, str(percent))
            if PERCENT in text:
                continue
        return text
    plain = _ACTION_LABELS.get(a)
    if plain is not None and PERCENT not in plain:
        return plain
    return a.capitalize() if default is None else default


def _line(value: Any, cap: int = MAX_LINE) -> str:
    return " ".join(str(value).split())[:cap]


def _ident(value: Any) -> str | None:
    return value if isinstance(value, str) and _IDENT.fullmatch(value) else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value != value or abs(value) >= 2**53:  # NaN, absurd
        return None
    return float(value)


def failure_lines(body: dict[str, Any], *, run: bool = False) -> list[str] | None:
    """The lines of a stall (`error_kind` stalled, with its `stall` facts)
    or cap (`budget`, with its `cap`) question; None for any other body,
    which keeps its M4 rendering. `run`: a manual run's run question."""
    kind = body.get("error_kind")
    if kind == "stalled" and isinstance(body.get("stall"), dict):
        return _stall_lines(body, run=run)
    if kind == "budget" and isinstance(body.get("cap"), dict):
        return _cap_lines(body)
    return None


def _stall_lines(body: dict[str, Any], *, run: bool) -> list[str]:
    """The cause line, the one action that unblocks it, the earlier stalls
    (spec §6.2, §6.3)."""
    stall = body["stall"]
    cause = _ident(stall.get("cause")) or "stalled"
    seq = _count(stall.get("seq")) or 1
    detail = _line(body.get("detail", ""))
    unblock = body.get("unblock")
    raw = unblock.get("sentence") if isinstance(unblock, dict) else body.get("sentence")
    sentence = _line(raw) if isinstance(raw, str) else ""
    if run:  # Task 10: the detail is the verdict's (no sentence in it)
        again = " again" if seq > 1 else ""
        head = f"Run stalled{again} ({cause}): {detail}"
    else:  # Task 9: "<Step> stalled again (<cause>): <verdict>. <sentence>"
        head = detail.removesuffix(f" {sentence}") if sentence else detail
    lines = [f"⛔ {head}" if head.endswith((".", ")")) else f"⛔ {head}."]
    recommended = body.get("recommended")
    actions = [a for a in body.get("actions", []) if isinstance(a, str)]
    if sentence and recommended in actions:
        fix = labelled(recommended, body=body)
        lines.append(f"Most likely fix: {fix}. {sentence}")
    elif sentence and (name := _ident(recommended)):
        fix = name.replace("_", " ").capitalize()
        lines.append(f"Most likely fix: {fix}. {sentence}")
    elif sentence:
        lines.append(sentence)
    previous = stall.get("previous")
    earlier = [
        f"#{n} {_ident(p.get('cause')) or 'stalled'}"
        for p in (previous if isinstance(previous, list) else [])[:MAX_EARLIER]
        if isinstance(p, dict) and (n := _count(p.get("seq")))
    ]
    if earlier:
        lines.append("Earlier stalls: " + ", ".join(earlier))
    return lines


def _tokens(value: float) -> str:
    if value >= _TOKENS_IN_MILLIONS:
        return f"{value / 1_000_000:,.1f}M"
    return f"{round(value):,}"


def _minutes(value: float) -> str:
    return f"{value:,.1f}".removesuffix(".0")


def amount(kind: str, value: float) -> str:
    """A cap value with its unit: "1.3M tokens", "42.5 min", "$6.20"."""
    if kind == "tokens":
        return f"{_tokens(value)} tokens"
    if kind == "minutes":
        return f"{_minutes(value)} min"
    return f"${value:,.2f}"


def _pair(kind: str, used: float, cap: float | None, *, unit: bool = True) -> str:
    """Used against the cap: "1.3M of 1.0M tokens", "181 of 180 min",
    "$6.20 of $60.00"; "(no cap)" when that cap is off."""
    if cap is None:
        return f"{amount(kind, used)} (no cap)"
    if kind == "tokens":
        return f"{_tokens(used)} of {_tokens(cap)}" + (" tokens" if unit else "")
    if kind == "minutes":
        return f"{_minutes(used)} of {_minutes(cap)} min"
    return f"${used:,.2f} of ${cap:,.2f}"


def _cost_note(body: dict[str, Any]) -> str:
    note = body.get("cost_note")
    if isinstance(note, str) and note.startswith("cost incomplete"):
        return f" ({_line(note, 100)})"
    return " (cost incomplete)"


def _cap_lines(body: dict[str, Any]) -> list[str] | None:
    """The cap reached (used of allowed, with units), what was stopped, what
    Extend adds, the other caps, the top runs by tokens (spec §7.4)."""
    cap = body["cap"]
    kind = cap.get("kind")
    used, allowed = _number(cap.get("used")), _number(cap.get("cap"))
    if kind not in _CAP_WORDS or used is None or allowed is None:
        return None
    budget = body.get("budget") if isinstance(body.get("budget"), dict) else {}
    complete = budget.get("cost_complete") is not False
    head = f"⛔ {_CAP_WORDS[kind]} reached: {_pair(kind, used, allowed)}"
    if kind == "cost_usd" and not complete:
        head += _cost_note(body)
    lines = [head + "."]
    if body.get("reached") == "start":
        lines.append("The step was not started.")
    else:
        lines.append("The run was stopped; its worktree is kept.")
    extend = body.get("extend") if isinstance(body.get("extend"), dict) else {}
    more = _number(extend.get("amount"))
    if extend.get("kind") == kind and more is not None:
        percent = _percent(body)
        share = f" ({percent}%)" if percent else ""
        lines.append(f"Extend adds {amount(kind, more)}{share}.")
    others = []
    for other, word in _OTHER_CAPS:
        part = budget.get(other)
        if other == kind or not isinstance(part, dict):
            continue
        got = _number(part.get("used"))
        if got is None:
            continue
        text = _pair(other, got, _number(part.get("cap")), unit=False)
        if other == "cost_usd" and not complete:
            text += _cost_note(body)
        others.append(f"{word}: {text}")
    if others:
        lines.append(" · ".join(others))
    rows = []
    top = body.get("top_runs")
    for r in (top if isinstance(top, list) else [])[:MAX_TOP_RUNS]:
        tokens = _count(r.get("tokens")) if isinstance(r, dict) else None
        if tokens is None:
            continue
        step = _ident(r.get("step_kind"))
        what = _step_word(step) if step else "Manual run"
        acct = r.get("account")
        who = acct if isinstance(acct, str) and _ALIAS.fullmatch(acct) else "no account"
        rows.append(f"• {what} · {who} · {_tokens(tokens)} tokens")
    if rows:
        lines.append("Top runs by tokens:")
        lines += rows
    return lines


def _step_word(kind: str) -> str:
    """How the operator reads a step kind ("Build", "PR review")."""
    from switchboard.core.stalls import step_label

    return step_label(kind)


# end M4R Task 13


# P2c Task 5
def helper_proposal(
    parent: Task, draft: Task, helper_id: str, base_url: str
) -> Rendered:
    """An `implement` proposal's notice (helpers/proposals.py): Core's text
    only, the parent's `agent_title` and the draft's Core-made title, with
    Start and Dismiss. The worker's brief never reaches Telegram: the
    operator reads it on the draft's page, where it is fenced data."""
    from switchboard.helpers import proposals

    text = (
        f"{agent_title(parent)} proposes a separate task: {draft.title}\n"
        "It starts only if you tap Start. Read its brief first: "
        f"{task_link(base_url, draft.id)}"
    )
    row = [
        {
            "text": action_labels.ACTION_LABELS[f"helper_proposal.{verb}"],
            "callback_data": proposals.callback(verb, helper_id),
        }
        for verb in proposals.VERBS
    ]
    return Rendered(text, [row])


# end P2c Task 5

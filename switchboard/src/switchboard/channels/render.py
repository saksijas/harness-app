"""Plain-text rendering of questions for Telegram, and button/reply mapping."""

import json
from dataclasses import dataclass
from typing import Any

from switchboard.channels.telegram_api import Buttons
from switchboard.core.models import Question, Run, Task
from switchboard.text import MAX_UNITS as MAX_UNITS  # re-exported
from switchboard.text import truncate as truncate
from switchboard.text import utf16_len as utf16_len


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
_ACTION_LABELS = {"retry_other_account": "Retry on another account"}
# Failure actions shown on a keyboard row of their own (Task 12 review).
_OWN_ROW = frozenset({"retry_other_account"})


def _button(label: str, question_id: str, token: str) -> dict[str, str]:
    return {"text": label, "callback_data": callback_data(question_id, token)}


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
    else:
        body = json.dumps(q.body, ensure_ascii=False)
        hint = "Answer on the web page."
    parts = (head, body, hint, f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons)


def _index(token: str, size: int) -> int:
    if not (token.isascii() and token.isdigit()) or int(token) >= size:
        raise ValueError(f"bad button token {token!r}")
    return int(token)


def callback_to_answer(q: Question, token: str) -> tuple[dict[str, Any], str]:
    """Map a button token to (answer for RunManager.answer, label to show)."""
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
    raise ValueError(f"{q.kind} questions cannot be answered with a button")


def text_reply_to_answer(q: Question, text: str) -> dict[str, Any] | None:
    """A free-text reply answers a single-question decision ("other")."""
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

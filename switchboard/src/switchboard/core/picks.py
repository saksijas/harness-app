"""Typed picks on a decision question (fullaccess multipick, t_89d034dd7471).

An operator answers a decision in words: a Telegram reply, the chat (the
orchestrator relays it with `answer_question`) or the dashboard's free-text
box. A reply that only names options by their position ("1 & 2", "1,2",
"1 and 2", "2"), "both" (exactly two options) or "all" is turned into the
options' full labels, in the options' order, joined with ", " (the
dashboard's multi-select answer), so the agent never has to guess what a
number meant. Anything else (an option's own label, "1 or 2", "use 8080",
a number past the last option) stays the operator's text, verbatim.

`resolve_answers` runs in Core (`RunManager.answer`) for every channel, so
the stored answer is the one the agent got.
"""

import re
from typing import Any

# Whole-reply number lists only: "1 & 2", "1,2", "1, 2 and 3", "1 + 2".
_NUMBERS = re.compile(r"[0-9]+(?:\s*(?:,|&|\+|\band\b|\s)\s*[0-9]+)*")
_SPLIT = re.compile(r"[0-9]+")
JOIN = ", "


def _labels(item: dict[str, Any]) -> list[str] | None:
    options = item.get("options")
    if not isinstance(options, list) or not options:
        return None
    labels = [o.get("label") if isinstance(o, dict) else None for o in options]
    if not all(isinstance(label, str) and label for label in labels):
        return None
    return labels  # type: ignore[return-value]


def pick_indexes(labels: list[str], text: str) -> list[int] | None:
    """The 0-based options a reply names, in the options' order, or None
    when it is not a pick (free text)."""
    said = " ".join(text.split()).lower()
    if not said or any(said == label.strip().lower() for label in labels):
        return None  # an option's own label is already the answer
    if said == "all":
        return list(range(len(labels)))
    if said == "both":
        return [0, 1] if len(labels) == 2 else None
    if not said.isascii() or not _NUMBERS.fullmatch(said):
        return None
    picked = {int(n) for n in _SPLIT.findall(said)}
    if not all(1 <= n <= len(labels) for n in picked):
        return None
    return sorted(n - 1 for n in picked)


def resolve_text(item: dict[str, Any], text: str) -> str:
    """The answer for one question: the picked labels, else `text`."""
    labels = _labels(item)
    picked = pick_indexes(labels, text) if labels else None
    if picked is None:
        return text
    return JOIN.join(labels[i] for i in picked)  # type: ignore[index]


def resolve_answers(body: dict[str, Any], answers: dict[str, Any]) -> dict[str, Any]:
    """`answers` ({question text: answer}) with typed picks resolved; a key
    that names no question of `body`, or a non-string value, is kept."""
    items = body.get("questions")
    by_text = {
        i["question"]: i
        for i in (items if isinstance(items, list) else [])
        if isinstance(i, dict) and isinstance(i.get("question"), str)
    }
    out: dict[str, Any] = {}
    for key, value in answers.items():
        item = by_text.get(key)
        out[key] = (
            resolve_text(item, value)
            if item is not None and isinstance(value, str)
            else value
        )
    return out

"""088 T7: a platform crew ask in Telegram.

The card names the kind, the question and the default, with Apply default
(`def`), Answer (`ans`) and Skip (`skp`) (088 R2: no Take rec; the protocol
has no recommendation field).
Button data is `cw:<verb>:<ask id>` (at most 64 bytes). Three limits (spec §4,
§6): a T2 ask has no Apply default; an item that carries a `pr` (a verdict
wait) and an alarm get no rule buttons, only the link to the Crew desk, since
a verdict is never approved from Telegram. All rulings go through
`crew_platform_actions.start_rule`, the action the web API calls too."""

import hashlib  # 088 R2
import json  # 088 R2
from typing import TYPE_CHECKING, Any

from switchboard.core import crew_platform_actions as actions
from switchboard.core import crew_platform_store as store
from switchboard.core.crew_platform import NeedItem
from switchboard.steps import clean

if TYPE_CHECKING:
    from switchboard.core.service import Core

PREFIX = "cw"
VERBS = ("def", "ans", "skp")
NO_DEFAULT = "A T2 ask has no default"
GONE = "That ask is no longer open."
INVALID = "That button is no longer valid."
ANSWER_PROMPT = "Reply to the card with your answer."
SENT_KINDS = ("T2", "T1-past", "T1-unreadable", "alarm")
LABELS = {"def": "Apply default", "ans": "Answer", "skp": "Skip"}
KEYED_KINDS = ("alarm", "decided")  # 088 R2


def ask_key(item: NeedItem) -> str | None:
    if item.ask_id:
        return item.ask_id
    # 088 R2: an alarm or a decided line has no ask comment: a key from its
    # text, so it reaches Telegram once
    if item.kind in KEYED_KINDS:
        text = json.dumps([item.issue, item.pr, item.question], default=str)
        return f"{item.kind}:{hashlib.sha256(text.encode()).hexdigest()[:12]}"
    # end 088 R2
    return item.issue or item.subject


def is_button(data: str) -> bool:
    return data.startswith(f"{PREFIX}:")


def _data(verb: str, ask_id: str) -> str | None:
    data = f"{PREFIX}:{verb}:{ask_id}"
    return data if len(data.encode()) <= 64 else None


def desk_link(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/crew/asks"  # 089: Asks left /crew


def card(item: NeedItem, base_url: str) -> tuple[str, list[tuple[str, str]]]:
    """(text, buttons as (label, callback data)) for one item."""
    ask_id = ask_key(item)
    head = f"{item.kind}: {clean(item.title or item.question)}"
    lines = [head]
    if item.title and item.question:
        lines.append(clean(item.question))
    if item.default and item.kind != "T2":
        lines.append(f"Default: {clean(item.default)}")
    if item.issue:
        lines.append(item.issue)
    lines.append(f"Open Crew desk: {desk_link(base_url)}")
    buttons: list[tuple[str, str]] = []
    if ask_id and item.pr is None and item.kind != "alarm":
        verbs = ["def"] if item.kind != "T2" and item.default else []
        verbs += ["ans", "skp"]
        for verb in verbs:
            data = _data(verb, ask_id)
            if data is not None:
                buttons.append((LABELS[verb], data))
    return "\n".join(lines), buttons


def find_item(core: "Core", ask_id: str) -> NeedItem | None:
    doc, _as_of, _stale = store.latest(core)
    if doc is None:
        return None
    return next((i for i in doc.items if ask_key(i) == ask_id), None)


async def handle_button(manager: Any, data: str) -> str:
    """The note for the operator's tap; never raises on bad data."""
    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != PREFIX or parts[1] not in VERBS:
        return INVALID
    verb, ask_id = parts[1], parts[2]
    core = manager.core
    item = find_item(core, ask_id)
    if item is None:
        return GONE
    if item.pr is not None or item.kind == "alarm":
        return "Open the Crew desk for this one."
    if verb == "skp":
        store.skip(core, ask_id, store.skip_marker(item))
        with core.tx():  # as the web's Skip records it
            core._event(
                "crew_platform", ask_id, "crew_platform.skipped",
                ask_id=ask_id, until_changed=True,
            )  # fmt: skip
        return "Skipped until it changes."
    if verb == "ans":
        return ANSWER_PROMPT
    return _start(manager, actions.RuleIn(ask_id=ask_id, how="default"))


def _start(manager: Any, body: "actions.RuleIn") -> str:
    try:
        actions.start_rule(manager, body)
    except actions.NoDefault as exc:
        return str(exc)
    except actions.RuleBusy:
        return "A ruling for that ask is already running."
    return "Ruling started."


def answer_with_text(manager: Any, ask_id: str, text: str) -> str:
    """The reply to a card: its text is the answer, in writing."""
    return _start(manager, actions.RuleIn(ask_id=ask_id, answer=text, how="in-writing"))

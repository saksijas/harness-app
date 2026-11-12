"""Approval cards on Telegram (core/approvals.py): the same words and
buttons as the dashboard's chat.

- One card: who and for what, `Needs: <Core's kind label>`, PR #34's
  sentence, the agent's own note marked as its words, and the exact command
  or path; buttons Allow / Deny (`a:<question id>:y|n`, as before) and,
  when Core offers one, "Always allow ..." (`a:<question id>:w`).
- 086 T5: with telegram.always_behind_more on, a card is Deny, "Allow
  once", then "More…" (`a:<id>:m`), which swaps the keyboard to the offer
  and "Back" (`a:<id>:b`); a batch then has no Always row.
- A batch: when a permission question arrives while others with the same
  kind, role, repo and offer wait, one message lists them all with
  "Allow all N" and "Review each" (`b:<batch id>:a|r`) and the offer
  (`b:<batch id>:w`). The batch's members are frozen when it is posted
  (core/approvals.save_batch): a later question is never answered by it.

All text is plain (never a parse_mode); agent text is data.
"""

from switchboard.channels.render import Rendered, question_link, truncate
from switchboard.channels.telegram_api import Buttons
from switchboard.core.approvals import Card, Offer, group_title
from switchboard.core.models import short_title  # repolish final fix (A-m2)

MAX_BLOCK = 1500
MAX_BATCH_LINES = 40
_MORE = "\n…({n} more characters, full text on the dashboard)"
BATCH_PREFIX = "b"
BATCH_ACTIONS = ("a", "r", "w")


def head(c: Card) -> str:
    who = "" if c.role == "manual" else f"{c.role_label} · "
    # repolish final fix (A-m2, Ruling C30): role and short title, no raw ids
    return f"❓ {who}{short_title(c.task_title)}"
    # end repolish final fix


def body(c: Card) -> str:
    """Needs, the sentence, the agent's note (marked), then the block."""
    lines = [f"Needs: {c.kind_label}", c.heading]
    if c.description:
        lines.append(f"Agent's note (its own words): {c.description}")
    block = "\n".join(c.lines)
    if len(block) > MAX_BLOCK:
        block = block[:MAX_BLOCK] + _MORE.format(n=len(block) - MAX_BLOCK)
    return "\n".join(lines) + ("\n\n" + block if block else "")


def _q_button(label: str, question_id: str, token: str) -> dict[str, str]:
    data = f"a:{question_id}:{token}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return {"text": label, "callback_data": data}


def batch_button(label: str, batch_id: str, action: str) -> dict[str, str]:
    data = f"{BATCH_PREFIX}:{batch_id}:{action}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return {"text": label, "callback_data": data}


def is_batch_button(data: str) -> bool:
    return data.startswith(f"{BATCH_PREFIX}:")


def parse_batch(data: str) -> tuple[str, str]:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != BATCH_PREFIX or parts[2] not in BATCH_ACTIONS:
        raise ValueError(f"unknown batch button {data!r}")
    return parts[1], parts[2]


# 086 T5 (R35): with telegram.always_behind_more, "Always allow" is never
# one tap away: row 1 Deny, Allow once; row 2 More… (`m`), which edits the
# keyboard to the offer (`w`) and Back (`b`). No offer: no More.
MORE = "More…"
BACK = "Back"
ALLOW_ONCE = "Allow once"
DENY = "Deny"


def card_keyboard(c: Card) -> Buttons:
    """The keyboard of a card behind More (the flag on)."""
    q = c.question_id
    buttons: Buttons = [[_q_button(DENY, q, "n"), _q_button(ALLOW_ONCE, q, "y")]]
    if c.offer is not None:
        buttons.append([_q_button(MORE, q, "m")])
    return buttons


def more_keyboard(c: Card) -> Buttons | None:
    """The keyboard after More: the offer and Back (None: no offer)."""
    if c.offer is None:
        return None
    q = c.question_id
    return [[_q_button(c.offer.label, q, "w")], [_q_button(BACK, q, "b")]]


# end 086 T5


def render_card(
    c: Card,
    base_url: str,
    *,
    always_behind_more: bool = False,  # 086 T5
) -> Rendered:
    link = question_link(base_url, c.question_id)
    buttons: Buttons = [
        [_q_button("Allow", c.question_id, "y"), _q_button("Deny", c.question_id, "n")]
    ]
    if c.offer is not None:
        buttons.append([_q_button(c.offer.label, c.question_id, "w")])
    if always_behind_more:  # 086 T5
        buttons = card_keyboard(c)
    parts = (head(c), body(c), f"Details: {link}")
    return Rendered(truncate("\n\n".join(p for p in parts if p), link), buttons)


def render_batch(
    cards: list[Card],
    batch_id: str,
    base_url: str,
    *,
    always_behind_more: bool = False,  # 086 T5
) -> Rendered:
    first = cards[0]
    lines = [f"❓ {group_title(cards)}", f"Needs: {first.kind_label}"]
    for c in cards:
        lines.append(f"\n• {short_title(c.task_title)}")  # repolish final fix (A-m2)
        lines += c.lines[:5] or [c.heading]
        if c.description:
            lines.append(f"  Agent's note (its own words): {c.description}")
    lines = lines[:MAX_BATCH_LINES]
    n = len(cards)
    buttons: Buttons = [
        [
            batch_button(f"Allow all {n}", batch_id, "a"),
            batch_button("Review each", batch_id, "r"),
        ]
    ]
    offer: Offer | None = first.offer
    # 086 T5: behind More, a batch has no one-tap Always (Review each posts
    # the cards, each with its own More)
    if offer is not None and not always_behind_more:
        buttons.append([batch_button(offer.label, batch_id, "w")])
    link = f"{base_url.rstrip('/')}/app/chat"
    text = "\n".join(lines) + f"\n\nDetails: {link}"
    return Rendered(truncate(text, link), buttons)

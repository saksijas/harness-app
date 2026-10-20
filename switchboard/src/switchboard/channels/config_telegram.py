"""Config proposals in Telegram (core/config_proposals.py; the grants
pattern, channels/grants_telegram.py).

A proposal (the orchestrator's `propose_config_change`) is posted once, as
the attention gate's `gate.config` interrupt: the reason, "This changes a
security setting" when a key is sensitive, the whole unified diff, then
Apply and Dismiss. The operator's tap is what writes the file.

Nothing is approved unseen: a card whose diff does not fit in one Telegram
message (text.MAX_UNITS) carries no Apply button; it names the size, links
the dashboard (where the whole diff is shown before Apply) and offers
Dismiss only.

Button data is `cfg:<proposal id>:apply|dismiss` (at most 64 bytes),
separate from the questions' `a:`, the grants' `g:` and the connector
writes' `c:` buttons.
"""

from typing import TYPE_CHECKING

from switchboard.channels.telegram_api import Buttons
from switchboard.core import config_proposals as cp
from switchboard.text import MAX_UNITS, utf16_len

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

PREFIX = "cfg"
ACTIONS = {"apply": "Apply", "dismiss": "Dismiss"}
HEAD = "Settings change proposed by the orchestrator (switchboard.yaml):"
TAIL = (
    "Apply writes it (the old file is kept as a backup); it takes effect on "
    "the next daemon restart. Dismiss changes nothing."
)


def _button(label: str, proposal_id: str, action: str) -> dict[str, str]:
    data = f"{PREFIX}:{proposal_id}:{action}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return {"text": label, "callback_data": data}


def is_config_button(data: str) -> bool:
    return data.startswith(f"{PREFIX}:")


def card_message(p: cp.Proposal, base_url: str) -> tuple[str, Buttons]:
    head = [HEAD, f"Its reason: {p.reason or '(none given)'}"]
    if p.sensitive:
        head.append(f"{cp.SECURITY_LINE}: {', '.join(p.sensitive)}.")
    text = "\n".join([*head, p.diff, TAIL])
    if utf16_len(text) <= MAX_UNITS:
        row = [_button(label, p.id, action) for action, label in ACTIONS.items()]
        return text, [row]
    link = f"{base_url.rstrip('/')}/chat"
    short = "\n".join(
        [
            *head,
            f"The diff is {p.diff_lines} lines, too long to show here in full. "
            f"Read it and apply it on the dashboard: {link}",
            "Dismiss changes nothing.",
        ]
    )
    return short, [[_button(ACTIONS["dismiss"], p.id, "dismiss")]]


async def handle_button(manager: "RunManager", data: str) -> str:
    """The note for the operator's tap; never raises on bad data."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != PREFIX or parts[2] not in ACTIONS:
        return "That button is no longer valid."
    proposal_id, action = parts[1], parts[2]
    core = manager.core
    try:
        if action == "dismiss":
            cp.dismiss(core, proposal_id, by="operator", via="telegram")
            return "✓ Dismissed: nothing was written."
        cp.apply(
            core,
            proposal_id,
            config_dir=manager.config.config_dir,
            by="operator",
            via="telegram",
        )
    except cp.Missing:
        return "That button is no longer valid."
    except cp.ProposalError as exc:
        return str(exc)
    return f"✓ {cp.RESTART_NOTE}"

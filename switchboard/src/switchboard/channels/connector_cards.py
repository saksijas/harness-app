"""Connectors Task 3: an orchestrator connector write in Telegram.

The card names the connector and the tool, then what the call would write
(core/connector_approvals.summary_lines: one cleaned line per input key),
with Allow and Deny. Button data is `c:<approval id>:allow|deny` (at most 64
bytes), separate from the questions' `a:` and the grants' `g:` buttons.
There is no "Always allow": every write is asked.
"""

from typing import TYPE_CHECKING

from switchboard.channels.telegram_api import Buttons
from switchboard.core.connector_approvals import AlreadyAnswered, Approval
from switchboard.core.service import NotFound
from switchboard.steps import clean

if TYPE_CHECKING:
    from switchboard.core.connector_approvals import ConnectorApprovals

PREFIX = "c"
ACTIONS = {"allow": "Allow", "deny": "Deny"}


def _button(label: str, approval_id: str, action: str) -> dict[str, str]:
    data = f"{PREFIX}:{approval_id}:{action}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return {"text": label, "callback_data": data}


def is_connector_button(data: str) -> bool:
    return data.startswith(f"{PREFIX}:")


def card_message(
    approval: Approval, lines: list[str], timeout_seconds: float
) -> tuple[str, Buttons]:
    minutes = max(1, round(timeout_seconds / 60))
    text = "\n".join(
        [
            f"The orchestrator wants to write to {clean(approval.connector)}:",
            clean(approval.tool),
            *lines,
            f"Allow runs this one call; Deny refuses it. No answer in {minutes} "
            "min refuses it.",
        ]
    )
    row = [_button(label, approval.id, action) for action, label in ACTIONS.items()]
    return text, [row]


async def handle_button(approvals: "ConnectorApprovals | None", data: str) -> str:
    """The note for the operator's tap; never raises on bad data."""
    parts = data.split(":")
    if (
        approvals is None
        or len(parts) != 3
        or parts[0] != PREFIX
        or parts[2] not in ACTIONS
    ):
        return "That button is no longer valid."
    approval_id, action = parts[1], parts[2]
    try:
        got = await approvals.answer(
            approval_id, action == "allow", by="operator", via="telegram"
        )
    except AlreadyAnswered:
        return "That write was already answered (or timed out)."
    except NotFound:
        return "That button is no longer valid."
    verb = "Allowed" if got.status == "allowed" else "Denied"
    return f"✓ {verb}: {clean(got.connector)} {clean(got.tool)}"

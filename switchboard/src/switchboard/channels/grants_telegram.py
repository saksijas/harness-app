"""Permission grants in Telegram (yolo mode, core/grants.py).

- A proposal (the orchestrator's `propose_grant`) is posted in plain words
  with Grant, Grant for 1 hour and No; the operator's tap is what creates
  the grant.
- `/grants` lists the grants in force with a Revoke button each (a
  repos.yaml yolo grant says how to turn it off instead), then any proposal
  still waiting, with its buttons.

Button data is `g:<grant id>:<grant|hour|no|revoke>` (at most 64 bytes),
separate from the questions' `a:` buttons (channels/render.py).
"""

from typing import TYPE_CHECKING

from switchboard.channels.telegram_api import Buttons
from switchboard.core import grants

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

PREFIX = "g"
ACTIONS = (*grants.ANSWERS, "revoke")


def _button(label: str, grant_id: str, action: str) -> dict[str, str]:
    data = f"{PREFIX}:{grant_id}:{action}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data is limited to 64 bytes")
    return {"text": label, "callback_data": data}


def is_grant_button(data: str) -> bool:
    return data.startswith(f"{PREFIX}:")


def proposal_message(g: grants.Grant) -> tuple[str, Buttons]:
    text = f"Permission grant proposed by the orchestrator:\n{g.question()}"
    if g.reason:
        text += f"\nIts reason: {g.reason}"
    text += (
        "\nNever covered: web tools, changed skills, edits outside the "
        "worktree, Codex approvals and Switchboard's own gates."
    )
    row = [_button(grants.ANSWER_LABELS[a], g.id, a) for a in grants.ANSWERS]
    return text, [row]


def list_message(manager: "RunManager") -> tuple[str, Buttons]:
    core, config = manager.core, manager.config
    active = grants.active(core, config)
    waiting = grants.proposals(core)
    if not active and not waiting:
        return "No permission grants: every request asks you.", []
    lines: list[str] = []
    buttons: Buttons = []
    if active:
        lines.append(f"{len(active)} grant(s) in force (these run without asking):")
    for n, g in enumerate(active, 1):
        until = f" until {g.expires_at}" if g.expires_at else ""
        lines.append(f"{n}. {g.describe()}{until} [{g.id}]")
        if g.source == "config":
            lines.append("   (repos.yaml yolo: true; set yolo: false to revoke)")
        else:
            buttons.append([_button(f"Revoke {n}", g.id, "revoke")])
    for g in waiting:
        _, rows = proposal_message(g)
        lines.append(f"\nWaiting for you: {g.question()} [{g.id}]")
        buttons += rows
    return "\n".join(lines), buttons


async def handle_button(manager: "RunManager", data: str) -> str:
    """The note for the operator's tap; never raises on bad data."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != PREFIX or parts[2] not in ACTIONS:
        return "That button is no longer valid."
    grant_id, action = parts[1], parts[2]
    try:
        if action == "revoke":
            g = grants.revoke(manager.core, grant_id, by="operator")
            return f"✓ Revoked: {g.describe()}"
        g = grants.answer_proposal(manager.core, grant_id, action, by="operator")
    except grants.GrantError as exc:
        return str(exc)
    if g.status != "active":
        return "✓ No grant made."
    answered = await manager.apply_grants()
    more = f"; answered {len(answered)} waiting request(s)" if answered else ""
    return f"✓ {grants.ANSWER_LABELS[action]}: {g.describe()}{more}"

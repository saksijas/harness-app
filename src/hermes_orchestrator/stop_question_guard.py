"""INFRA-619: the Stop-on-question guard.

A seat or child that ends its turn with a question or an offer ("shall
I...", "want me to...", an unexecuted "(Recommended)" option) idles
until someone reads the pane -- and nobody does. This module is the
decision half of one extension to the EXISTING Stop paths (the
``stop-callback`` composite hook seats already run, and the
``child-stop`` SubagentStop hook); it is not a hook of its own.

When the final assistant text ends that way, the stop is blocked ONCE
with a re-evaluation message. The agent either proceeds, or confirms
the stop by ending its next message with :data:`CONFIRM_TOKEN`, which
the block message names. A genuine operator question goes through
``decision request`` (INFRA-604), never a pane question.

Loop safety is three independent guards; any one lets the stop through:

* Claude Code's ``stop_hook_active`` (already continuing off a Stop
  hook);
* the confirm token in the final message;
* a short per-session state file under ``<state>/stop-guard/`` naming
  the digest of the message last blocked, so the same ending is never
  blocked twice.

Every failure (unreadable transcript, unwritable state) fails OPEN: a
guard must never wedge a seat. The final assistant message comes from
the hook payload's ``last_assistant_message`` when present; otherwise
the transcript is STREAMED one line at a time (INFRA-612:
:mod:`transcript_lines`) and only the last assistant record is kept --
never the whole file.

Away-from-keyboard window: while ``<state>/stop-guard/away-until``
holds a future ISO-8601 timestamp the block message nudges harder (the
operator is not reading panes; decide with the standing rulings, or
file a decision request). The window is read-only here: the operator
writes the file.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from hermes_orchestrator.transcript_lines import iter_lines

CONFIRM_TOKEN = "[stop-confirmed]"
STATE_DIRNAME = "stop-guard"
AWAY_FILENAME = "away-until"

#: How much of the final message's tail is inspected.
_TAIL_CHARS = 1500
#: An assistant record that could carry the final text; tested on raw
#: bytes so non-matching lines are never decoded.
_ASSISTANT_NEEDLE = (b'"assistant"',)

_OFFER = re.compile(
    r"\b(?:shall i|should i|want me to|would you like|do you want me to|"
    r"if you(?:'d| would) like,? i (?:can|could|will))\b",
    re.IGNORECASE,
)
_RECOMMENDED = re.compile(r"\(recommended\)", re.IGNORECASE)
_TRAILING_MARKUP = " \t\r\n\"'`*_)]}>"


@dataclass(frozen=True, slots=True)
class GuardDecision:
    """``block_reason`` is set only when the stop must be blocked."""

    block_reason: str | None
    kind: str | None = None


def _text_of(record: object) -> str | None:
    """The joined text of an assistant record; ``""`` when it ended on a
    tool call (the turn is not over); ``None`` when it says nothing
    about the turn's ending (not an assistant record, thinking only)."""

    if not isinstance(record, dict):
        return None
    message = record.get("message")
    if record.get("type") != "assistant" or not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    texts: list[str] = []
    saw_tool = False
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block.get("type") == "tool_use":
            saw_tool = True
    if saw_tool:
        return ""
    return "\n".join(texts) if texts else None


def last_assistant_text(transcript_path: Path | str) -> str:
    """The text of the transcript's final assistant turn, streamed.

    Holds one physical line plus the last text found; raises ``OSError``
    for an unreadable path (the caller fails open).
    """

    last = ""
    for line in iter_lines(transcript_path, _ASSISTANT_NEEDLE):
        try:
            text = _text_of(json.loads(line))
        except ValueError:
            continue
        if text is not None:
            last = text
    return last


def classify_ending(text: str) -> str | None:
    """``question``, ``offer``, ``recommended`` or ``None`` for a normal ending."""

    stripped = text.rstrip()
    if not stripped or stripped.endswith("```"):
        return None
    tail = stripped[-_TAIL_CHARS:]
    if _RECOMMENDED.search(tail):
        return "recommended"
    last_paragraph = re.split(r"\n\s*\n", tail)[-1]
    if _OFFER.search(last_paragraph):
        return "offer"
    if stripped.rstrip(_TRAILING_MARKUP).endswith("?"):
        return "question"
    return None


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _state_path(state_dir: Path, session_key: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_key)[:120] or "session"
    return state_dir / STATE_DIRNAME / f"{safe}.json"


def _away_active(state_dir: Path, now: datetime) -> bool:
    try:
        raw = (state_dir / STATE_DIRNAME / AWAY_FILENAME).read_text().strip()
        until = datetime.fromisoformat(raw)
    except (OSError, ValueError):
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return until > now


def _reason(kind: str, away: bool) -> str:
    what = {
        "question": "a question",
        "offer": "an offer",
        "recommended": "an unexecuted '(Recommended)' option",
    }[kind]
    text = (
        f"Your turn ended with {what}. Nobody is reading this pane. "
        "Re-evaluate: if a standing ruling, the issue text or the review "
        "contract already answers it, act on that now and continue. If it "
        "genuinely needs the operator, file it with `decision request` "
        "(INFRA-604) instead of asking in the pane. If stopping here is "
        f"correct, end your next message with {CONFIRM_TOKEN} and stop."
    )
    if away:
        text += (
            " The operator is away from the keyboard: do not wait for an "
            "answer; pick the recommended option under the standing "
            "rulings and proceed, or file the decision request."
        )
    return text


def evaluate_stop(
    payload: Mapping[str, object],
    *,
    state_dir: Path,
    session_key: str,
    transcript_path: Path | str | None,
    now: datetime | None = None,
) -> GuardDecision:
    """Decide one Stop event; records the block in the state file.

    ``session_key`` scopes the state file (a child uses session plus
    agent id); ``transcript_path`` is read only when the payload lacks
    ``last_assistant_message``.
    """

    if payload.get("stop_hook_active"):
        return GuardDecision(None)
    try:
        message = payload.get("last_assistant_message")
        if isinstance(message, str):
            text = message
        elif transcript_path:
            text = last_assistant_text(transcript_path)
        else:
            return GuardDecision(None)
        if CONFIRM_TOKEN in text:
            return GuardDecision(None)
        kind = classify_ending(text)
        if kind is None:
            return GuardDecision(None)
        path = _state_path(state_dir, session_key)
        digest = _digest(text)
        try:
            if json.loads(path.read_text()).get("blocked_digest") == digest:
                return GuardDecision(None)
        except (OSError, ValueError, AttributeError):
            pass
        clock = now if now is not None else datetime.now(UTC)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"blocked_digest": digest, "blocked_at": clock.isoformat()})
        )
        return GuardDecision(_reason(kind, _away_active(state_dir, clock)), kind)
    except Exception:
        return GuardDecision(None)

"""The pr-review request grammar: what a Slack mention asks for.

Pure text parsing, ported from the old Harness ``slack.py``. The grammar is
closed. A mention is a request only when it names at least one PR link (or
says ``re-review``); a mention with neither gets the help text; a mention that
only sits inside a quote is ignored. Channel and requester gates belong to the
service, not here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final, Literal

from switchboard.pr_review.github import PrRef, find_pr_links

Mode = Literal["review-thread", "review-emoji", "review-silent"]

EMOJI: Final = {
    "claim": "eyes",
    "posted": "speech_balloon",
    "failed": "warning",
}
#: ``review-emoji`` answers with a reaction instead of a reply.
QUIET_EMOJI: Final = {
    "findings": "speech_balloon",
    "merge-ready": "white_check_mark",
    "needs-human": "raising_hand",
    "duplicate": "repeat",
    "dry_run": "test_tube",
    "failed": "x",
    "refused": "no_entry_sign",
    "help": "question",
}


def help_text(repos: tuple[str, ...] | list[str] = ()) -> str:
    """The reply to a mention without a PR link. The example link names the
    first served repository."""

    repo = repos[0] if repos else "<owner>/<repo>"
    return (
        "Mention me with a PR link to review it, e.g. `@reviewer "
        f"https://github.com/{repo}/pull/123`. "
        "Options: `profile:<id>`, `context: <path>, <path>`, and "
        "`review-emoji` (reactions only) or `review-silent` (nothing); "
        "failures and refusals are still marked and replied to. "
        "Say `re-review` in the thread to review the PR's new head: it reviews "
        "what changed since the last review and re-checks every earlier "
        "finding. `re-review full` reviews the whole PR again."
    )


@dataclass(frozen=True)
class Mention:
    prs: list[PrRef] = field(default_factory=list)
    profile: str | None = None
    context: list[str] = field(default_factory=list)
    #: ``None`` when the message names none (a ``re-review`` then keeps the
    #: thread's mode).
    mode: Mode | None = None
    rereview: bool = False
    #: ``re-review full``: the whole PR, not the delta.
    full: bool = False


@dataclass(frozen=True)
class Help:
    text: str = field(default_factory=help_text)
    #: The mode the message named: a refusal or the help answer follows it.
    mode: Mode | None = None


@dataclass(frozen=True)
class Unparsable:
    reason: str


_QUOTE_LINE = re.compile(r"^\s*(?:&gt;|>)")
_PROFILE = re.compile(r"(?<!\S)profile:\s*([a-z0-9][a-z0-9._-]{0,62})", re.IGNORECASE)
_CONTEXT = re.compile(r"(?<!\S)context:\s*([^\n]+)", re.IGNORECASE)
_REREVIEW = re.compile(r"\bre-?review\b", re.IGNORECASE)
_FULL = re.compile(r"\bre-?review\s+full\b|\bfull\s+(?:re-?)?review\b", re.IGNORECASE)
_NOTIFY = re.compile(r"(?<!\S)review-(thread|emoji|silent)\b", re.IGNORECASE)
_MENTION = r"<@{user}(?:\|[^>]*)?>"


def _unquoted(text: str) -> str:
    return "\n".join(line for line in text.split("\n") if not _QUOTE_LINE.match(line))


def mentions_bot(text: str, bot_user: str) -> bool:
    return bool(re.search(_MENTION.format(user=re.escape(bot_user)), text or ""))


def parse_mention(text: str, *, bot_user: str) -> Mention | Help | Unparsable:
    text = _unquoted(text or "")
    if not mentions_bot(text, bot_user):
        return Unparsable("mention only inside a quote")
    notify = _NOTIFY.search(text)
    profile = _PROFILE.search(text)
    # ``context:`` runs to the end of the line: a mode word is not a path.
    context = _CONTEXT.search(_NOTIFY.sub("", text))
    paths = (
        [
            p.strip().strip("`")
            for p in re.split(r"[,\s]+", context.group(1))
            if p.strip("` ")
        ]
        if context
        else []
    )
    rereview = bool(_REREVIEW.search(text))
    prs = list(find_pr_links(text))
    mode: Mode | None = f"review-{notify.group(1).lower()}" if notify else None  # type: ignore[assignment]
    if not prs and not rereview:
        return Help(mode=mode)
    return Mention(
        prs=prs,
        profile=profile.group(1).lower() if profile else None,
        context=paths[:20],
        mode=mode,
        rereview=rereview,
        full=bool(_FULL.search(text)),
    )

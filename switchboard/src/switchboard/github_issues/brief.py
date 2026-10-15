"""Issue refs, label provenance, hidden-content removal, comment filtering and
brief capture (P2b Task 3).

Pure functions: no I/O, no Core, no client. Everything an issue carries (title,
body, comments, logins) is written by anyone who can touch a possibly public
repo and is untrusted data. It never decides routing and never says who asked
(only the label event's actor does). Text is stored in the brief with hidden
HTML comments removed and caps applied; fence delimiters stay verbatim because
the brief fence neutralises them later.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from switchboard.config import GitHubIssuesSettings, RepoConfig
from switchboard.prwatch.gh_reads import _slug
from switchboard.workflow.intake import Brief, BriefMessage

MAX_TITLE = 200
MAX_REQUEST_TITLE = 1_000
MAX_NAME = 80
CUT_RESERVE = 60
MAX_REF = 2_000
OWN_MARKER = "<!-- switchboard:op "
COLLABORATOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
HIDDEN_NOTE = "(hidden HTML comment removed by Switchboard)"

# Defaults for content hashing, which has no settings in its signature.
_BODY_CAP = GitHubIssuesSettings.model_fields["body_cap_chars"].default
_COMMENT_CAP = GitHubIssuesSettings.model_fields["comment_cap_chars"].default


# Structural views of Task 2's dataclasses (sb/github_issues/models.py).
class _Issue(Protocol):
    @property
    def node_id(self) -> str: ...
    @property
    def slug(self) -> str: ...
    @property
    def number(self) -> int: ...
    @property
    def url(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def body(self) -> str: ...
    @property
    def updated_at(self) -> str: ...


class _Comment(Protocol):
    @property
    def id(self) -> int | str: ...
    @property
    def author(self) -> str: ...
    @property
    def association(self) -> str: ...
    @property
    def body(self) -> str: ...
    @property
    def created_at(self) -> str: ...


class _LabelEvent(Protocol):
    @property
    def label(self) -> str: ...
    @property
    def actor(self) -> str: ...
    @property
    def event(self) -> str: ...
    @property
    def created_at(self) -> str: ...
    @property
    def id(self) -> int | str: ...


# --- refs ----------------------------------------------------------------------

_NUM = r"([1-9][0-9]{0,9})"
_SHORT_RE = re.compile(rf"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)#{_NUM}")
_URL_RE = re.compile(
    rf"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/{_NUM}"
    r"/?(?:[?#]\S*)?"
)


def parse_issue_ref(text: str, repos: Sequence[RepoConfig]) -> tuple[str, int]:
    """`o/r#12`, `alias#12` or `https://github.com/o/r/issues/12` ->
    ("o/r", 12). Anything else raises ValueError."""
    t = text.strip()
    if len(t) > MAX_REF:
        raise ValueError("not a GitHub issue reference")
    m = _URL_RE.fullmatch(t)
    if m:
        return _slug(m.group(1)), int(m.group(2))
    m = _SHORT_RE.fullmatch(t)
    if not m:
        raise ValueError("not a GitHub issue reference")
    head, number = m.group(1), int(m.group(2))
    if "/" in head:
        return _slug(head), number
    for r in repos:
        if r.alias == head:
            if not r.github:
                raise ValueError("that repo has no GitHub slug")
            return _slug(r.github), number
    raise ValueError("unknown repo alias")


# --- text helpers --------------------------------------------------------------


def _one_line(text: str) -> str:
    t = " ".join(text.split())
    t = "".join(ch for ch in t if unicodedata.category(ch) not in ("Cc", "Cf"))
    return " ".join(t.split())


def _short(text: str, n: int) -> str:
    t = _one_line(text)
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _cap(text: str, n: int) -> str:
    if len(text) <= n:
        return text
    note = f"\n… (cut at {n} characters by Switchboard)"
    if n <= len(note):  # P2b Final: never longer than the cap
        return text[:n]
    return text[: n - len(note)] + note


def _login(name: str) -> str:
    """A login Switchboard can suffix: parentheses removed, so nobody can
    call themselves "x (you)"."""
    t = _one_line(name.replace("(", "").replace(")", ""))
    return t[:MAX_NAME].rstrip() or "someone"


def _sha(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def strip_hidden(text: str) -> tuple[str, int]:
    """Remove `<!-- ... -->`; an unclosed `<!--` is cut to the end of the
    text. Returns the text and how many comments were removed."""
    out: list[str] = []
    count = 0
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        count += 1
        end = text.find("-->", start + 4)
        if end < 0:
            break
        pos = end + 3
    return "".join(out), count


# --- provenance ----------------------------------------------------------------


# P2b Task 6: the newest `labeled` event itself (the poller records its id);
# ties on `created_at` go to the higher numeric id.
def _event_order(e: _LabelEvent) -> tuple[str, int, str]:
    i = e.id
    n = i if isinstance(i, int) else int(i) if str(i).isdigit() else -1
    return (e.created_at, n, str(i))


def newest_label_event(
    events: Sequence[_LabelEvent] | None, label: str
) -> _LabelEvent | None:
    """The newest `labeled` event for `label` (casefolded); None when GitHub
    could not tell (events None) or no such event exists."""
    if events is None:
        return None
    want = label.casefold()
    found = [e for e in events if e.event == "labeled" and e.label.casefold() == want]
    return max(found, key=_event_order) if found else None


def label_added_by(events: Sequence[_LabelEvent] | None, label: str) -> str | None:
    """The actor of `newest_label_event`; None when unknown."""
    best = newest_label_event(events, label)
    return best.actor if best else None


# end P2b Task 6


# --- comments ------------------------------------------------------------------


def _select(
    comments: Sequence[_Comment],
    *,
    operator_login: str,
    gh_login: str,
    comments_from: str,
    max_comments: int,
) -> tuple[list[_Comment], int, int]:
    """(kept, filtered by author, cut by the count cap). Switchboard's own
    comments are not comments of the issue and are counted nowhere."""
    own = gh_login.casefold()
    op = operator_login.casefold()
    cand = [
        c for c in comments if not (c.author.casefold() == own and OWN_MARKER in c.body)
    ]
    filtered = 0
    if comments_from == "collaborators":
        trusted = [
            c
            for c in cand
            if c.association in COLLABORATOR_ASSOCIATIONS or c.author.casefold() == op
        ]
        filtered = len(cand) - len(trusted)
        cand = trusted
    kept = cand[max(0, len(cand) - max_comments) :] if max_comments else []
    return kept, filtered, len(cand) - len(kept)


def included_comments(
    comments: Sequence[_Comment],
    *,
    operator_login: str,
    gh_login: str,
    comments_from: str,
    max_comments: int,
) -> tuple[list[_Comment], int]:
    """The comments a brief contains (newest `max_comments`, oldest first) and
    how many were omitted (by author filter or count)."""
    kept, filtered, cut = _select(
        comments,
        operator_login=operator_login,
        gh_login=gh_login,
        comments_from=comments_from,
        max_comments=max_comments,
    )
    return kept, filtered + cut


# --- the brief -----------------------------------------------------------------


def issue_title(issue: _Issue) -> str:
    t = _one_line(issue.title)[:MAX_TITLE].rstrip()
    return t or f"{issue.slug}#{issue.number}"


def _author(c: _Comment, operator_login: str) -> str:
    login = _login(c.author)
    if c.author.casefold() == operator_login.casefold():
        return f"{login} (you)"
    if c.author.endswith("[bot]"):
        return f"{login} (bot)"
    if c.association in COLLABORATOR_ASSOCIATIONS:
        return f"{login} (member)"
    return login


def _body_text(text: str, cap: int) -> tuple[str, int]:
    clean, hidden = strip_hidden(text)
    return _cap(clean, cap), hidden


def capture(
    issue: _Issue,
    comments: Sequence[_Comment],
    *,
    repo: str,
    operator_login: str,
    gh_login: str,
    settings: GitHubIssuesSettings,
    now: datetime,
) -> Brief:
    """The issue as an M4 brief: the body, notes (M4's convention: id "",
    direction "note") for what was removed or omitted, then the kept
    comments, oldest first."""
    kept, filtered, cut = _select(
        comments,
        operator_login=operator_login,
        gh_login=gh_login,
        comments_from=settings.comments_from,
        max_comments=settings.max_comments,
    )
    body, hidden = _body_text(issue.body or "", settings.body_cap_chars)
    texts: list[str] = []
    for c in kept:
        t, h = _body_text(c.body, settings.comment_cap_chars)
        hidden += h
        texts.append(t)
    # Total cap: drop the oldest kept comments until everything fits.
    while kept and len(body) + sum(map(len, texts)) > settings.brief_cap_chars:
        kept, texts, cut = kept[1:], texts[1:], cut + 1

    messages = [
        BriefMessage(
            f"gh_issue_{issue.node_id}"[:80],
            "github_issue_body",
            "github",
            issue.updated_at,
            body,
        )
    ]
    notes: list[str] = []
    if hidden:
        notes.append(HIDDEN_NOTE)
    if filtered:
        s = "" if filtered == 1 else "s"
        notes.append(f"({filtered} comment{s} from non-collaborators omitted)")
    if cut:
        s = "" if cut == 1 else "s"
        notes.append(f"({cut} earlier comment{s} omitted)")
    at = kept[0].created_at if kept else issue.updated_at
    for n in notes:
        messages.append(BriefMessage("", "note", "core", at, n))
    for c, t in zip(kept, texts, strict=True):
        messages.append(
            BriefMessage(
                f"gh_comment_{c.id}",
                "github_comment",
                "github",
                c.created_at,
                t,
                _author(c, operator_login),
            )
        )
    whole = _short(issue.title, MAX_REQUEST_TITLE) or "(no title)"
    return Brief(
        source="github_issue",
        external_ref=issue.node_id,
        title=issue_title(issue),
        request=f"GitHub issue {issue.slug}#{issue.number}: {whole}. {issue.url}",
        transcript=tuple(messages),
        repo=repo,
        captured_at=now.isoformat(timespec="seconds"),
        external_label=f"{issue.slug}#{issue.number}",
    )


# --- changes after capture -----------------------------------------------------


def content_parts(issue: _Issue, comments: Sequence[_Comment]) -> dict[str, str]:
    """Hashes of what a brief contains, by part: title, body, comments (the
    given comments, so the caller passes `included_comments`)."""
    return {
        "title": _sha(_one_line(issue.title)),
        "body": _sha(_body_text(issue.body or "", _BODY_CAP)[0]),
        "comments": _sha(
            [[str(c.id), _body_text(c.body, _COMMENT_CAP)[0]] for c in comments]
        ),
    }


def content_sha256(issue: _Issue, comments: Sequence[_Comment]) -> str:
    return _sha(content_parts(issue, comments))


def diff_parts(old: dict[str, str], new: dict[str, str]) -> list[str]:
    """Which of title, body, comments differ between two `content_parts`."""
    return [k for k in ("title", "body", "comments") if old.get(k) != new.get(k)]

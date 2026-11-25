"""Routing, label provenance, brief capture and change parts (M4L spec §1.2,
§4.3-§4.5, §5.1, §5.3).

Pure functions over `linear.models` objects: no I/O, no Core, no client.
Everything an issue carries (title, description, comments, display names,
project names) is written by anyone in the Linear workspace and is untrusted
data. It never changes routing (the team key and the configured project
decide) and never says who asked (only Linear's history actor ids and the
key's user id do). Text is stored verbatim in the brief; neutralising it for
agents is the brief fence's job (M4L Task 6). The only text cleaned here is
what leaves the brief: the task title (orchestrator, Telegram, GitHub), the
display names Switchboard decorates with "(you)" / "(bot)", and project names
in refusal reasons.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from switchboard.config import RepoConfig
from switchboard.linear.models import Comment, IssueDetail, IssueSummary, Viewer
from switchboard.workflow.intake import Brief, BriefMessage

MAX_TITLE = 200  # the task title (M4 TITLE_LIMIT)
MAX_DESCRIPTION = 20_000
MAX_COMMENT = 4_000
MAX_TOTAL = 30_000  # every transcript text, the omitted marker included
MAX_REQUEST_TITLE = 1_000  # the whole title, kept inside the brief's request
MAX_NAME = 80
CUT_RESERVE = 60  # room kept for the cut note

# 091 Task 7 fix: a team key may start with a digit (1ALL) but holds a letter
_IDENT = r"(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,10}-\d{1,7}"
# end 091 Task 7 fix
IDENT_RE = re.compile(_IDENT)
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
ISSUE_URL_RE = re.compile(
    rf"https://linear\.app/([A-Za-z0-9_-]{{1,64}})/issue/({_IDENT})"
    r"(?:/[^\s/?#]*)?(?:[?#]\S*)?"
)
MAX_REF = 2_000


# --- text helpers --------------------------------------------------------------


def _one_line(text: str) -> str:
    """Whitespace collapsed, control and format characters (escapes, NULs,
    bidi overrides, zero-width) removed."""
    t = " ".join(text.split())
    t = "".join(ch for ch in t if unicodedata.category(ch) not in ("Cc", "Cf"))
    return " ".join(t.split())


def _short(text: str, n: int) -> str:
    t = _one_line(text)
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _cap(text: str, n: int) -> str:
    if len(text) <= n:
        return text
    return text[: n - CUT_RESERVE] + f"\n… (cut at {n} characters by Switchboard)"


def _name(name: str) -> str:
    """A display name Switchboard can suffix: parentheses removed, so nobody
    can call themselves "Mustafa (you)"."""
    t = _one_line(name.replace("(", "").replace(")", ""))
    return t[:MAX_NAME].rstrip() or "someone"


def _sha(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def issue_title(summary: IssueSummary) -> str:
    """The task title: one line, no control characters, at most MAX_TITLE;
    the identifier when nothing is left (M4 refuses an empty title)."""
    t = _one_line(summary.title)[:MAX_TITLE].rstrip()
    return t or summary.identifier


# --- routing -------------------------------------------------------------------


@dataclass(frozen=True)
class Routed:
    repo: str | None
    reason: str | None
    fix: str | None
    # M4L final fixes (4): the reason in Switchboard's words only, for the
    # orchestrator (`reason` may name the issue's project: Linear text).
    agent_reason: str | None = None


def route(issue: IssueSummary, repos: Sequence[RepoConfig]) -> Routed:
    """Spec §1.2: the team key (case-sensitive) and the optional project
    (name casefolded, or id). A project match wins over a team-only repo."""
    key = _short(issue.team_key, 20)
    team = [
        r
        for r in repos
        if r.linear_team is not None and r.linear_team == issue.team_key
    ]
    if not team:
        return Routed(
            None,
            f"team {key} is not mapped to a repo",
            f"set `linear_team: {key}` on a repo in repos.yaml",
        )
    proj = (issue.project_name or "").casefold()
    fits = [
        r
        for r in team
        if r.linear_project is None
        or r.linear_project.casefold() == proj
        or r.linear_project == issue.project_id
    ]
    specific = [r for r in fits if r.linear_project is not None]
    pick = specific or fits
    if len(pick) == 1:
        return Routed(pick[0].alias, None, None)
    if not pick:
        names = ", ".join(sorted(r.alias for r in team))
        shown = _short(issue.project_name, MAX_NAME) if issue.project_name else "(none)"
        return Routed(
            None,
            f"project {shown} matches none of {names}",
            "set or clear `linear_project` on one of them",
            agent_reason="this issue's project is not mapped to a repo",
        )
    names = ", ".join(sorted(r.alias for r in pick))
    return Routed(
        None,
        f"matches repos {names}",
        "set `linear_project` on them to tell them apart",
    )


# 041
def route_named(
    issue: IssueSummary, repos: Sequence[RepoConfig], repo: str | None
) -> Routed:
    """`route`, unless the operator's wake names the repo (`repo`, an alias):
    then that repo, whatever the team maps to. An alias that is not
    registered is refused with the add_repo fix. The poller never names one."""
    if repo is None:
        return route(issue, repos)
    if any(r.alias == repo for r in repos):
        return Routed(repo, None, None)
    why = f"repo {_short(repo, 60)} is not registered"
    return Routed(
        None, why, "call add_repo with its GitHub URL first", agent_reason=why
    )


# end 041


# --- label provenance ----------------------------------------------------------


def label_added_by_me(
    detail: IssueDetail, *, viewer_id: str, label: str
) -> bool | None:
    """Spec §5.1: did the key's user add the label most recently? None when
    Linear cannot tell (no actor, the add is older than the history read, no
    creator): the caller fails closed to needs_confirmation.

    M4L wave-1 fixes (I2): the label is matched by name and anyone in the
    workspace can rename a label, so an add (or a creation) by me only counts
    when the label has not changed since: a label I added as "bug" and
    someone renamed to "switchboard" afterwards is None, as is an unknown
    change or creation time."""
    found = next(
        (lb for lb in detail.summary.labels if lb.name.casefold() == label.casefold()),
        None,
    )
    if found is None:
        return False

    def unchanged_since(at: str | None) -> bool | None:
        ok = found.updated_at is not None and at is not None and found.updated_at <= at
        return True if ok else None

    for entry in reversed(detail.history):  # newest first
        if found.id in entry.added_label_ids:
            if not entry.actor_id:
                return None
            if entry.actor_id != viewer_id:
                return False
            return unchanged_since(entry.created_at)
    if detail.history_complete:  # no add in the history: set at creation
        if not detail.creator_id:
            return None
        if detail.creator_id != viewer_id:
            return False
        return unchanged_since(detail.created_at)
    return None


# --- the brief -----------------------------------------------------------------


def _marker(omitted: int) -> str:
    s = "" if omitted == 1 else "s"
    return f"({omitted} earlier comment{s} omitted)"


def included_comments(
    detail: IssueDetail, *, own_ids: Collection[str], max_comments: int
) -> tuple[list[Comment], int]:
    """Spec §4.4: the comments a brief contains, oldest first, and how many
    earlier ones were cut. Switchboard's own (`own_ids`) and empty ones are
    not comments of the issue and are not counted as omitted. The newest
    `max_comments` are kept, then the oldest kept are dropped until every
    text (the capped description and the omitted marker included) fits
    MAX_TOTAL."""
    candidates = [c for c in detail.comments if c.id not in own_ids and c.body.strip()]
    kept = candidates[max(0, len(candidates) - max_comments) :] if max_comments else []
    omitted = len(candidates) - len(kept)
    desc = len(_cap(detail.description, MAX_DESCRIPTION))
    sizes = [len(_cap(c.body, MAX_COMMENT)) for c in kept]
    while (
        kept
        and desc + sum(sizes) + (len(_marker(omitted)) if omitted else 0) > MAX_TOTAL
    ):
        kept.pop(0)
        sizes.pop(0)
        omitted += 1
    return kept, omitted


def _author(c: Comment, viewer_id: str) -> str:
    if c.bot:
        return f"{_name(c.user_name)} (bot)"
    if c.user_id is not None and c.user_id == viewer_id:
        return f"{_name(c.user_name)} (you)"
    return _name(c.user_name)


def _short_id(prefix: str, uuid: str) -> str:
    return prefix + uuid.replace("-", "")[:12]


def capture(
    detail: IssueDetail,
    *,
    repo: str,
    viewer: Viewer,
    own_ids: Collection[str],
    max_comments: int,
    now: datetime,
) -> Brief:
    """The issue as an M4 brief (spec §4.3): the description, the omitted
    marker (M4's convention: id "", direction "note") when comments were cut,
    then the kept comments. `title` is the task title (`issue_title`); the
    whole title is in `request`, which Switchboard writes."""
    s = detail.summary
    comments, omitted = included_comments(
        detail, own_ids=own_ids, max_comments=max_comments
    )
    by = f"{_name(viewer.name)} (you)" if detail.creator_id == viewer.id else None
    messages = [
        BriefMessage(
            _short_id("li_", s.id),
            "linear_description",
            "linear",
            s.updated_at,
            _cap(detail.description, MAX_DESCRIPTION),
            by,
        )
    ]
    if omitted:
        at = comments[0].created_at if comments else s.updated_at
        messages.append(BriefMessage("", "note", "core", at, _marker(omitted)))
    for c in comments:
        messages.append(
            BriefMessage(
                _short_id("lc_", c.id),
                "linear_comment",
                "linear",
                c.created_at,
                _cap(c.body, MAX_COMMENT),
                _author(c, viewer.id),
            )
        )
    team = _short(s.team_key, 20)
    project = f", project {_short(s.project_name, MAX_NAME)}" if s.project_name else ""
    whole = _short(s.title, MAX_REQUEST_TITLE) or "(no title)"
    request = f"Linear issue {s.identifier} (team {team}{project}): {whole}. {s.url}"
    return Brief(
        source="linear",
        external_ref=s.id,
        title=issue_title(s),
        request=request,
        transcript=tuple(messages),
        repo=repo,
        captured_at=now.isoformat(timespec="seconds"),
        external_label=s.identifier,
    )


# --- changes after capture -----------------------------------------------------


def content_parts(
    detail: IssueDetail, *, own_ids: Collection[str], max_comments: int
) -> dict:
    """Spec §4.5: hashes of exactly what a brief contains (the title, the
    capped description, the kept comments' texts), by part. Not
    `updatedAt`, authors, Switchboard's own comments or omitted ones.
    `comment_sha256` maps each kept comment id to its text hash (edits)."""
    comments, _ = included_comments(detail, own_ids=own_ids, max_comments=max_comments)
    title = _one_line(detail.summary.title)
    desc = _cap(detail.description, MAX_DESCRIPTION)
    texts = {c.id: _sha(_cap(c.body, MAX_COMMENT)) for c in comments}
    ids = [c.id for c in comments]
    return {
        "sha256": _sha(
            {
                "title": title,
                "description": desc,
                "comments": [[i, texts[i]] for i in ids],
            }
        ),
        "title": _sha(title),
        "description": _sha(desc),
        "comments": ids,
        "comment_sha256": texts,
    }


def diff_parts(old: dict, new: dict) -> list[str]:
    """What changed between two `content_parts`: ["title", "description",
    "comments: +2 -1, 1 edited"]; empty when nothing did."""
    out = [k for k in ("title", "description") if old.get(k) != new.get(k)]
    before, after = list(old.get("comments", [])), list(new.get("comments", []))
    added = len([i for i in after if i not in before])
    removed = len([i for i in before if i not in after])
    old_sha, new_sha = old.get("comment_sha256", {}), new.get("comment_sha256", {})
    edited = len(
        [
            i
            for i in after
            if i in before and i in old_sha and old_sha[i] != new_sha.get(i)
        ]
    )
    counts = " ".join(
        t for t in (f"+{added}" if added else "", f"-{removed}" if removed else "") if t
    )
    if edited:
        counts = f"{counts}, {edited} edited" if counts else f"{edited} edited"
    if counts:
        out.append(f"comments: {counts}")
    if not out and old.get("sha256") != new.get("sha256"):
        out.append("content")
    return out


# --- manual pick ---------------------------------------------------------------


def parse_issue_ref(text: str, *, org_url_key: str) -> str:
    """Spec §5.3: an identifier, a UUID (lowercased) or an issue URL in the
    key's workspace (its identifier). Raises ValueError with the reason."""
    t = text.strip()
    if len(t) <= MAX_REF:
        if IDENT_RE.fullmatch(t):
            return t
        if UUID_RE.fullmatch(t):
            return t.lower()
        m = ISSUE_URL_RE.fullmatch(t)
        if m:
            org, ident = m.group(1), m.group(2)
            if org.lower() != org_url_key.lower():
                raise ValueError(f"that issue is in workspace {org}, not {org_url_key}")
            return ident
    raise ValueError("not a Linear issue id, identifier or URL")

"""Stage 6: the chronology-aware closure audit.

Are earlier review objections on this PR actually closed? Ported from
reviewer-agent ``src/agent/closure.ts`` (dcd38b2), with one change for
Harness: reviews post under the operator's own GitHub login, so a comment
carrying the Harness review marker is actor type ``agent``. Like ``bot`` it
is never blocking -- otherwise a re-review would read the agent's own
earlier findings as a human's open objections -- and neither is listed in
the closure finding: thread state is not evidence about the code.

Closed only by evidence, never by keywords: a fix claim counts only when it
cites a commit reachable from the reviewed head, a merge stop clears only by
a later withdrawal or clean approval from the same person, and a failed
fetch is "closure audit unavailable", never "nothing open".
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

from switchboard.pr_review.findings import Finding
from switchboard.pr_review.markers import is_agent_body

ActorType = Literal["human", "bot", "author", "agent"]
ClosureStatus = Literal["open", "claimed-fixed-unverified", "deferred", "closed"]

_F = re.IGNORECASE | re.ASCII

_CRITICAL = re.compile(r"🔴|\bcritical\b|\bblocker\b|\[P[01]\]", _F)
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b", _F)
_FIXED = re.compile(r"\b(fixed|resolved|addressed|corrected|repaired)\b", _F)
_BROKEN = re.compile(
    r"\bstill\s+(?:\w+\s+){0,2}(?:broken|fail\w*|repro\w*)"
    r"|\bnot\s+(?:yet\s+)?(?:fixed|resolved|addressed|corrected|repaired)"
    r"|\bisn['\u2019]?t\s+(?:yet\s+)?fixed|\bregress\w*",
    _F,
)
_UNCERTAIN = re.compile(
    r"\b(will|would|could|should|might|may|cannot|if|unless|once|pending|after|until)\b"
    r"|\bnot\b|\b(?:isn|wasn|hasn|haven|don|doesn|didn|can|won)['\u2019]?t\b|\?",
    _F,
)
_DEFERRAL = re.compile(r"\b(?:defer\w*|follow[- ]?up)\b", _F)
# 091 Task 7 fix 2: a team key may start with a digit (1ALL) but holds a letter
_TICKET = re.compile(r"\b(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,10}-\d+\b", re.ASCII)
# end 091 Task 7 fix 2
# A GitHub @handle, not the domain half of an email address.
_OWNER = re.compile(r"(?<![\w.+-])@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?![\w-]|\.\w)", _F)
# "before merging main into this branch" is advice about updating the branch,
# not a stop on the PR: a broadcast heads-up says it to every open PR. Merging
# this PR ("this", "it", "the PR", or straight "into main") still stops.
_STOP = re.compile(
    r"\b(?:do not merge|don['\u2019]?t merge|not (?:ok|okay|safe|ready) to merge|"
    r"before merg(?:e|ing)"
    r"(?!\s+(?!(?:this|it|the\s+pr)\b)(?:[^\s.!?]+\s+){1,3}?into\b))\b",
    _F,
)
_WITHDRAW = re.compile(
    r"\b(?:(?:ok|okay) to merge|(?:I|we)\s+(?:hereby\s+)?withdraw|go "
    r"ahead|unblocked)\b",
    _F,
)
_APPROVAL_WORD = r"(?:approv\w*|lgtm|looks good(?: to me)?|ship\s*it|👍|:\+1:)"
_CONDITION_WORD = (
    r"(?:after|once|pending|when|until|unless|provided|assuming|as long as|"
    r"conditional\w*|on condition)"
)
_IN_SENTENCE = r"(?:\b(?:e\.g|i\.e|etc|vs|cf)\.|[^.!?\n]|[.!?](?=[^\s.!?]))"
_SENTENCE_START = r"(?:^|[.!?](?=\s)|\n)\s*"
_STRONG_OPENER = (
    r"(?:pending|conditional on|only merge (?:after|once|when)|"
    r"merge (?:after|once|when)|do not merge (?:until|before)|blocked on)\b"
)
_CONDITIONAL = re.compile(
    "|".join(
        (
            rf"(?<![\w-]){_APPROVAL_WORD}{_IN_SENTENCE}{{0,80}}?\b{_CONDITION_WORD}\b",
            r"\b(?:after|once|pending|until|provided|assuming|as long as)\b"
            rf"{_IN_SENTENCE}{{0,80}}?(?<![\w-]){_APPROVAL_WORD}",
            rf"{_SENTENCE_START}{_STRONG_OPENER}",
            r"\bconditional(?:ly)?\s+approv\w*",
            r"\bwith (?:the )?(?:fixes|findings|changes (?:above|requested))\b",
        )
    ),
    _F,
)
_NEGATED = re.compile(r"\b(?:not|no|never|nope)\b|n['\u2019]t\b|\?", _F)
_WITHDRAW_STATEMENT = re.compile(
    r"\b((?:I|we)\s+(?:hereby\s+)?withdraw\s+(?:(?:my|our|the)\s+)?)"
    r"['\"\u201c]?(?:do not merge|don['\u2019]?t merge)['\"\u201d]?"
    r"\s+(?:request|objection|stop)\b",
    _F,
)
_DECISIVE: Final = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$")
MAX_LISTED: Final = 20


class ClosureInputError(ValueError):
    """The fetched review history is malformed; the audit is unavailable."""


@dataclass(frozen=True)
class PrComment:
    author: str
    actor_type: ActorType
    body: str
    #: GitHub createdAt (comments) or submittedAt (reviews), in UTC.
    at: str


@dataclass(frozen=True)
class ClosureReview(PrComment):
    state: str = "COMMENTED"


@dataclass(frozen=True)
class ReviewThread:
    path: str | None
    line: int | None
    is_resolved: bool
    is_outdated: bool
    comments: tuple[PrComment, ...]


@dataclass(frozen=True)
class ClosureInputs:
    threads: tuple[ReviewThread, ...]
    comments: tuple[PrComment, ...]
    reviews: tuple[ClosureReview, ...]
    truncated: bool


@dataclass
class ClosureItem:
    kind: Literal["thread", "changes-requested", "conditional-approval", "merge-stop"]
    author: str
    excerpt: str
    status: ClosureStatus
    blocking_reason: str | None
    path: str | None = None
    line: int | None = None
    outdated: bool = False
    actor_type: ActorType = "human"
    reply: str | None = None
    fix_sha: str | None = None


@dataclass
class ClosureAudit:
    items: list[ClosureItem] = field(default_factory=list)
    open_threads: list[ClosureItem] = field(default_factory=list)
    deferred_threads: list[ClosureItem] = field(default_factory=list)
    bot_threads: list[ClosureItem] = field(default_factory=list)
    agent_threads: list[ClosureItem] = field(default_factory=list)
    changes_requested: list[str] = field(default_factory=list)
    conditional_approvals: list[ClosureItem] = field(default_factory=list)
    do_not_merge: list[ClosureItem] = field(default_factory=list)
    not_verified: list[str] = field(default_factory=list)
    truncated: bool = False


def timestamp(at: str) -> float:
    """Epoch seconds of a GitHub UTC timestamp; rejects anything else,
    including normalized impossible dates (Feb 30)."""

    if not isinstance(at, str) or not _TIMESTAMP.match(at):
        raise ClosureInputError("invalid closure timestamp")
    try:
        parsed = datetime.strptime(at[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        raise ClosureInputError("invalid closure timestamp") from None
    fraction = at[19:-1]
    return parsed.timestamp() + (float(fraction) if fraction else 0.0)


def _same(a: str, b: str) -> bool:
    return a.lower() == b.lower()


def _independent(comment: PrComment, author: str) -> bool:
    return comment.actor_type == "human" and not _same(comment.author, author)


def _conditional(body: str) -> bool:
    return bool(_CONDITIONAL.search(body) or _STOP.search(body))


def _valid_deferral(body: str) -> bool:
    return bool(
        _DEFERRAL.search(body)
        and _TICKET.search(body)
        and _OWNER.search(body)
        and not _UNCERTAIN.search(body)
    )


def _clean_approval(review: PrComment) -> bool:
    return (
        isinstance(review, ClosureReview)
        and review.state == "APPROVED"
        and not _conditional(review.body)
        and not _UNCERTAIN.search(review.body)
    )


def _withdrawal(body: str) -> bool:
    # An explicit withdrawal can name the old stop without restating it.
    statement = _WITHDRAW_STATEMENT.sub(r"\1merge stop", body)
    return bool(
        _WITHDRAW.search(statement)
        and not _UNCERTAIN.search(statement)
        and not _conditional(statement)
    )


def _excerpt(body: str) -> str:
    first = next(
        (line.strip() for line in body.strip().split("\n") if line.strip()), ""
    )
    return first if len(first) <= 200 else first[:199] + "…"


def _location(item: ClosureItem) -> str:
    return f"{item.path or 'PR'}{f':{item.line}' if item.line else ''}"


def closure_audit(
    inputs: ClosureInputs, *, author: str, is_reachable: Callable[[str], bool]
) -> ClosureAudit:
    """``is_reachable`` must test reachability from the reviewed head, not
    mere object existence; its errors propagate (the audit is then
    unavailable)."""

    every = [
        *inputs.comments,
        *inputs.reviews,
        *(comment for thread in inputs.threads for comment in thread.comments),
    ]
    for comment in every:
        timestamp(comment.at)
    result = ClosureAudit(truncated=inputs.truncated)
    reachable: dict[str, bool] = {}

    def check_sha(sha: str) -> bool:
        if sha not in reachable:
            reachable[sha] = is_reachable(sha)
        return reachable[sha]

    def by_pr_author(comment: PrComment) -> bool:
        return comment.actor_type == "author" or _same(comment.author, author)

    for thread in inputs.threads:
        if not thread.comments:
            raise ClosureInputError("closure thread is missing its opening comment")
        comments = sorted(thread.comments, key=lambda c: timestamp(c.at))
        opener = comments[0]
        item = ClosureItem(
            kind="thread",
            author=opener.author,
            actor_type=opener.actor_type,
            excerpt=_excerpt(opener.body),
            path=thread.path,
            line=thread.line,
            outdated=thread.is_outdated,
            status="closed" if thread.is_resolved else "open",
            blocking_reason=None,
        )
        human = _independent(opener, author)
        # A critical human objection cannot be deferred away by the PR
        # author alone.
        critical = human and bool(_CRITICAL.search(opener.body))
        if not thread.is_resolved:
            last_opener_at = max(
                timestamp(c.at) for c in comments if _same(c.author, opener.author)
            )
            for comment in comments:
                if (
                    _same(comment.author, opener.author)
                    or comment.actor_type in ("bot", "agent")
                    or timestamp(comment.at) <= last_opener_at
                ):
                    continue
                if _BROKEN.search(comment.body):
                    item.status, item.reply, item.fix_sha = "open", None, None
                    continue
                if _valid_deferral(comment.body):
                    if critical and by_pr_author(comment):
                        continue
                    item.status = "deferred"
                    item.reply = _excerpt(comment.body)
                    item.fix_sha = None
                elif _FIXED.search(comment.body) and not _UNCERTAIN.search(
                    comment.body
                ):
                    for match in _SHA.finditer(comment.body):
                        sha = match.group(0).lower()
                        if check_sha(sha):
                            item.status = "claimed-fixed-unverified"
                            item.reply = _excerpt(comment.body)
                            item.fix_sha = sha
                            break
            # The author's deferral of a critical objection stands once the
            # objector acknowledges it without pushing back, and nothing
            # reopened it at or after that acknowledgement.
            if critical and item.status == "open":
                deferrals = [
                    c
                    for c in comments
                    if by_pr_author(c)
                    and not _same(c.author, opener.author)
                    and timestamp(c.at) > timestamp(opener.at)
                    and _valid_deferral(c.body)
                ]
                deferral = deferrals[-1] if deferrals else None
                acks = (
                    [
                        c
                        for c in comments
                        if _same(c.author, opener.author)
                        and timestamp(c.at) > timestamp(deferral.at)
                    ]
                    if deferral
                    else []
                )
                ack = acks[-1] if acks else None
                reopened = ack is not None and any(
                    c is not ack
                    and c.actor_type not in ("bot", "agent")
                    and timestamp(c.at) >= timestamp(ack.at)
                    and _BROKEN.search(c.body)
                    for c in comments
                )
                if (
                    deferral is not None
                    and ack is not None
                    and not reopened
                    and not _BROKEN.search(ack.body)
                    and not _NEGATED.search(ack.body)
                ):
                    item.status = "deferred"
                    item.reply = _excerpt(deferral.body)
                    item.fix_sha = None
        if (
            human
            and item.status in ("open", "claimed-fixed-unverified")
            and _CRITICAL.search(opener.body)
        ):
            item.blocking_reason = "Unresolved critical human review thread"
        result.items.append(item)
        if item.status == "closed":
            continue
        if opener.actor_type == "bot":
            result.bot_threads.append(item)
        elif opener.actor_type == "agent":
            result.agent_threads.append(item)
        elif human and item.status == "deferred":
            result.deferred_threads.append(item)
        elif human:
            result.open_threads.append(item)
        if item.status == "claimed-fixed-unverified":
            result.not_verified.append(
                f"Thread by @{item.author} at {_location(item)}: claimed fixed in "
                f"{item.fix_sha}; reachable from head, but the fix has not been "
                "verified and the thread remains unresolved."
            )

    reviews = [r for r in inputs.reviews if _independent(r, author)]

    def rank(review: ClosureReview) -> int:
        if review.state == "CHANGES_REQUESTED":
            return 2
        return 1 if review.state == "APPROVED" and _conditional(review.body) else 0

    latest: dict[str, ClosureReview] = {}
    for review in reviews:
        if review.state not in _DECISIVE:
            continue
        key = review.author.lower()
        old = latest.get(key)
        # Ties cannot prove a later clearance: prefer the blocking verdict.
        if (
            old is None
            or timestamp(review.at) > timestamp(old.at)
            or (timestamp(review.at) == timestamp(old.at) and rank(review) > rank(old))
        ):
            latest[key] = review
    for review in latest.values():
        if review.state == "CHANGES_REQUESTED":
            result.changes_requested.append(review.author)
            result.items.append(
                ClosureItem(
                    kind="changes-requested",
                    author=review.author,
                    excerpt=_excerpt(review.body),
                    status="open",
                    blocking_reason="Standing changes requested",
                )
            )
        elif review.state == "APPROVED" and _conditional(review.body):
            item = ClosureItem(
                kind="conditional-approval",
                author=review.author,
                excerpt=_excerpt(review.body),
                status="open",
                blocking_reason="Conditional approval has not been verified",
            )
            result.conditional_approvals.append(item)
            result.items.append(item)

    # Merge stops (and withdrawals) come from reviews, PR comments and inline
    # comments. A stop inside an inline thread also clears when that thread
    # is resolved on GitHub.
    events: list[tuple[PrComment, bool]] = [
        *((review, False) for review in reviews),
        *((c, False) for c in inputs.comments if _independent(c, author)),
        *(
            (c, thread.is_resolved)
            for thread in inputs.threads
            for c in thread.comments
            if _independent(c, author)
        ),
    ]
    stops: dict[str, PrComment] = {}
    for event, resolved_thread in events:
        if not _STOP.search(event.body) or _withdrawal(event.body) or resolved_thread:
            continue
        key = event.author.lower()
        old = stops.get(key)
        if old is None or timestamp(event.at) > timestamp(old.at):
            stops[key] = event
    for stop in stops.values():
        cleared = any(
            _same(event.author, stop.author)
            and timestamp(event.at) > timestamp(stop.at)
            and (
                (isinstance(event, ClosureReview) and _clean_approval(event))
                or (
                    getattr(event, "state", None) != "CHANGES_REQUESTED"
                    and _withdrawal(event.body)
                )
            )
            for event, _resolved in events
        )
        if not cleared:
            item = ClosureItem(
                kind="merge-stop",
                author=stop.author,
                excerpt=_excerpt(stop.body),
                status="open",
                blocking_reason="Standing merge stop",
            )
            result.do_not_merge.append(item)
            result.items.append(item)
    if inputs.truncated:
        result.not_verified.append(
            "Closure inputs truncated; some review threads, replies, PR comments "
            "or reviews were not checked."
        )
    return result


def closure_findings(audit: ClosureAudit) -> tuple[Finding, ...]:
    lines: list[str] = []
    for user in audit.changes_requested:
        lines.append(
            f"- @{user}'s latest decisive verdict is **changes requested**. "
            f"Only @{user} can clear it."
        )
    for item in audit.conditional_approvals:
        lines.append(
            f'- @{item.author} approved conditionally: "{item.excerpt}". '
            "Each condition must be verified at head."
        )
    for item in audit.do_not_merge:
        lines.append(f'- @{item.author} asked not to merge yet: "{item.excerpt}"')

    def section(label: str, threads: list[ClosureItem]) -> None:
        if not threads:
            return
        lines.extend(("", f"**{label}**"))
        for thread in threads[:MAX_LISTED]:
            reply = f': "{thread.reply}"' if thread.reply else ""
            outdated = " (outdated)" if thread.outdated else ""
            lines.append(
                f"- @{thread.author} at `{_location(thread)}`{outdated}: "
                f'"{thread.excerpt}" — {thread.status}{reply}'
            )
        if len(threads) > MAX_LISTED:
            lines.append(f"- …and {len(threads) - MAX_LISTED} more.")

    section("Open human threads", audit.open_threads)
    section("Deferred human threads (non-blocking)", audit.deferred_threads)
    # Bot and agent threads are audited but never listed. An unresolved bot
    # thread says nothing about the code: the author may have declined it,
    # or the bot itself approved later. The agent's own earlier findings
    # are re-checked against the code by an incremental re-review
    # (:mod:`switchboard.pr_review.rereview`), not read from thread state.
    if audit.truncated:
        lines.append("- Closure inputs truncated; some items were not checked.")
    if not lines:
        return ()
    blocking = any(item.blocking_reason is not None for item in audit.items)
    return (
        Finding(
            id="C1",
            severity="blocking" if blocking else "non-blocking",
            category="closure",
            title="Earlier review findings are not closed",
            body="\n".join(lines).strip("\n"),
            path=None,
            line=None,
            evidence=(
                "GitHub review threads, PR comments and review states at the time "
                "of this review",
            ),
            fix=(
                "Verify claimed fixes at head and resolve their GitHub threads, or "
                "explicitly defer with a ticket and @owner. Obtain later same-author "
                "clearance for standing merge stops and change requests."
            ),
        ),
    )


# -- the GitHub read ---------------------------------------------------------

CLOSURE_QUERY: Final = (
    "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,"
    "name:$repo){pullRequest(number:$number){author{login __typename} "
    "reviewThreads(first:100){pageInfo{hasNextPage} nodes{path line isResolved "
    "isOutdated comments(first:50){pageInfo{hasNextPage} nodes{author{login "
    "__typename} body createdAt}}}} comments(first:100){pageInfo{hasNextPage} "
    "nodes{author{login __typename} body createdAt}} reviews(first:100){pageInfo"
    "{hasNextPage} nodes{author{login __typename} state body submittedAt}}}}}"
)


def _record(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ClosureInputError(f"GitHub closure inputs missing or invalid {name}")
    return value


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ClosureInputError(f"GitHub closure inputs missing or invalid {name}")
    return value


def _author(value: Any, name: str) -> tuple[str, bool]:
    # GitHub returns null for deleted accounts; missing fields are different.
    if value is None:
        return "ghost", False
    author = _record(value, name)
    login = _string(author.get("login"), f"{name}.login")
    kind = _string(author.get("__typename"), f"{name}.__typename")
    if not login or not kind:
        raise ClosureInputError(f"GitHub closure inputs missing or invalid {name}")
    return login, kind == "Bot" or login.lower().endswith("[bot]")


def parse_closure_inputs(data: Any) -> ClosureInputs:
    """The GraphQL ``data`` of :data:`CLOSURE_QUERY` -> :class:`ClosureInputs`.

    Pagination beyond the first page is reported as ``truncated``, never
    silently dropped."""

    pull = _record(
        _record(_record(data, "data").get("repository"), "repository").get(
            "pullRequest"
        ),
        "pullRequest",
    )
    pr_author, _bot = _author(pull.get("author"), "pullRequest.author")
    truncated = False

    def nodes(value: Any, name: str) -> list[dict[str, Any]]:
        nonlocal truncated
        connection = _record(value, name)
        page = _record(connection.get("pageInfo"), f"{name}.pageInfo")
        if not isinstance(page.get("hasNextPage"), bool):
            raise ClosureInputError(f"GitHub closure inputs missing or invalid {name}")
        truncated = truncated or page["hasNextPage"]
        items = connection.get("nodes")
        if not isinstance(items, list):
            raise ClosureInputError(
                f"GitHub closure inputs missing or invalid {name}.nodes"
            )
        return [_record(item, f"{name}.node") for item in items]

    def comment(node: dict[str, Any], time_field: str) -> PrComment:
        login, bot = _author(node.get("author"), "comment.author")
        at = _string(node.get(time_field), time_field)
        timestamp(at)
        body = _string(node.get("body"), "body")
        actor: ActorType
        if is_agent_body(body):
            actor = "agent"
        elif bot:
            actor = "bot"
        elif pr_author != "ghost" and _same(login, pr_author):
            actor = "author"
        else:
            actor = "human"
        return PrComment(author=login, actor_type=actor, body=body, at=at)

    threads: list[ReviewThread] = []
    for node in nodes(pull.get("reviewThreads"), "reviewThreads"):
        path, line = node.get("path"), node.get("line")
        if path is not None and not isinstance(path, str):
            raise ClosureInputError(
                "GitHub closure inputs missing or invalid thread.path"
            )
        if line is not None and (not isinstance(line, int) or isinstance(line, bool)):
            raise ClosureInputError(
                "GitHub closure inputs missing or invalid thread.line"
            )
        if not isinstance(node.get("isResolved"), bool) or not isinstance(
            node.get("isOutdated"), bool
        ):
            raise ClosureInputError(
                "GitHub closure inputs missing thread resolution flags"
            )
        comments = tuple(
            comment(c, "createdAt")
            for c in nodes(node.get("comments"), "thread.comments")
        )
        if not comments:
            raise ClosureInputError(
                "GitHub closure inputs missing thread opening comment"
            )
        threads.append(
            ReviewThread(path, line, node["isResolved"], node["isOutdated"], comments)
        )
    comments = tuple(
        comment(c, "createdAt") for c in nodes(pull.get("comments"), "comments")
    )
    reviews: list[ClosureReview] = []
    for node in nodes(pull.get("reviews"), "reviews"):
        base = comment(node, "submittedAt")
        reviews.append(
            ClosureReview(
                author=base.author,
                actor_type=base.actor_type,
                body=base.body,
                at=base.at,
                state=_string(node.get("state"), "review.state"),
            )
        )
    return ClosureInputs(tuple(threads), comments, tuple(reviews), truncated)

"""The pull request title and body (M4 Task 6, spec 8.7). Pure: no IO.

Everything that came from an agent (plan summary, verdict summary, notes,
review packets) or from a worker-written commit (subjects, paths) is treated as
untrusted and goes through `neutralise` before it reaches GitHub: control and
bidi characters are dropped, `&`, `<` and `>` are escaped so no raw HTML
renders, `@mentions` and `#123` references get a zero-width joiner so nobody is
pinged and no issue is cross-linked, `github.com/` links are broken the same
way (a full issue URL cross-links too), and each field is capped. Single-line
fields additionally lose their newlines, so a path or subject cannot forge a
heading or list item. The whole body stays within `MAX_BODY`, and the identity
block is never the part that is cut.

M4 security review: agent text must never render as Markdown. Multi-line agent
text (plan and verdict summaries) goes inside a fenced code block whose fence
is longer than any backtick run in it (`_fenced`), so nothing in it (an image,
a spoofed link, a forged heading, table or quote, an unclosed fence) renders
or swallows the sections after it. Single-line agent fields additionally
backslash-escape the CommonMark punctuation that starts inline syntax
(`_line`). LRM/RLM/ALM marks are dropped and `GH-123` loses its link. A body
cut to fit `MAX_BODY` is cut at a line and any fence it leaves open is closed.
Only text Switchboard writes renders as Markdown.
"""

import html
import re
from dataclasses import dataclass, field
from typing import Any, Literal

MAX_BODY = 60_000
FIELD_CAPS = {"summary": 4000, "subject": 200, "note": 1000, "packet": 1000}

ZWJ = "\u200d"
ELLIPSIS = "\u2026"
MINUS = "\u2212"
DASH = "\u2014"

MAX_SUBJECTS = 50
MAX_FILES = 30
MAX_CHECKS = 50
MAX_NOTES = 20
MAX_PACKETS = 30  # the not-approved block (first) always fits whole
MAX_FAILED = 30
MAX_CONFIG_PATHS = 30
MAX_IDENTITY = 20
PATH_CAP = 300
ARGV_CAP = 300
NAME_CAP = 100

# C0 controls except \t and \n (\r goes too), DEL, C1 controls, and the
# bidirectional overrides/isolates that can make text read differently.
# M4 security review: also LRM, RLM and the Arabic letter mark.
_CONTROL = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]"
)
_GH_REF = re.compile(r"(?i)\b(gh)(-[0-9])")
# CommonMark punctuation that starts inline syntax or raw HTML (and `$` for
# GitHub math); `.`, `:`, `(`, `)`, `-` stay readable: they only matter at a
# line start (single-line fields never start a line) or after an escaped `]`.
_INLINE = re.compile(r"([\\`*_\[\]<>!|~&#$])")
_BACKTICKS = re.compile(r"`+")
_MENTION = re.compile(r"@(?=[A-Za-z0-9-])")
_ISSUE = re.compile(r"#(?=[0-9])")
_GH_LINK = re.compile(r"(?i)(github)(\.com/)")
_TRUNCATED = "\n\n_(body truncated by Switchboard)_\n\n"
# M4L wave-1 fixes (7a): Linear's GitHub integration links (and, after a
# magic word, closes) every issue a PR names: an identifier (`ENG-123`) or a
# linear.app URL. Broken like `GH-123` and `github.com/`.
# M4L final fixes (7, 12): only in a Linear delivery's body (`linear_keys`
# set), only for the configured team keys (case-sensitive, so "UTF-8" or
# "python-3.12" stay as written) and `linear.app/`, and only in the title and
# single-line agent fields: never inside a code span or a fence, never in
# repo- or Switchboard-written text (validation commands, the identity
# block). A body without `linear_keys` is byte-identical to M4's.
# M4L fence refs: Linear's integration may scan code blocks too, so a Linear
# delivery's agent-written fences (plan and verdict summaries) and code spans
# (changed and packet paths) break configured keys and `linear.app/` as well.
# Repo-configured validation commands and the identity block stay as written.
_LINEAR_LINK = re.compile(r"(?i)(linear)(\.app/)")


def _linear_ref(keys: tuple[str, ...]) -> re.Pattern[str]:
    alts = "|".join(re.escape(k) for k in sorted(set(keys), key=len, reverse=True))
    return re.compile(rf"\b({alts})(-[0-9])")


# end M4L wave-1 fixes (7a)


@dataclass(frozen=True)
class Check:
    name: str
    argv: list[str]
    status: str
    required: bool
    duration_ms: int | None
    exit_code: int | None
    timed_out: bool


@dataclass(frozen=True)
class OpenPacket:
    severity: str
    file: str | None
    line_start: int | None
    line_end: int | None
    summary_plain: str


@dataclass(frozen=True)
class NotApproved:
    cycles: int
    review_round: int | None
    reviewed_sha: str | None
    packets: list[OpenPacket]
    failed_checks: list[str]
    # The agent-configuration paths the operator explicitly allowed for this
    # draft (plan review I6).
    agent_config_paths: list[str] = field(default_factory=list)
    # M4 final product: where the unresolved items came from (the
    # correction source: review, validation, agent_config).
    source: str = "review"
    # M4R Task 12: the task's budget cap that stopped the delivery
    # (minutes, tokens, cost_usd); None: the correction-cycle cap.
    budget_cap: str | None = None


# M4R Task 12: how the not-approved heading names a budget cap.
BUDGET_CAP_WORDS = {
    "minutes": "agent-time cap",
    "tokens": "token cap",
    "cost_usd": "cost cap",
}
# end M4R Task 12


# M4 final product: the unresolved block's heading per correction source.
UNRESOLVED_HEADINGS = {
    "review": "**Unresolved review findings**",
    "validation": "**Unresolved validation failures**",
    # M4S Task 18: the gate covers CI config too (spec §2 wording).
    "agent_config": "**Unresolved corrections** (agent or CI configuration denied)",
    # end M4S Task 18
    # M4S Task 20
    "exfil_scan": "**Unresolved corrections** (possible secret or data leak)",
    # end M4S Task 20
}


@dataclass(frozen=True)
class BodyInputs:
    task_title: str
    plan_summary: str | None
    commit_subjects: list[str]
    files: list[tuple[str, int | None, int | None]]
    files_total: int
    insertions: int
    deletions: int
    checks: list[Check]
    evidence_digest: str | None
    head_sha: str
    base_sha: str
    reviewer: str | None
    reviewer_runtime: str | None
    review_rounds: int
    cycles: int
    verdict_summary: str | None
    notes: list[str]
    identity: dict[str, str]
    not_approved: NotApproved | None = None
    # M4L final fixes (7, 12): a Linear delivery's team keys (configured
    # ones plus its own); empty for every other delivery.
    linear_keys: tuple[str, ...] = ()
    # P2b Task 5: a GitHub-issue delivery's own closing line, Switchboard's
    # words (`Closes` only for approved work), written first and raw.
    closes: tuple[Literal["Closes", "Refs"], int] | None = None
    # end P2b Task 5


def neutralise(
    text: str,
    cap: int,
    *,
    linear_keys: tuple[str, ...] = (),
    escape_html: bool = True,
) -> str:
    """`escape_html=False`: text for a fenced code block (M4b final fix 15),
    which GitHub shows literally, so an entity would show as `&lt;`."""
    text = _CONTROL.sub("", text)
    if escape_html:
        text = html.escape(text, quote=False)
    text = _MENTION.sub("@" + ZWJ, text)
    text = _ISSUE.sub("#" + ZWJ, text)
    text = _GH_LINK.sub(r"\1" + ZWJ + r"\2", text)
    text = _GH_REF.sub(r"\1" + ZWJ + r"\2", text)  # M4 security review
    if linear_keys:  # M4L final fixes (7, 12): a Linear delivery only
        text = _LINEAR_LINK.sub(r"\1" + ZWJ + r"\2", text)
        text = _linear_ref(linear_keys).sub(r"\1" + ZWJ + r"\2", text)
    return text if len(text) <= cap else text[: cap - 1] + ELLIPSIS


def _flat(text: str, cap: int, *, linear_keys: tuple[str, ...] = ()) -> str:
    """neutralise(), on one line: newlines and tabs become spaces first."""
    return neutralise(re.sub(r"[\r\n\t]+", " ", text), cap, linear_keys=linear_keys)


def _escape(text: str) -> str:
    """Plain text from Switchboard's own neutralised strings: `&lt;`/`&gt;`/
    `&amp;` back to characters, then every inline-syntax character escaped."""
    return _INLINE.sub(r"\\\1", html.unescape(text))


def _line(text: str, cap: int, *, linear_keys: tuple[str, ...] = ()) -> str:
    """A single-line agent field (M4 security review): one line, neutralised,
    then CommonMark inline syntax backslash-escaped, so no link, image, code
    span, emphasis, HTML or table cell break renders. `linear_keys`: an
    agent-written field of a Linear delivery (M4L final fixes (7, 12))."""
    return _escape(_flat(text, cap, linear_keys=linear_keys))


def _code(text: str, cap: int, *, linear_keys: tuple[str, ...] = ()) -> str:
    """Content of a `code span`: one line, no backtick to close it early.
    `linear_keys`: an agent-written span of a Linear delivery (M4L fence
    refs)."""
    return _flat(text, cap, linear_keys=linear_keys).replace("`", "'")


def _fenced(text: str, cap: int, *, linear_keys: tuple[str, ...] = ()) -> str:
    """Multi-line agent text as a fenced code block (M4 security review): the
    fence is longer than any backtick run inside, so nothing closes it. The
    fence is measured after neutralising, so a joiner (M4L fence refs) never
    shortens it. M4b final fix 15: not HTML-escaped (a fence's content is
    shown literally; nothing in it renders), so `<` reads as `<`."""
    body = neutralise(text, cap, linear_keys=linear_keys, escape_html=False)
    longest = max((len(m) for m in _BACKTICKS.findall(body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{body}\n{fence}"


# P2b Task 1
def fenced(text: str, cap: int, **kw: Any) -> str:
    """Public wrapper of `_fenced` (GitHub issue write-back comments)."""
    return _fenced(text, cap, **kw)


# end P2b Task 1


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _short(sha: str | None) -> str:
    return _code(sha[:7], 7) if sha else "unknown"


def _more(n: int, bullet: bool = True) -> str:
    if n <= 0:
        return ""
    return f"\n{'- ' if bullet else ''}{ELLIPSIS}and {n} more"


def _duration(ms: int | None) -> str:
    if ms is None:
        return DASH
    s = ms // 1000
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def title(task_title: str, *, linear_keys: tuple[str, ...] = ()) -> str:
    # A title is not rendered as Markdown: neutralised, not escaped. A
    # Linear delivery's title is the issue's (Linear-supplied) title.
    flat = _flat(task_title, 200, linear_keys=linear_keys)
    return flat.strip() or "Switchboard delivery"


def _not_approved(na: NotApproved, head_sha: str, keys: tuple[str, ...]) -> str:
    lines = [
        f"> **Not approved by review.** Switchboard stopped after "
        f"{_plural(na.cycles, 'correction cycle')} (the cap) and",
        "> the operator chose to publish this as a draft. "
        "Do not merge without reviewing it.",
        "",
    ]
    # M4R Task 12: a budget cap stopped it, not the correction cycles.
    if na.budget_cap is not None:
        word = BUDGET_CAP_WORDS.get(na.budget_cap, "budget cap")
        lines[0] = (
            "> **Not approved by review.** Switchboard stopped at the task's"
            f" {word} and"
        )
    # end M4R Task 12
    where = []
    if na.review_round is not None:
        where.append(f"review r{na.review_round}")
    if na.reviewed_sha:
        where.append(f"at `{_short(na.reviewed_sha)}`")
    heading = UNRESOLVED_HEADINGS.get(na.source, UNRESOLVED_HEADINGS["review"])
    head = heading + (f" ({' '.join(where)})" if where else "")
    if not na.packets:
        lines.append(head + ": none recorded.")
    else:
        lines.append(head + ":")
        for p in na.packets[:MAX_PACKETS]:
            summary = _line(p.summary_plain, FIELD_CAPS["packet"], linear_keys=keys)
            lines.append(
                f"- **{_line(p.severity, 40, linear_keys=keys)}** "
                f"{_location(p, keys)} "
                f"{DASH} {summary}"
            )
        lines[-1] += _more(len(na.packets) - MAX_PACKETS)
    lines.append("")
    failed = ", ".join(_line(c, NAME_CAP) for c in na.failed_checks[:MAX_FAILED])
    failed += _more(len(na.failed_checks) - MAX_FAILED, bullet=False).replace(
        "\n", ", "
    )
    lines.append(
        f"**Failed required checks** (candidate `{_short(head_sha)}`): "
        + (failed or "none")
    )
    if na.agent_config_paths:
        paths = ", ".join(
            f"`{_code(p, PATH_CAP, linear_keys=keys)}`"
            for p in na.agent_config_paths[:MAX_CONFIG_PATHS]
        )
        paths += _more(len(na.agent_config_paths) - MAX_CONFIG_PATHS, False).replace(
            "\n", ", "
        )
        lines.append("")
        # M4S Task 18: the gate covers CI config too (spec §2 wording).
        lines.append(
            f"**Agent or CI configuration changed** (allowed by the operator): {paths}"
        )
        # end M4S Task 18
    return "\n".join(lines)


def _location(p: OpenPacket, keys: tuple[str, ...] = ()) -> str:
    if not p.file:
        return "(no file)"
    loc = _code(p.file, PATH_CAP, linear_keys=keys)
    if p.line_start is not None:
        loc += f":{p.line_start}"
        if p.line_end is not None and p.line_end != p.line_start:
            loc += f"-{p.line_end}"
    return f"`{loc}`"


def _verification(i: BodyInputs) -> str:
    if not i.checks:
        return "## Verification\nNo required validation is configured for this repo."
    rows = ["## Verification", "| command | result | duration |", "|---|---|---|"]
    for c in i.checks[:MAX_CHECKS]:
        if c.timed_out:
            result = "timed out"
        elif c.status == "passed":
            result = "passed"
        elif c.exit_code is not None:
            result = f"failed (exit {c.exit_code})"
        else:
            result = _line(c.status, 40)
        kind = "required" if c.required else "advisory"
        # _line already escapes `|`; only the code span needs _cell.
        argv = _cell(_code(" ".join(c.argv), ARGV_CAP))
        cmd = f"{_line(c.name, NAME_CAP)} (`{argv}`), {kind}"
        rows.append(f"| {cmd} | {result} | {_duration(c.duration_ms)} |")
    text = "\n".join(rows) + _more(len(i.checks) - MAX_CHECKS, bullet=False)
    if i.evidence_digest:
        text += (
            f"\n\nEvidence digest `{_code(i.evidence_digest, 100)}` (Switchboard "
            f"receipts; candidate `{_short(i.head_sha)}`)."
        )
    else:
        text += "\n\n_No evidence digest was recorded._"
    return text


def _review(i: BodyInputs) -> str:
    parts = ["## Review"]
    if i.not_approved is not None:
        parts.append("Review did not approve this candidate (see above).")
    elif i.reviewer:
        runtime = f" ({_line(i.reviewer_runtime, 40)})" if i.reviewer_runtime else ""
        parts.append(
            f"Reviewed by {_line(i.reviewer, NAME_CAP)}{runtime} at "
            f"`{_short(i.head_sha)}`: approved after "
            f"{_plural(i.cycles, 'correction cycle')} "
            f"({_plural(i.review_rounds, 'review round')})."
        )
    else:
        parts.append("_No review verdict was recorded._")
    if i.verdict_summary:
        parts.append(
            "Reviewer's summary:\n\n"
            + _fenced(
                i.verdict_summary, FIELD_CAPS["summary"], linear_keys=i.linear_keys
            )
        )
    if i.notes:
        notes = [
            f"- {_line(n, FIELD_CAPS['note'], linear_keys=i.linear_keys)}"
            for n in i.notes[:MAX_NOTES]
        ]
        parts.append("\n".join(notes) + _more(len(i.notes) - MAX_NOTES))
    return "\n\n".join(parts)


def _identity(i: BodyInputs) -> str:
    lines = ["<details><summary>Switchboard identity</summary>", ""]
    for key, value in list(i.identity.items())[:MAX_IDENTITY]:
        # M4L wave-1 fixes (7a): Switchboard's own values; the brief source
        # line names (and links) the delivery's own Linear issue.
        lines.append(f"- {_line(key, 40)} {_line(value, 200)}")
    lines.append(f"- head `{_code(i.head_sha, 64)}` on base `{_code(i.base_sha, 64)}`")
    if i.not_approved is not None:
        lines.append("- status not approved")
    lines += ["", "</details>"]
    return "\n".join(lines)


_FENCE_LINE = re.compile(r"^(`{3,})(text)?$")


def _cut(text: str, room: int) -> str:
    """`text` cut to at most `room` characters at a line end (no code span or
    escape is split), closing a fence the cut leaves open (M4 security
    review). Only Switchboard's own fence lines match _FENCE_LINE: agent text
    inside a fence never holds a backtick run as long as its fence, and
    single-line fields escape their backticks."""
    fence_room = room
    while True:
        head = text[:fence_room]
        if len(text) > fence_room and "\n" in head:
            head = head[: head.rindex("\n")]
        open_fence = None
        for line in head.split("\n"):
            m = _FENCE_LINE.match(line)
            if not m:
                continue
            if open_fence is None and m.group(2):
                open_fence = m.group(1)
            elif open_fence is not None and m.group(1) == open_fence and not m.group(2):
                open_fence = None
        if open_fence is None:
            return head
        closed = f"{head}\n{open_fence}"
        if len(closed) <= room:
            return closed
        fence_room = len(head) - (len(closed) - room)


def render(i: BodyInputs) -> str:
    parts: list[str] = []
    # P2b Task 5
    if i.closes is not None:
        word, number = i.closes
        parts.append(f"{word} #{number}")
    # end P2b Task 5
    if i.not_approved is not None:
        parts.append(_not_approved(i.not_approved, i.head_sha, i.linear_keys))
    parts.append(
        "Plan summary:\n\n"
        + _fenced(i.plan_summary, FIELD_CAPS["summary"], linear_keys=i.linear_keys)
        if i.plan_summary
        else "_No plan summary was recorded._"
    )
    subjects = [
        f"- {_line(s, FIELD_CAPS['subject'], linear_keys=i.linear_keys)}"
        for s in i.commit_subjects[:MAX_SUBJECTS]
    ]
    parts.append(
        "## What changed\n"
        + ("\n".join(subjects) or "_No commit subjects._")
        + _more(len(i.commit_subjects) - MAX_SUBJECTS)
    )
    files = [
        f"- `{_code(p, PATH_CAP, linear_keys=i.linear_keys)}`"
        f" (+{a if a is not None else '?'}"
        f" {MINUS}{d if d is not None else '?'})"
        for p, a, d in i.files[:MAX_FILES]
    ]
    extra = i.files_total - min(len(i.files), MAX_FILES)
    parts.append(
        f"## Files\n{_plural(i.files_total, 'file')}, +{i.insertions} "
        f"{MINUS}{i.deletions}\n" + "\n".join(files) + _more(extra, bullet=False)
    )
    parts.append(_verification(i))
    parts.append(_review(i))
    identity = _identity(i)
    text = "\n\n".join(parts)
    room = MAX_BODY - len(identity) - len(_TRUNCATED) - 2
    if len(text) + 2 + len(identity) + 1 > MAX_BODY:
        text = _cut(text, room) + _TRUNCATED
    else:
        text += "\n\n"
    return text + identity + "\n"

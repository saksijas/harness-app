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
"""

import html
import re
from dataclasses import dataclass, field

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
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_MENTION = re.compile(r"@(?=[A-Za-z0-9-])")
_ISSUE = re.compile(r"#(?=[0-9])")
_GH_LINK = re.compile(r"(?i)(github)(\.com/)")
_TRUNCATED = "\n\n_(body truncated by Switchboard)_\n\n"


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


def neutralise(text: str, cap: int) -> str:
    text = _CONTROL.sub("", text)
    text = html.escape(text, quote=False)
    text = _MENTION.sub("@" + ZWJ, text)
    text = _ISSUE.sub("#" + ZWJ, text)
    text = _GH_LINK.sub(r"\1" + ZWJ + r"\2", text)
    return text if len(text) <= cap else text[: cap - 1] + ELLIPSIS


def _line(text: str, cap: int) -> str:
    """A single-line field: newlines and tabs become spaces first."""
    return neutralise(re.sub(r"[\r\n\t]+", " ", text), cap)


def _code(text: str, cap: int) -> str:
    """Content of a `code span`: one line, no backtick to close it early."""
    return _line(text, cap).replace("`", "'")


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


def title(task_title: str) -> str:
    return _line(task_title, 200).strip() or "Switchboard delivery"


def _not_approved(na: NotApproved, head_sha: str) -> str:
    lines = [
        f"> **Not approved by review.** Switchboard stopped after "
        f"{_plural(na.cycles, 'correction cycle')} (the cap) and",
        "> the operator chose to publish this as a draft. "
        "Do not merge without reviewing it.",
        "",
    ]
    where = []
    if na.review_round is not None:
        where.append(f"review r{na.review_round}")
    if na.reviewed_sha:
        where.append(f"at `{_short(na.reviewed_sha)}`")
    head = "**Unresolved review findings**" + (f" ({' '.join(where)})" if where else "")
    if not na.packets:
        lines.append(head + ": none recorded.")
    else:
        lines.append(head + ":")
        for p in na.packets[:MAX_PACKETS]:
            lines.append(
                f"- **{_line(p.severity, 40)}** {_location(p)} {DASH} "
                f"{_line(p.summary_plain, FIELD_CAPS['packet'])}"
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
            f"`{_code(p, PATH_CAP)}`" for p in na.agent_config_paths[:MAX_CONFIG_PATHS]
        )
        paths += _more(len(na.agent_config_paths) - MAX_CONFIG_PATHS, False).replace(
            "\n", ", "
        )
        lines.append("")
        lines.append(
            f"**Agent configuration changed** (allowed by the operator): {paths}"
        )
    return "\n".join(lines)


def _location(p: OpenPacket) -> str:
    if not p.file:
        return "(no file)"
    loc = _code(p.file, PATH_CAP)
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
        cmd = (
            f"{_line(c.name, NAME_CAP)} (`{_code(' '.join(c.argv), ARGV_CAP)}`), {kind}"
        )
        rows.append(f"| {_cell(cmd)} | {_cell(result)} | {_duration(c.duration_ms)} |")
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
        parts.append(neutralise(i.verdict_summary, FIELD_CAPS["summary"]))
    if i.notes:
        notes = [f"- {_line(n, FIELD_CAPS['note'])}" for n in i.notes[:MAX_NOTES]]
        parts.append("\n".join(notes) + _more(len(i.notes) - MAX_NOTES))
    return "\n\n".join(parts)


def _identity(i: BodyInputs) -> str:
    lines = ["<details><summary>Switchboard identity</summary>", ""]
    for key, value in list(i.identity.items())[:MAX_IDENTITY]:
        lines.append(f"- {_line(key, 40)} {_line(value, 200)}")
    lines.append(f"- head `{_code(i.head_sha, 64)}` on base `{_code(i.base_sha, 64)}`")
    if i.not_approved is not None:
        lines.append("- status not approved")
    lines += ["", "</details>"]
    return "\n".join(lines)


def render(i: BodyInputs) -> str:
    parts: list[str] = []
    if i.not_approved is not None:
        parts.append(_not_approved(i.not_approved, i.head_sha))
    parts.append(
        neutralise(i.plan_summary, FIELD_CAPS["summary"])
        if i.plan_summary
        else "_No plan summary was recorded._"
    )
    subjects = [
        f"- {_line(s, FIELD_CAPS['subject'])}" for s in i.commit_subjects[:MAX_SUBJECTS]
    ]
    parts.append(
        "## What changed\n"
        + ("\n".join(subjects) or "_No commit subjects._")
        + _more(len(i.commit_subjects) - MAX_SUBJECTS)
    )
    files = [
        f"- `{_code(p, PATH_CAP)}` (+{a if a is not None else '?'}"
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
        text = text[:room] + _TRUNCATED
    else:
        text += "\n\n"
    return text + identity + "\n"

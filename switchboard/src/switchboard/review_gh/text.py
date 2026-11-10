"""055 Task 2: the conversation's words (pure; spec D4 to D6, D10).

What Core posts and how it reads answers. crew's merge check reads review
bodies and PR comments with its own regexes: a line starting `finding #n`
is a finding, and `delta #n at <sha>` anywhere answers it. So Core writes
one `finding #n` line per open finding and a `delta #n at <sha7> accepted`
line only for a delta its reviewer accepted, and every text that is not
Core's (the reviewer's summary and findings, the operator's words) is
neutralised first: `#<digit>` gets a space, `verdict:` and `<!--` are
defused, so no text can forge a finding, a delta, a verdict or a marker.
"""

import re
from typing import NamedTuple

from switchboard.review_gh.store import Finding

MARK = "<!-- switchboard:"
SUMMARY_MAX = 2000
TEXT_MAX = 1000
QUESTION_MAX = 500  # compose/questions.QUESTION_MAX
NOT_CLEAN = "not a clean approve: the reviewer admits the line(s) above"  # 029
_HASH = re.compile(r"#(?=\d)")
_VERDICT = re.compile(r"(?i)\bverdict\s*:")
_ANSWER = re.compile(
    r"(?is)^\s*(?:(delta)\s+#(\d+)\s+at\s+([0-9a-f]{7,40})\b|(disagree)\s+#(\d+)\b)"
    r"[\s:.,-]*(.*)$"
)


class Answer(NamedTuple):
    kind: str  # delta | disagree
    n: int
    sha: str | None
    text: str


def neutral(text: str) -> str:
    """Untrusted text, defused (see the module docstring)."""
    out = _HASH.sub("# ", text.replace("\r", ""))
    out = _VERDICT.sub("verdict -", out)
    return out.replace("<!--", "&lt;!--")


def one_line(text: str, cap: int = TEXT_MAX) -> str:
    return " ".join(neutral(text).split())[:cap]


def finding_line(f: Finding) -> str:
    return f"finding #{f.n} · {f.severity} · {f.where} — {one_line(f.text)}"


def review_body(
    summary: str,
    open_findings: list[Finding],
    accepted: list[Finding],
    verdict: str,
    sha: str,
    round_: int,
    note: str | None = None,  # 038: "same-vendor review: …"
    admits: list[str] | None = None,  # 029 D5: a flagged approve
    declined: list[tuple[str, str]] | None = None,  # 070: (kind, text)
) -> str:
    parts = [f"**Switchboard review, round {round_}**"]
    if note:
        parts.append(one_line(note))
    said = neutral(summary).strip()[:SUMMARY_MAX]
    if said:
        parts.append(said)
    lines = [finding_line(f) for f in open_findings]
    lines += [f"delta #{f.n} at {(f.answer_sha or sha)[:7]} accepted" for f in accepted]
    if lines:
        parts.append("\n".join(lines))
    if declined:  # 070: no `finding #n` line: crew would wait for its delta
        parts.append("\n".join(f"process demand, not blocking: {k} — {one_line(t, 300)}"
                               for k, t in declined))  # fmt: skip
    if admits:  # 029 D5: no verdict line crew could read as an approve
        parts.append("\n".join(f"admits: {one_line(a, 300)}" for a in admits))
        parts.append(f"{NOT_CLEAN}\n{MARK}review sha={sha} round={round_} -->")
        return "\n\n".join(parts)
    parts.append(
        f"verdict: {verdict} at {sha}\n{MARK}review sha={sha} round={round_} -->"
    )
    return "\n\n".join(parts)


def review_marker(sha: str) -> str:
    return f"{MARK}review sha={sha} "


def inline_body(f: Finding) -> str:
    return f"{finding_line(f)}\n\n{MARK}finding n={f.n} -->"


def core_reply(text: str) -> str:
    return f"{neutral(text).strip()[:SUMMARY_MAX]}\n\n{MARK}core -->"


def is_core(body: str) -> bool:
    return MARK in body


def parse_answer(body: str) -> Answer | None:
    """A builder's answer: `delta #n at <sha>: ...` or `disagree #n: ...`
    at the start of the comment; None for anything else."""
    m = _ANSWER.match(body or "")
    if m is None:
        return None
    kind = "delta" if m[1] else "disagree"
    n = int(m[2] or m[5])
    if n < 1:
        return None
    return Answer(kind, n, m[3] if m[1] else None, m[6].strip()[:TEXT_MAX])


def _reply_how(slug: str, number: int, f: Finding) -> str:
    if f.comment_id is not None:
        return (
            f"gh api -X POST repos/{slug}/pulls/{number}/comments/{f.comment_id}"
            f"/replies -f body='delta #{f.n} at <sha>: what changed'"
        )
    return f"gh pr comment {number} --body 'delta #{f.n} at <sha>: what changed'"


def builder_note(
    slug: str,
    number: int,
    url: str,
    round_: int,
    sha: str,
    open_findings: list[Finding],
) -> str:
    """The builder's wake (D6): each open finding and its reply command."""
    lines = [
        f"[Core] Review round {round_} on PR #{number} ({url}) at {sha[:7]}: "
        f"{len(open_findings)} open finding(s). Fix each one and commit, then "
        "answer it on GitHub in its own thread: `delta #n at <sha>: what "
        "changed` (<sha> is your fix commit), or `disagree #n: why` if you "
        "disagree. Then report with send_to_peer; the orchestrator pushes.",
    ]
    for f in open_findings:
        lines.append(f"- {finding_line(f)}\n  Reply: {_reply_how(slug, number, f)}")
    return "\n".join(lines)


def recheck_note(
    number: int, round_: int, old: str, new: str, answered: list[Finding]
) -> str:
    """The same reviewer's recheck (D7): only the deltas."""
    lines = [
        f"[Core] Recheck for review round {round_} of PR #{number}: the builder "
        f"answered at head {new}. Recheck only the deltas: git diff {old}..{new} "
        "(both commits are in this clone). Then call the verdict tool: kind "
        "approve or changes, `accept` the finding numbers whose answer you "
        "accept, `followups` [{n, text}] for the ones you do not, and any new "
        "`findings`.",
    ]
    for f in answered:
        said = f"{f.answer_kind or 'no answer'}"
        if f.answer_sha:
            said += f" at {f.answer_sha[:7]}"
        if f.answer_text:
            said += f": {one_line(f.answer_text, 400)}"
        lines.append(f"- {finding_line(f)}\n  Builder: {said}")
    return "\n".join(lines)


def cap_question(number: int, url: str, open_findings: list[Finding]) -> str:
    """The round cap's one question (D10), at most QUESTION_MAX."""
    head = f"Review rounds on PR #{number} are used up with "
    head += f"{len(open_findings)} open thread(s) ({url}): "
    items, out = [], head
    for f in open_findings:
        item = f"#{f.n} {f.where}"
        if len(out) + len(", ".join([*items, item])) + 20 > QUESTION_MAX:
            break
        items.append(item)
    tail = "" if len(items) == len(open_findings) else ", …"
    return (out + ", ".join(items) + tail + ". What now?")[:QUESTION_MAX]

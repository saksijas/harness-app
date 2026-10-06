"""The stack review as Markdown to paste into GitHub by hand (M4b Task 8,
spec §10.3). Pure: rows in, text out.

M4b ruling S5: the operator pastes this into a GitHub comment, so every value
Switchboard did not make (finding and verdict text, notes, PR titles, branch
names, file paths, SHAs an agent named, persona labels) must stay inert there.
M4's PR-body helpers do the work:

- single-line values go through `body._line` (neutralised: no HTML, no
  `@mention`, no `#123`/`GH-123`/Linear reference, no `github.com/` or
  `linear.app/` link; then every inline-syntax character backslash-escaped:
  no link, image, code span, emphasis or HTML), after `_unlink` breaks what
  GFM autolinks without any syntax (raw `https://` / `www.` URLs and bare
  commit SHAs);
- paths, branch names and SHAs go in code spans through `body._code` (no
  backtick inside, so nothing closes the span early; code spans never
  autolink);
- multi-line text goes through `body._fenced` (a fence longer than any
  backtick run inside, at column 0 and never inside a list item, so an
  unindented line cannot end the block early).

The only live links are the ones built here to `https://github.com/<slug>/
pull/<n>` from a validated slug and an integer. Blob permalinks, commit and
compare links are URL builders for the API (Task 12) and the dashboard;
they are not live in the pasted text, because a permalink carries a path an
agent or a PR author chose. A cut to `MAX_EXPORT` closes any fence or
`<details>` it leaves open.
"""

import re
from collections.abc import Sequence
from contextvars import ContextVar
from urllib.parse import quote

from switchboard.workflow import (
    body,
    exfil_scan,  # M4S final fix A
)
from switchboard.workflow.stack.types import FindingRow, SnapshotPrRow, StackView

MAX_EXPORT = 60_000  # under GitHub's 65 536-character comment limit
TRUNCATED_LINE = "_(truncated; the full review is on the dashboard)_"

TITLE_CAP = 200
SUMMARY_CAP = 2000  # a verdict summary (fenced)
FINDING_CAP = 1000  # a finding's one-line summary, a note
DETAIL_CAP = 1000  # evidence, acceptance, correction (fenced)
TEST_CAP = 300
PATH_CAP = body.PATH_CAP
REF_CAP = 100
NAME_CAP = body.NAME_CAP

ZWJ = body.ZWJ
DASH = body.DASH
ARROW = "→"

# GitHub's owner and repository name rules (a repository named `.` or `..`
# does not exist).
_SLUG = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# What GFM links with no syntax at all: a scheme URL, `www.`, a bare SHA.
_SCHEME = re.compile(r"(?i)(https?|ftp|mailto|xmpp)(?=:)")
_WWW = re.compile(r"(?i)(www)(?=\.)")
_HEX_RUN = re.compile(r"(?i)(?<![0-9a-z])[0-9a-f]{7,}(?![0-9a-z])")


# --- URL builders (Switchboard-made; only pull links are live in the export)


def _slug_ok(slug: str) -> bool:
    return bool(_SLUG.fullmatch(slug)) and slug.split("/")[1] not in (".", "..")


def _sha_ok(sha: str) -> bool:
    return bool(_SHA.fullmatch(sha))


def _path(file: str) -> str | None:
    parts = file.split("/")
    if not file or file.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return None
    return quote(file, safe="/._-")


def pull_link(slug: str, number: int) -> str | None:
    if not _slug_ok(slug) or not isinstance(number, int) or number < 1:
        return None
    return f"https://github.com/{slug}/pull/{number}"


def permalink(
    slug: str, sha: str, file: str, start: int | None, end: int | None
) -> str | None:
    path = _path(file)
    if not _slug_ok(slug) or not _sha_ok(sha) or path is None:
        return None
    anchor = ""
    if start is not None:
        anchor = f"#L{start}" + ("" if end in (None, start) else f"-L{end}")
    return f"https://github.com/{slug}/blob/{sha}/{path}{anchor}"


def commit_link(slug: str, sha: str) -> str | None:
    if not _slug_ok(slug) or not _sha_ok(sha):
        return None
    return f"https://github.com/{slug}/commit/{sha}"


def compare_link(slug: str, base: str, head: str) -> str | None:
    if not _slug_ok(slug) or not _sha_ok(base) or not _sha_ok(head):
        return None
    return f"https://github.com/{slug}/compare/{base}...{head}"


def finding_permalink(slug: str, f: FindingRow) -> str | None:
    """The finding's location at the SHA it was reviewed at (the PR head for
    `pr` scope, the top of the stack for `stack`)."""
    if not f.file:
        return None
    return permalink(slug, f.reviewed_sha, f.file, f.line_start, f.line_end)


# --- inert rendering of untrusted values ----------------------------------------


def _unlink(text: str) -> str:
    """Break what GFM autolinks without syntax: `https:`, `www.` and hex runs
    of 7+ (GitHub links a bare SHA to a commit), with a zero-width joiner."""
    text = _SCHEME.sub(r"\1" + ZWJ, text)
    text = _WWW.sub(r"\1" + ZWJ, text)
    return _HEX_RUN.sub(
        lambda m: ZWJ.join(m.group(0)[i : i + 6] for i in range(0, len(m.group(0)), 6)),
        text,
    )


# M4b final fixes: Linear references are broken as M4L's ruling has it for a
# Linear delivery's body: the configured team keys only (`linear_keys`, from
# every repo's `linear_team`), in prose, code spans and fences alike (Linear's
# integration reads the comment the operator pastes). Without keys (no Linear
# configured) "ENG-12" or "UTF-8" stay as written. Set per render_markdown
# call, so the module stays pure.
_KEYS: ContextVar[tuple[str, ...]] = ContextVar("stack_export_linear_keys", default=())


def linear_keys(config: object) -> tuple[str, ...]:
    """Every repo's configured `linear_team` (M4L's PR body uses the same)."""
    repos = getattr(config, "repos", ()) or ()
    return tuple(sorted({r.linear_team for r in repos if r.linear_team}))


def _text(value: object, cap: int) -> str:
    """A single-line untrusted value, inert in prose."""
    return body._line(_unlink(str(value)), cap, linear_keys=_KEYS.get())


def _code(value: object, cap: int) -> str:
    """An untrusted value in a code span (paths, branch names, SHAs)."""
    return f"`{body._code(str(value), cap, linear_keys=_KEYS.get()) or ' '}`"


def _fenced(value: str, cap: int) -> str:
    return body._fenced(value, cap, linear_keys=_KEYS.get())


def _short(sha: str | None) -> str:
    return _code((sha or "")[:7] or "unknown", 7)


def _pr(slug: str, number: int) -> str:
    """`#12`, live only as Switchboard's own pull link."""
    link = pull_link(slug, number)
    return f"[#{number}]({link})" if link else f"#{number}"


def _loc(f: FindingRow) -> str:
    if not f.file:
        return ""
    loc = body._code(f.file, PATH_CAP, linear_keys=_KEYS.get())
    if f.line_start is not None:
        loc += f":{f.line_start}"
        if f.line_end is not None and f.line_end != f.line_start:
            loc += f"-{f.line_end}"
    return f"`{loc}`"


# --- sections ---------------------------------------------------------------------


def _finding(f: FindingRow) -> list[str]:
    head = f"- **{_text(f.severity or 'Important', 40)}**"
    if f.scope == "stack":
        head += " PRs " + ", ".join(f"#{int(n)}" for n in f.prs)
    if f.file:
        head += f" {_loc(f)}"
    if f.commit_sha:
        head += f" in {_short(f.commit_sha)}"
    head += f" {DASH} {_text(f.summary_plain, FINDING_CAP)}"
    lines = [head, ""]
    b = f.body or {}
    details: list[str] = []
    for label, key in (
        ("Evidence", "evidence"),
        ("Acceptance", "acceptance_criterion"),
        ("Correction", "required_correction"),
    ):
        value = b.get(key)
        if value:
            details += [f"{label}:", "", _fenced(str(value), DETAIL_CAP), ""]
    tests = [t for t in b.get("required_tests") or [] if t]
    if tests:
        details += ["Tests:", ""]
        details += [f"- {_text(t, TEST_CAP)}" for t in tests] + [""]
    if details:
        lines += ["<details><summary>Details</summary>", "", *details, "</details>", ""]
    return lines


def _counts(found: Sequence[FindingRow]) -> str:
    if not found:
        return "**No blocking findings.**"
    crit = sum(f.severity == "Critical" for f in found)
    imp = len(found) - crit
    parts = [f"{crit} critical" if crit else "", f"{imp} important" if imp else ""]
    return "**Changes suggested**: " + ", ".join(x for x in parts if x) + "."


def _verdict_lines(found: Sequence[FindingRow], summary: str) -> list[str]:
    lines = [_counts(found), ""]
    if summary:
        lines += [_fenced(summary, SUMMARY_CAP), ""]
    return lines


def _pr_section(slug: str, p: SnapshotPrRow, view: StackView) -> list[str]:
    found = [
        f
        for f in view.findings
        if f.kind == "packet" and f.scope == "pr" and f.pr_number == p.number
    ]
    verdict = next(
        (v for v in view.verdicts if v.scope == "pr" and v.pr_number == p.number), None
    )
    lines = [
        f"### PR {_pr(slug, p.number)} {DASH} {_text(p.title, TITLE_CAP)} "
        f"({_short(p.head_sha)}, range {_short(p.diff_base_sha)}.."
        f"{_short(p.head_sha)}, {body._plural(p.commits_total, 'commit')})",
        "",
    ]
    if verdict is None:
        return [*lines, "Not reviewed in this snapshot.", ""]
    lines += _verdict_lines(found, verdict.summary_plain)
    for f in found:
        lines += _finding(f)
    return lines


def _stack_section(view: StackView) -> list[str]:
    found = [f for f in view.findings if f.kind == "packet" and f.scope == "stack"]
    verdict = next((v for v in view.verdicts if v.scope == "stack"), None)
    if verdict is None and not found:
        return []
    lines = ["### Cross-stack", ""]
    lines += _verdict_lines(found, verdict.summary_plain if verdict else "")
    for f in found:
        lines += _finding(f)
    return lines


def _notes(view: StackView) -> list[str]:
    notes = [f for f in view.findings if f.kind == "note"]
    if not notes:
        return []
    out = ["### Notes", ""]
    for n in notes:
        where = " ".join(
            x for x in (f"PR #{int(n.pr_number)}" if n.pr_number else "", _loc(n)) if x
        )
        text = _text(n.summary_plain, FINDING_CAP)
        out.append(f"- {where} {DASH} {text}" if where else f"- {text}")
    return [*out, ""]


def _stale(view: StackView) -> list[str]:
    snap = view.snapshot
    assert snap is not None
    if snap.freshness == "stale":
        changed = []
        for c in snap.changes:
            field = c.get("field")
            if field not in ("head", "base"):
                continue
            was, now = str(c.get("was", "")), str(c.get("now", ""))
            if field == "head":
                was_s, now_s = _short(was), _short(now)
            else:
                was_s, now_s = _code(was, REF_CAP), _code(now, REF_CAP)
            changed.append(f"PR #{int(c['pr'])} {field} {was_s} {ARROW} {now_s}")
        what = "; ".join(changed) or "the stack changed"
        return [
            f"> **Stale:** {what} after this review. Rerun before relying on "
            "these findings.",
            "",
        ]
    if snap.freshness == "unknown":
        return ["> Freshness could not be checked; the PRs may have changed.", ""]
    return []


def _fit(text: str) -> str:
    if len(text) <= MAX_EXPORT:
        return text
    tail = f"\n\n{TRUNCATED_LINE}\n"
    close = "\n\n</details>"
    cut = body._cut(text, MAX_EXPORT - len(tail) - len(close))
    lines = cut.split("\n")
    opened = sum(1 for x in lines if x.startswith("<details>"))
    closed = sum(1 for x in lines if x == "</details>")
    if opened > closed:
        cut += close
    return cut + tail


# M4S final fix A (C1): the export carries the stack reviewer's text (verdict
# summaries, findings, notes) to GitHub through the operator's paste. Before
# the API or the CLI hands it out, the secret-class scan reads it (Core's
# escaping undone); with a finding the export is withheld: a notice with the
# redacted findings instead of the text. Allow: the dashboard shows the
# review, and `switchboard stack-review export --allow-findings` gives the
# export as it is; Back / Cancel: do not paste it. (The Rule-of-Two probe
# checks this very function: security/published.py.)
WITHHELD_EXPORT = (
    "## Switchboard stack review: withheld\n\n"
    "> **Possible secret or data leak in this export.** Switchboard withheld "
    "it so it is not pasted anywhere: {found}.\n"
    ">\n"
    "> Read the review on the dashboard. To export it anyway (only if every "
    "finding is expected), run `switchboard stack-review export <review> "
    "--allow-findings`.\n"
)
EXPORT_LABEL = "(stack review export)"


def gate(text: str) -> tuple[str, exfil_scan.ScanResult]:
    """`text`, or the withheld notice when the scan flags anything in it."""
    scan = exfil_scan.scan_published([(EXPORT_LABEL, text)])
    if not scan.findings:
        return text, scan
    return WITHHELD_EXPORT.format(found=exfil_scan.summary(scan)), scan


# end M4S final fix A


def render_markdown(
    view: StackView, *, pr: int | None = None, linear_keys: tuple[str, ...] = ()
) -> str:
    """The export; `pr` limits it to that PR's section (no cross-stack, no
    notes); `linear_keys`: the configured Linear team keys to break."""
    token = _KEYS.set(tuple(linear_keys))
    try:
        return _render(view, pr)
    finally:
        _KEYS.reset(token)


def _render(view: StackView, pr: int | None) -> str:
    snap, slug = view.snapshot, view.review.repo_slug
    title = f"## Switchboard stack review: {_code(slug, REF_CAP)}"
    if snap is None:
        return f"{title}\n\nNot started yet.\n"
    chain = f" {ARROW} ".join(_pr(slug, p.number) for p in view.prs)
    reviewer = (
        f" Reviewed by {_text(view.persona_label, NAME_CAP)}."
        if view.persona_label
        else ""
    )
    lines = [
        f"{title} {chain}".rstrip(),
        "",
        f"Snapshot {_code(snap.id, REF_CAP)} taken {_code(snap.taken_at, REF_CAP)} "
        f"on {_short(snap.top_head_sha)} (base {_code(snap.base_ref, REF_CAP)})."
        f"{reviewer} Read-only: Switchboard posted nothing to GitHub.",
        "",
    ]
    lines += _stale(view)
    if view.workflow_status not in ("completed", None):
        lines += [
            f"> This review is {_text(view.workflow_status, 40)}; some sections "
            "may be missing.",
            "",
        ]
    for p in view.prs:
        if pr is not None and p.number != pr:
            continue
        lines += _pr_section(slug, p, view)
    if pr is None:
        lines += _stack_section(view)
        lines += _notes(view)
    return _fit("\n".join(lines).rstrip() + "\n")

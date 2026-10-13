"""P1 Task 10: the work report and digest as text (roadmap 001b).

Pure functions of a `TaskReport` or `Digest`: no clock, no database. Every
string already passed `steps.clean` in `report.model`; this only lays it out.
`base_url` turns the model's relative `/questions/<id>` links into full ones
and adds the dashboard report link; leave it empty for plain relative links."""

from switchboard.report.digest import Digest
from switchboard.report.model import StepTime, TaskReport

TELEGRAM_REPORT_LINES = 12
TELEGRAM_DIGEST_LINES = 20
SHOWN_BLOCKED = 3
SHOWN_ISSUES = 3


def duration(seconds: int) -> str:
    """`45s`, `12m`, `1h05m`."""
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def _link(text: str, base_url: str) -> str:
    return text.replace("(/questions/", f"({base_url.rstrip('/')}/questions/")


def _fit(lines: list[str], limit: int) -> str:
    """At most `limit` lines: the overflow becomes one `+N more` line."""
    if len(lines) > limit:
        lines = [*lines[: limit - 1], f"+{len(lines) - limit + 1} more"]
    return "\n".join(lines)


def _slow_line(s: StepTime) -> str:
    usual = f", usually {duration(s.usual_seconds)}" if s.usual_seconds else ""
    why = f": {'; '.join(s.causes)}" if s.causes else ""
    return f"Slow: {s.step} {duration(s.seconds)}{usual}{why}"


def _verdicts(r: TaskReport) -> str:
    return ", ".join(f"{v} ({n})" for v, n in r.verdicts) or "none yet"


def _facts(r: TaskReport) -> list[str]:
    """The shipped and time lines every surface shows."""
    lines = []
    if r.pr_url:
        lines.append(f"PR {r.pr_state or 'open'}: {r.pr_url}")
    if r.commit_range:
        lines.append(f"{r.commits} build(s), {r.commit_range}")
    lines.append(
        f"Checks: {r.checks_passed} passed, {r.checks_failed} failed."
        f" Review: {_verdicts(r)}"
    )
    took = f"Took {duration(r.wall_seconds)}, {r.corrections} correction(s)"
    if r.cost_usd is not None:
        took += f", ${r.cost_usd:.2f}"
    lines.append(took)
    return lines


def pr_summary(r: TaskReport) -> str:
    """One line of what shipped, for the "PR opened" notice."""
    if r.verdicts:
        verdict, findings = r.verdicts[-1]
        review = f"{verdict} ({findings})"
    else:
        review = "none yet"
    if r.corrections:
        review += f" after {r.corrections} correction(s)"
    return f"{r.checks_passed} check(s) passed, review: {review}."


def render_telegram_report(r: TaskReport, base_url: str = "") -> str:
    """At most 12 lines: title, blocked items first with their link, what
    shipped, time, slow steps, issues."""
    lines = [r.title]
    lines += [_link(f"Blocked: {b}", base_url) for b in r.blocked[:SHOWN_BLOCKED]]
    lines += _facts(r)
    lines += [_slow_line(s) for s in r.steps if s.slow]
    lines += [f"Issue: {i}" for i in r.issues[:SHOWN_ISSUES]]
    if base_url:
        lines.append(f"Report: {base_url.rstrip('/')}/app/tasks/{r.task_id}/report")
    return _fit(lines, TELEGRAM_REPORT_LINES)


def _window(d: Digest) -> str:
    return f"{d.since:%Y-%m-%d %H:%M} to {d.until:%Y-%m-%d %H:%M} UTC"


def _digest_line(label: str, r: TaskReport, base_url: str) -> str:
    if label == "Delivered":
        return f"Delivered: {r.title} {r.pr_url or ''}".rstrip()
    if r.blocked:
        return _link(f"{label}: {r.title}: {r.blocked[0]}", base_url)
    if label == "Failed" and r.issues:
        return f"{label}: {r.title}: {r.issues[0]}"
    return f"{label}: {r.title}"


def render_telegram_digest(d: Digest, base_url: str = "") -> str:
    """At most 20 lines. Blocked items come first, each with its one
    unblocking action (the question to answer), then failed, delivered and
    in progress."""
    lines = [
        f"Digest {_window(d)}: {len(d.delivered)} delivered,"
        f" {len(d.blocked)} blocked, {len(d.failed)} failed,"
        f" {len(d.in_progress)} in progress"
    ]
    for label, group in (
        ("Blocked", d.blocked),
        ("Failed", d.failed),
        ("Delivered", d.delivered),
        ("In progress", d.in_progress),
    ):
        lines += [_digest_line(label, r, base_url) for r in group]
    return _fit(lines, TELEGRAM_DIGEST_LINES)


def is_empty(d: Digest) -> bool:
    return not (d.delivered or d.in_progress or d.blocked or d.failed)


def render_markdown_digest(d: Digest) -> str:
    """The digest as Markdown for an execution record. Stable: only recorded
    facts, in bucket order, no clock."""
    out = [f"# Switchboard digest, {_window(d)}", ""]
    for heading, group in (
        ("Blocked", d.blocked),
        ("Failed", d.failed),
        ("Delivered", d.delivered),
        ("In progress", d.in_progress),
    ):
        out.append(f"## {heading} ({len(group)})")
        out.append("")
        for r in group:
            out.append(f"- **{r.title}** (`{r.task_id}`)")
            out += [f"  - {line}" for line in _facts(r)]
            out += [f"  - {_slow_line(s)}" for s in r.steps if s.slow]
            out += [f"  - Blocked: {b}" for b in r.blocked]
            out += [f"  - Issue: {i}" for i in r.issues]
        if not group:
            out.append("None.")
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"

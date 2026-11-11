"""What the reviews themselves teach: token use, and a calibration brief.

Read-only over ``pr_review_runs``. Nothing here changes a prompt: the
brief is evidence for the weekly calibration audit (jo-reviewer-agent
decisions 005 and 009 -- the skill changes only through a reviewed PR),
written so that audit can start from numbers instead of anecdotes.

The signals, all machine observations (an adjudication is a human's):

* **resolved** -- a later incremental re-review found the defect gone at a
  newer head: the finding was acted on.
* **obsolete** -- a later re-review withdrew it (it was wrong, or the code
  went away): the strongest false-positive signal the reviewer gives
  about itself.
* **still-open at last review** -- never resolved while the agent watched.
* **refuted** -- the verifier killed the candidate before it was posted.
* **missed earlier** -- a new finding in an incremental re-review whose
  cited files did not change since the previous review: the earlier
  round should have raised it (a recall signal).
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.pr_review.rereview import evidence_files, finding_from_json


def _since(days: int, now: datetime | None = None) -> str:
    moment = (now or datetime.now(UTC)) - timedelta(days=days)
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _json(text: str | None, default: Any) -> Any:
    try:
        value = json.loads(text or "")
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _runs(database: sqlite3.Connection, since: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in database.execute(
            "SELECT run_id, repo, pr_number, head_sha, outcome, started_at, "
            "findings_json, coverage_json, calls_json FROM pr_review_runs "
            "WHERE started_at >= ? ORDER BY started_at, rowid",
            (since,),
        ).fetchall()
    ]


# -- token use -----------------------------------------------------------------


def usage_rows(database: sqlite3.Connection, *, days: int) -> list[dict[str, Any]]:
    """Per day, repository, review scope, provider and role: calls and
    tokens (fresh input, cached input, output). ``scope`` is ``full``,
    ``incremental`` or ``unknown`` (runs before scope was recorded, and
    runs that failed before choosing)."""

    totals: dict[tuple[str, str, str, str, str], Counter[str]] = defaultdict(Counter)
    for run in _runs(database, _since(days)):
        scope = _json(run["coverage_json"], {}).get("review_scope") or {}
        mode = str(scope.get("mode") or "unknown")
        for call in _json(run["calls_json"], []):
            if not isinstance(call, dict) or call.get("outcome") != "ok":
                continue
            usage = call.get("usage") or {}
            key = (
                str(run["started_at"])[:10],
                str(run["repo"]),
                mode,
                str(call.get("provider")),
                str(call.get("role")),
            )
            bucket = totals[key]
            bucket["calls"] += 1
            bucket["input_tokens"] += int(usage.get("input_tokens") or 0)
            bucket["cached_input_tokens"] += int(usage.get("cached_input_tokens") or 0)
            bucket["output_tokens"] += int(usage.get("output_tokens") or 0)
    return [
        {
            "day": day,
            "repo": repo,
            "scope": mode,
            "provider": provider,
            "role": role,
            **dict(counts),
        }
        for (day, repo, mode, provider, role), counts in sorted(totals.items())
    ]


def usage_table(rows: Iterable[Mapping[str, Any]]) -> str:
    out = [
        "| day | repo | scope | provider | role | calls | input M | cached M | "
        "output k | input M/call |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        calls = int(row.get("calls") or 0)
        fresh = int(row.get("input_tokens") or 0)
        out.append(
            f"| {row['day']} | {str(row['repo']).split('/')[-1]} | {row['scope']} | "
            f"{row['provider']} | {row['role']} | {calls} | {fresh / 1e6:.1f} | "
            f"{int(row.get('cached_input_tokens') or 0) / 1e6:.1f} | "
            f"{int(row.get('output_tokens') or 0) / 1e3:.0f} | "
            f"{(fresh / calls / 1e6) if calls else 0:.2f} |"
        )
    return "\n".join(out)


def tool_rows(database: sqlite3.Connection, *, days: int) -> list[dict[str, Any]]:
    """Per role and program, the shell commands Codex sessions ran: calls,
    the output they put into the context, failures and missing programs
    (``usage.tools``, recorded since the sessions reported it)."""

    totals: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    sessions: Counter[str] = Counter()
    for run in _runs(database, _since(days)):
        for call in _json(run["calls_json"], []):
            if not isinstance(call, dict) or call.get("outcome") != "ok":
                continue
            tools = (call.get("usage") or {}).get("tools")
            if not isinstance(tools, dict):
                continue
            role = str(call.get("role"))
            sessions[role] += 1
            for program, stats in tools.items():
                if isinstance(stats, dict):
                    totals[(role, str(program))].update(
                        {k: int(v) for k, v in stats.items() if isinstance(v, int)}
                    )
    return [
        {"role": role, "program": program, "sessions": sessions[role], **dict(c)}
        for (role, program), c in sorted(
            totals.items(), key=lambda kv: (kv[0][0], -kv[1]["output_chars"])
        )
    ]


def tool_table(rows: Iterable[Mapping[str, Any]]) -> str:
    out = [
        "| role | program | calls | calls/session | output KB | KB/call | failed | "
        "not found |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        calls = int(row.get("calls") or 0)
        chars = int(row.get("output_chars") or 0)
        sessions = int(row.get("sessions") or 0)
        out.append(
            f"| {row['role']} | `{row['program']}` | {calls} | "
            f"{calls / sessions if sessions else 0:.1f} | {chars / 1e3:.0f} | "
            f"{chars / calls / 1e3 if calls else 0:.1f} | "
            f"{int(row.get('failed') or 0)} | {int(row.get('not_found') or 0)} |"
        )
    return "\n".join(out)


def read_rows(
    database: sqlite3.Connection, *, days: int, limit: int = 25
) -> list[dict[str, Any]]:
    """The shell commands whose output put the most into a Codex session's
    context (``usage.reads``), largest first: where the fresh input of a
    review went, command by command."""

    rows: list[dict[str, Any]] = []
    for run in _runs(database, _since(days)):
        for call in _json(run["calls_json"], []):
            if not isinstance(call, dict) or call.get("outcome") != "ok":
                continue
            reads = (call.get("usage") or {}).get("reads")
            if not isinstance(reads, list):
                continue
            for read in reads:
                if not isinstance(read, dict):
                    continue
                rows.append(
                    {
                        "started_at": str(run["started_at"]),
                        "repo": str(run["repo"]).rsplit("/", 1)[-1],
                        "pr_number": int(run["pr_number"]),
                        "role": str(call.get("role")),
                        "command": str(read.get("command") or ""),
                        "chars": int(read.get("chars") or 0),
                    }
                )
    rows.sort(key=lambda row: -row["chars"])
    return rows[:limit]


def read_table(rows: Iterable[Mapping[str, Any]]) -> str:
    out = ["| when | PR | role | KB | command |", "|---|---|---|---|---|"]
    for row in rows:
        command = str(row["command"]).replace("|", "\\|")
        out.append(
            f"| {str(row['started_at'])[:16]} | {row['repo']}#{row['pr_number']} | "
            f"{row['role']} | {int(row['chars']) / 1e3:.0f} | `{command}` |"
        )
    return "\n".join(out)


# -- the calibration brief -----------------------------------------------------


@dataclass
class CategoryStats:
    published: int = 0
    resolved: int = 0
    obsolete: int = 0
    still_open: int = 0
    unfollowed: int = 0
    refuted: int = 0
    missed_earlier: int = 0

    @property
    def acted_on_rate(self) -> float | None:
        decided = self.resolved + self.obsolete
        return self.resolved / decided if decided else None


@dataclass
class RepoBrief:
    repo: str
    reviews: Counter[str] = field(default_factory=Counter)
    reviewer_input: dict[str, list[int]] = field(
        default_factory=lambda: defaultdict(list)
    )
    categories: dict[str, CategoryStats] = field(
        default_factory=lambda: defaultdict(CategoryStats)
    )
    #: (category, title, PR, note) of each withdrawn finding.
    withdrawn: list[tuple[str, str, int, str]] = field(default_factory=list)
    refuted: list[tuple[str, str, int, str]] = field(default_factory=list)
    missed: list[tuple[str, str, int]] = field(default_factory=list)
    unreported_prior: int = 0


def build_brief(database: sqlite3.Connection, *, days: int) -> dict[str, RepoBrief]:
    """Every posted review in the window, followed through the PR's later
    incremental re-reviews."""

    runs = [r for r in _runs(database, _since(days)) if r["outcome"] == "posted"]
    by_id = {run["run_id"]: run for run in runs}
    #: (run_id, finding id) -> its fate in the PR's next re-review.
    fate: dict[tuple[str, str], str] = {}
    briefs: dict[str, RepoBrief] = {}
    for run in runs:
        brief = briefs.setdefault(run["repo"], RepoBrief(run["repo"]))
        coverage = _json(run["coverage_json"], {})
        scope = coverage.get("review_scope") or {}
        mode = str(scope.get("mode") or "unknown")
        brief.reviews[mode] += 1
        for call in _json(run["calls_json"], []):
            if (
                isinstance(call, dict)
                and call.get("role") == "reviewer"
                and call.get("outcome") == "ok"
            ):
                tokens = (call.get("usage") or {}).get("input_tokens")
                if isinstance(tokens, int) and tokens:
                    brief.reviewer_input[mode].append(tokens)
        for dropped in coverage.get("dropped") or ():
            if isinstance(dropped, dict) and dropped.get("source") == "verifier":
                category = str(dropped.get("category") or "unknown")
                brief.categories[category].refuted += 1
                brief.refuted.append(
                    (
                        category,
                        str(dropped.get("title") or ""),
                        int(run["pr_number"]),
                        str(dropped.get("reason") or "")[:200],
                    )
                )
        prior_run = scope.get("prior_run_id")
        if mode == "incremental" and prior_run:
            for outcome in scope.get("prior_outcomes") or ():
                if isinstance(outcome, dict) and outcome.get("id"):
                    fate[(prior_run, str(outcome["id"]))] = (
                        f"{outcome.get('status')}|{outcome.get('note') or ''}"
                    )
            brief.unreported_prior += len(scope.get("unreported_prior") or ())
        changed = set(scope.get("changed_files") or ()) | set(
            scope.get("changed_skipped") or ()
        )
        for item in _json(run["findings_json"], []):
            finding = finding_from_json(item) if isinstance(item, dict) else None
            if finding is None or not finding.id.startswith("F"):
                continue
            stats = brief.categories[finding.category]
            if finding.prior_id is None:
                stats.published += 1
                cited = evidence_files(finding)
                if mode == "incremental" and cited and not cited & changed:
                    stats.missed_earlier += 1
                    brief.missed.append(
                        (finding.category, finding.title, int(run["pr_number"]))
                    )
    # Follow each newly raised finding to its last known fate.
    for run in runs:
        for item in _json(run["findings_json"], []):
            finding = finding_from_json(item) if isinstance(item, dict) else None
            if finding is None or not finding.id.startswith("F") or finding.prior_id:
                continue
            stats = briefs[run["repo"]].categories[finding.category]
            status, note = _follow(fate, by_id, runs, run["run_id"], finding.id)
            if status == "resolved":
                stats.resolved += 1
            elif status == "obsolete":
                stats.obsolete += 1
                briefs[run["repo"]].withdrawn.append(
                    (finding.category, finding.title, int(run["pr_number"]), note)
                )
            elif status == "still-open":
                stats.still_open += 1
            else:
                stats.unfollowed += 1
    return briefs


def _follow(
    fate: Mapping[tuple[str, str], str],
    by_id: Mapping[str, Mapping[str, Any]],
    runs: list[dict[str, Any]],
    run_id: str,
    finding_id: str,
) -> tuple[str | None, str]:
    """A finding's fate, following ``still-open`` through each later
    re-review (where it carries a new id and ``prior_id``)."""

    seen: set[tuple[str, str]] = set()
    status: str | None = None
    note = ""
    key = (run_id, finding_id)
    while key in fate and key not in seen:
        seen.add(key)
        status, _, note = fate[key].partition("|")
        if status != "still-open":
            break
        successor = _successor(runs, key)
        if successor is None:
            break
        key = successor
    return status, note


def _successor(
    runs: list[dict[str, Any]], key: tuple[str, str]
) -> tuple[str, str] | None:
    run_id, finding_id = key
    for run in runs:
        scope = _json(run["coverage_json"], {}).get("review_scope") or {}
        if scope.get("prior_run_id") != run_id:
            continue
        for item in _json(run["findings_json"], []):
            if isinstance(item, dict) and item.get("prior_id") == finding_id:
                return run["run_id"], str(item.get("id"))
    return None


def _rate(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def _median_m(values: list[int]) -> str:
    if not values:
        return "—"
    ordered = sorted(values)
    return f"{ordered[len(ordered) // 2] / 1e6:.2f}M"


def brief_markdown(briefs: Mapping[str, RepoBrief], *, days: int, now: str) -> str:
    lines = [
        f"# PR review calibration brief — {now[:10]} (last {days} days)",
        "",
        "Machine observations from `switchboard pr-review learn`, for the weekly "
        "calibration audit (decisions 005, 009). Nothing here is adjudicated: "
        "a withdrawn finding is the reviewer's own later judgement, a missed "
        "one is a new finding in code the earlier round already saw.",
        "",
        "Columns: **acted on** = resolved ÷ (resolved + withdrawn), the share "
        "of decided findings the author actually fixed.",
    ]
    for repo, brief in sorted(briefs.items()):
        reviews = ", ".join(f"{n} {mode}" for mode, n in sorted(brief.reviews.items()))
        tokens = ", ".join(
            f"{mode} {_median_m(values)}"
            for mode, values in sorted(brief.reviewer_input.items())
        )
        lines += [
            "",
            f"## {repo}",
            "",
            f"Posted reviews: {reviews or 'none'}. Median reviewer input per "
            f"review: {tokens or '—'}.",
        ]
        if brief.unreported_prior:
            lines.append(
                f"Earlier findings a re-review did not report on: "
                f"{brief.unreported_prior} (prompt-following gap)."
            )
        lines += [
            "",
            "| category | raised | resolved | withdrawn | still open | not "
            "followed | refuted pre-post | missed earlier | acted on |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for category, stats in sorted(
            brief.categories.items(), key=lambda kv: -kv[1].published
        ):
            lines.append(
                f"| {category} | {stats.published} | {stats.resolved} | "
                f"{stats.obsolete} | {stats.still_open} | {stats.unfollowed} | "
                f"{stats.refuted} | {stats.missed_earlier} | "
                f"{_rate(stats.acted_on_rate)} |"
            )
        candidates = _calibration_candidates(brief)
        if candidates:
            lines += ["", "### Where calibration could help", *candidates]
        for label, items in (
            ("Withdrawn by a later re-review", brief.withdrawn),
            ("Refuted by the verifier", brief.refuted),
        ):
            if items:
                lines += ["", f"### {label}"]
                lines += [
                    f"- #{pr} · {category} · {title}" + (f" — {why}" if why else "")
                    for category, title, pr, why in items[:25]
                ]
        if brief.missed:
            lines += ["", "### Raised late (code unchanged since the earlier round)"]
            lines += [
                f"- #{pr} · {category} · {title}"
                for category, title, pr in brief.missed[:25]
            ]
    return "\n".join(lines) + "\n"


def _calibration_candidates(brief: RepoBrief) -> list[str]:
    """Plain pointers for the audit; it decides what (if anything) to edit."""

    out: list[str] = []
    for category, stats in sorted(brief.categories.items()):
        if category == "unknown":
            # Refutations recorded before the category was stored.
            continue
        decided = stats.resolved + stats.obsolete
        if stats.obsolete and decided and stats.obsolete / decided >= 0.5:
            out.append(
                f"- **{category}**: {stats.obsolete} of {decided} decided findings "
                "were withdrawn later. Candidate for a calibration example of what "
                "not to raise."
            )
        if stats.refuted and stats.refuted >= max(2, stats.published):
            out.append(
                f"- **{category}**: the verifier refuted {stats.refuted} candidate(s) "
                f"against {stats.published} raised. The reviewer over-generates here "
                "(each refutation is a paid verifier call)."
            )
        if stats.missed_earlier:
            out.append(
                f"- **{category}**: {stats.missed_earlier} finding(s) raised only on a "
                "later round in unchanged code. Candidate for a checklist item."
            )
    return out


def brief_json(briefs: Mapping[str, RepoBrief]) -> dict[str, Any]:
    return {
        repo: {
            "reviews": dict(brief.reviews),
            "median_reviewer_input": {
                mode: sorted(values)[len(values) // 2] if values else None
                for mode, values in brief.reviewer_input.items()
            },
            "unreported_prior": brief.unreported_prior,
            "categories": {
                category: {
                    **stats.__dict__,
                    "acted_on_rate": stats.acted_on_rate,
                }
                for category, stats in brief.categories.items()
            },
            "withdrawn": [list(item) for item in brief.withdrawn],
            "refuted": [list(item) for item in brief.refuted],
            "missed": [list(item) for item in brief.missed],
        }
        for repo, brief in briefs.items()
    }

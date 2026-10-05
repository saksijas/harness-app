"""Plain data for M4b stack reviews (M4b spec §1.2). No IO here.

Every wave-1 module (urls, github_read, snapshot, verdicts, prompts, export,
records, transitions) imports its shapes from here, so they never import each
other for a type."""

from dataclasses import dataclass, field
from typing import Any

from switchboard.core.worktrees import FileChange

REFUSAL_KINDS = (
    "bad_url", "too_many", "duplicate", "mixed_repos", "not_registered",
    "ambiguous_repo", "repo_guard", "github_off", "persona", "not_open",
    "wrong_order", "not_a_stack", "fork_below_top", "ref_lag", "not_restacked",
    "empty_pr", "moved_while_reading", "github_error", "git_error",
    "not_draft", "running", "not_found",
    # M4b drift ruling S2: a fetched range whose objects fail M4's
    # verify_objects (a planted loose object), or a shallow repository.
    "bad_objects", "shallow_repo",
)  # fmt: skip
CONFLICT_KINDS = ("not_draft", "running")  # the API answers 409 for these


class StackRefused(Exception):
    """A stack request Core will not run. Nothing was written."""

    def __init__(
        self,
        kind: str,
        reason: str,
        fix: str = "",
        suggestion: tuple[int, ...] | None = None,
        *,
        pr: int | None = None,
    ) -> None:
        # Explicit (not `assert`): `python -O` must not let a typo through.
        if kind not in REFUSAL_KINDS:
            raise AssertionError(f"unknown refusal kind {kind!r}")
        super().__init__(f"{reason}; fix: {fix}" if fix else reason)
        self.kind, self.reason, self.fix = kind, reason, fix
        self.suggestion = suggestion
        # M4b final fix 7: the PR a `not_open` refusal names (not in the
        # detail; start and rerun suggest the list without it).
        self.pr = pr

    def to_detail(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "fix": self.fix,
            "suggested_order": list(self.suggestion) if self.suggestion else None,
        }


@dataclass(frozen=True)
class PrRef:
    owner: str
    name: str
    number: int
    url: str  # canonical: https://github.com/<owner>/<name>/pull/<number>

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class PrMeta:
    """`gh pr view` of one PR, parsed strictly (github_read.parse_meta)."""

    number: int
    url: str
    title: str
    author: str
    state: str  # OPEN | CLOSED | MERGED
    is_draft: bool
    is_cross_repo: bool
    base_ref: str
    head_ref: str
    head_sha: str
    body: str


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str


@dataclass(frozen=True)
class SnapshotPr:
    position: int  # 1 = bottom
    meta: PrMeta
    base_sha: str  # tip of meta.base_ref when fetched
    diff_base_sha: str
    commits: tuple[Commit, ...]
    commits_total: int
    files: tuple[FileChange, ...]
    files_total: int
    insertions: int
    deletions: int
    agent_config_paths: tuple[str, ...]

    @property
    def number(self) -> int:
        return self.meta.number

    @property
    def head_sha(self) -> str:
        return self.meta.head_sha


@dataclass(frozen=True)
class TakenSnapshot:
    id: str
    repo_slug: str
    prs: tuple[SnapshotPr, ...]
    base_ref: str
    base_sha: str
    combined_base_sha: str
    top_head_sha: str
    agent_config_paths: tuple[str, ...]
    digest: str
    # M4b final fix C1: merge-base(the fetched default branch, the combined
    # base): where the review checklist is read (never an untrusted base).
    trusted_base_sha: str | None = None


@dataclass(frozen=True)
class StackReviewRow:
    id: str
    repo: str
    repo_slug: str
    prs: tuple[dict[str, Any], ...]  # [{"number", "url"}] in the operator's order
    personas: dict[str, str]  # {"pr": id, "stack": id}
    draft_task_id: str | None
    created_by: str
    created_via: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SnapshotRow:
    id: str
    review_id: str
    seq: int
    task_id: str
    workflow_id: str
    digest: str
    base_ref: str
    base_sha: str
    combined_base_sha: str
    top_head_sha: str
    agent_config_paths: tuple[str, ...]
    freshness: str  # current | stale | unknown
    changes: tuple[dict[str, Any], ...]  # freshness_json
    checked_at: str | None
    notified_at: str | None
    superseded_by: str | None
    taken_at: str
    trusted_base_sha: str | None = None  # M4b final fix C1 (migration 7)


@dataclass(frozen=True)
class SnapshotPrRow:
    snapshot_id: str
    position: int
    number: int
    url: str
    title: str
    author: str
    state: str
    is_draft: bool
    is_cross_repo: bool
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    diff_base_sha: str
    commits: tuple[Commit, ...]
    commits_total: int
    files: tuple[dict[str, Any], ...]  # {"path", "added", "deleted"}
    files_total: int
    insertions: int
    deletions: int
    agent_config_paths: tuple[str, ...]
    body_excerpt: str


@dataclass(frozen=True)
class FindingRow:
    id: str
    snapshot_id: str
    step_id: str
    output_id: str
    ref: str
    kind: str  # packet | note
    scope: str  # pr | stack
    pr_number: int | None
    prs: tuple[int, ...]
    commit_sha: str | None
    reviewed_sha: str
    severity: str | None
    file: str | None
    line_start: int | None
    line_end: int | None
    summary_plain: str
    body: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class StepVerdict:
    """One accepted stack verdict, for display (from step_outputs.body_json)."""

    step_id: str
    scope: str
    pr_number: int | None
    verdict: str
    summary_plain: str


@dataclass(frozen=True)
class StackView:
    review: StackReviewRow
    snapshot: SnapshotRow | None
    prs: tuple[SnapshotPrRow, ...]
    findings: tuple[FindingRow, ...]
    verdicts: tuple[StepVerdict, ...]
    workflow_status: str | None
    # "pr:12" / "stack" -> the step's state
    step_states: dict[str, str] = field(default_factory=dict)
    history: tuple[SnapshotRow, ...] = ()
    persona_label: str = ""

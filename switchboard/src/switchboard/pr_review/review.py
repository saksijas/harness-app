"""One review, end to end, without touching the journal.

PR read -> release -> dedup -> pinned checkout -> pipeline (stages 0-5) ->
closure audit (stage 6) -> final status (stage 7) -> render -> output guard.
The caller (:mod:`switchboard.pr_review.worker`) records the outcome
and enqueues the effects. Nothing here posts anything.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from switchboard.pr_review.closure import (
    ClosureInputError,
    closure_audit,
    closure_findings,
)
from switchboard.pr_review.config import ExecutionProfile, PrReviewConfig
from switchboard.pr_review.findings import Finding
from switchboard.pr_review.github import (
    GhGitHub,
    GitHubError,
    PrRef,
    PullRequest,
    SignOff,
    is_signoff,
)
from switchboard.pr_review.guard import guard_output
from switchboard.pr_review.knowledge import (
    PROMPTS_DIR,
    code_hash,
    load_knowledge,
    release_id,
    rules_digest,
)
from switchboard.pr_review.pipeline import (
    CallRecord,
    PipelineResult,
    ReviewerFailed,
    run_pipeline,
)
from switchboard.pr_review.render import (
    ReviewDraft,
    ReviewView,
    parse_head_marker,
    render_review,
)
from switchboard.pr_review.rereview import (
    PriorReview,
    full_reason,
    knowledge_key,
    outcomes_summary,
    prior_findings,
)
from switchboard.pr_review.sessions import Session
from switchboard.pr_review.status import escalation_triggers, final_status
from switchboard.pr_review.triage import parse_numstat  # 079
from switchboard.pr_review.workspace import (
    Checkout,
    WorkspaceError,
    Workspaces,
    is_reachable_from,
)
from switchboard.wiki.select import Block  # 079

#: ``closed``: the PR was merged or closed before its turn came: nothing is
#: reviewed (a review of finished work only spends model quota).
#: ``repost``: this release already finished a review of this head whose
#: GitHub post failed; it is posted again instead of reviewing again.
Outcome = Literal["ready", "duplicate", "blocked", "failed", "closed", "repost"]


@dataclass
class ReviewOutcome:
    outcome: Outcome
    #: Whether a retry could succeed (a failed model call or fetch) or not
    #: (an empty diff, a guard block).
    retryable: bool
    detail: str
    pr: PullRequest | None = None
    release: str | None = None
    profile_id: str | None = None
    profile_hash: str | None = None
    prompts_hash: str | None = None
    code: str | None = None
    merge_base: str | None = None
    final_status: str | None = None
    status_reasons: tuple[str, ...] = ()
    findings: tuple[Finding, ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    calls: list[CallRecord] = field(default_factory=list)
    draft: ReviewDraft | None = None
    duplicate_url: str | None = None
    #: ``repost``: the failed GitHub post effect to send again.
    repost_effect: str | None = None
    #: Every reviewer login was at its usage limit: Slack hears only that
    #: reviews are unavailable, ``detail`` keeps which logins and until when.
    unavailable: bool = False
    #: ``unavailable``: the soonest a held login frees itself
    #: (``AllLoginsHeld.earliest_reset``), or None when none will.
    available_at: datetime | None = None

    @property
    def head_sha(self) -> str | None:
        return self.pr.head_sha if self.pr else None


def _usage_line(result: PipelineResult) -> str:
    providers = sorted({call.provider for call in result.calls})
    tokens = sum(
        call.usage.total_input_tokens + (call.usage.output_tokens or 0)
        for call in result.calls
    )
    cached = sum(call.usage.cached_input_tokens or 0 for call in result.calls)
    # Which logins actually ran the calls (a failover moves a call to
    # another account; the body says so).
    accounts = list(
        dict.fromkeys(
            call.account
            for call in result.calls
            if call.outcome == "ok" and call.account
        )
    )
    ran_on = f" ({', '.join(accounts)})" if accounts else ""
    parts = [
        f"{len(result.calls)} model call(s) on {'+'.join(providers) or 'none'}{ran_on}"
    ]
    if any(call.usage.cost_usd is not None for call in result.calls):
        parts.append(f"≈${result.cost_usd:.2f} API-equivalent")
    if tokens:
        parts.append(f"{tokens:,} tokens" + (f" ({cached:,} cached)" if cached else ""))
    if not result.usage_known:
        parts.append("usage partly unknown")
    return " · ".join(parts)


def _scope_note(
    prior: PriorReview | None,
    result: PipelineResult,
    reason: str | None,
    previous: Mapping[str, Any] | None,
) -> str | None:
    """The body's one line on what this review covered."""

    if prior is not None:
        link = f"[previous review]({prior.url})" if prior.url else "previous review"
        delta = prior.delta
        total = len(delta.changed_files) + len(delta.unchanged_files)
        carried = (
            f" {len(result.carried)} still-open finding(s) kept their earlier "
            "verification (nothing they cite changed)."
            if result.carried
            else ""
        )
        return (
            f"Incremental re-review since `{prior.short_head}` ({link}): "
            f"{len(delta.changed_files)} of {total} PR file(s) changed and were "
            "reviewed in full; the rest were re-read only where the changes reach "
            f"them. Previous findings: {outcomes_summary(result.prior_outcomes)}."
            f"{carried} Say `re-review full` for a review of the whole PR."
        )
    if previous is not None and reason:
        return f"Full review: {reason}."
    return None


def _scope_record(
    prior: PriorReview | None, result: PipelineResult, reason: str | None
) -> dict[str, Any]:
    """``coverage_json.review_scope``: the record an audit (and
    ``pr-review learn``) reads back."""

    if prior is None:
        return {"mode": "full", "reason": reason}
    delta = prior.delta
    return {
        "mode": "incremental",
        "prior_run_id": prior.run_id,
        "prior_head": prior.head_sha,
        "changed_files": list(delta.changed_files),
        "changed_skipped": list(delta.changed_skipped),
        "unchanged_files": len(delta.unchanged_files),
        "linear": delta.linear,
        "base_moved": delta.base_moved,
        "prior_outcomes": [o.to_json() for o in result.prior_outcomes],
        "unreported_prior": sorted(
            {f.id for f in prior.findings} - {o.id for o in result.prior_outcomes}
        ),
        "carried": list(result.carried),
    }


def _git_bytes(checkout: Checkout, *args: str) -> bytes | None:
    shown = subprocess.run(
        ["git", *args], cwd=checkout.dir, capture_output=True, check=False
    )
    return shown.stdout if shown.returncode == 0 else None


def _repository_path(raw: str) -> str | None:
    """``raw`` as a normalized repository-relative path, or ``None`` when it
    is absolute or climbs out of the repository (``..``)."""

    text = raw.strip()
    if not text or text.startswith("/") or "\\" in text or "\0" in text:
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


#: How many symlinks one context path may follow at the merge base.
_MAX_LINKS = 8


def _context_blob(checkout: Checkout, relative: str) -> tuple[bytes | None, str]:
    """The file at ``relative`` at the merge base, following committed
    symlinks only while they stay inside the repository. ``(None, why)``
    when it is missing or a link leaves the checkout."""

    path = relative
    for _ in range(_MAX_LINKS + 1):
        listing = _git_bytes(checkout, "ls-tree", "-z", checkout.merge_base, "--", path)
        if not listing:
            return None, "does not exist at the merge base"
        mode = listing.split(b" ", 1)[0]
        if mode != b"120000":
            if mode not in (b"100644", b"100755"):
                return None, "is not a file at the merge base"
            return _git_bytes(checkout, "show", f"{checkout.merge_base}:{path}"), ""
        target = _git_bytes(checkout, "show", f"{checkout.merge_base}:{path}")
        if target is None:
            return None, "does not exist at the merge base"
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        joined = os.path.normpath(
            os.path.join(parent, target.decode("utf-8", "replace"))
        )
        resolved = None if os.path.isabs(joined) else _repository_path(joined)
        if resolved is None:
            return None, "is a symlink out of the repository"
        path = resolved
    return None, "is a symlink loop"


def _materialize_context(
    checkout: Checkout, paths: tuple[str, ...]
) -> tuple[list[Path], list[str]]:
    """Requester-named repo paths, read at the merge base (never the head).

    A requester (a Slack user) names them, so a path must stay inside the
    repository: an absolute path, a ``..`` step, or a committed symlink that
    resolves outside the checkout is refused with a note, never read."""

    found: list[Path] = []
    missing: list[str] = []
    root = (checkout.inputs_dir / "context").resolve()
    for raw in paths:
        relative = _repository_path(raw)
        if relative is None:
            missing.append(f"context path {raw!r} refused (not a repository path)")
            continue
        content, why = _context_blob(checkout, relative)
        if content is None:
            if "symlink" in why:
                missing.append(f"context path {raw!r} refused ({why})")
            else:
                missing.append(f"context path {relative} {why}")
            continue
        destination = checkout.inputs_dir / "context" / relative
        if not destination.resolve().is_relative_to(root):
            missing.append(f"context path {raw!r} refused (not a repository path)")
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        found.append(destination)
    return found, missing


# 079
def _wiki_block(
    config: PrReviewConfig,
    state_dir: Path,
    repo_full: str,
    pr: PullRequest,
    checkout: Checkout,
) -> Block | None:
    """The reviewer-wiki pages for this PR, or None with the flag off."""
    if not config.wiki:
        return None
    from switchboard.wiki import select, store

    try:
        diff = checkout.diff_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        diff = ""
    return select.for_review(
        store.wiki_dir(state_dir),
        repo=repo_full,
        files=[f.path for f in parse_numstat(checkout.numstat)],
        title=pr.title,
        body=pr.body,
        diff=diff,
    )


# end 079


def load_signoffs(github: Any, ref: PrRef) -> tuple[SignOff, ...]:
    """Comments and review bodies that carry a sign-off phrase, oldest first.

    A sizer sign-off must be a human's hand-written comment (jo-loans
    checklist); the reviewer only sees the PR's text, so it is handed these.
    A read failure leaves them empty: the checklist then treats the
    sign-off as absent, which is the safe side.
    """

    found: list[SignOff] = []
    readers = (
        getattr(github, "reviews", None),
        getattr(github, "issue_comments", None),
    )
    for read in readers:
        if read is None:
            continue
        try:
            items = read(ref)
        except GitHubError:
            continue
        found.extend(
            SignOff(author=item.author, url=item.url, body=item.body)
            for item in items
            if is_signoff(item.body)
        )
    return tuple(found)


def run_review(
    *,
    config: PrReviewConfig,
    state_dir: Path,
    ref: PrRef,
    requester_label: str,
    profile_id: str,
    profile: ExecutionProfile,
    sessions: Callable[[str], Session],
    github: GhGitHub,
    workspaces: Workspaces,
    scratch_dir: Path,
    lifecycle: Mapping[str, Any],
    context_paths: tuple[str, ...] = (),
    already_posted: Callable[[str, str | None], str | None] = lambda head, rel: None,
    force: bool = False,
    previous_review: Callable[[str], Mapping[str, Any] | None] = lambda head: None,
    scope: str = "auto",
    unposted_review: Callable[[str, str], str | None] = lambda head, rel: None,
    prompts_root: Path = PROMPTS_DIR,
    replay: bool = False,
    guidance_ref: str | None = None,
) -> ReviewOutcome:
    """``previous_review(head)`` is the PR's latest posted review of another
    head (``PrReviewStore.previous_review``): the base of an incremental
    re-review. ``scope="full"`` reviews the whole PR regardless."""
    repo_full = config.serves(ref.owner, ref.repo)
    if repo_full is None:
        return ReviewOutcome(
            "failed", False, f"{ref.full_name} is not a served repository"
        )
    owner, repo_name = repo_full.split("/", 1)
    ref = PrRef(owner, repo_name, ref.number)
    rules = config.rules_for(repo_full)
    try:
        knowledge = load_knowledge(state_dir, repo_name, prompts_root=prompts_root)
    except ValueError as error:
        return ReviewOutcome("failed", False, str(error))
    code = code_hash()
    profile_hash = profile.digest(profile_id)
    release = release_id(
        code=code,
        prompts=knowledge.prompts_hash,
        profile=profile_hash,
        rules=rules_digest(rules),
    )
    base = {
        "release": release,
        "profile_id": profile_id,
        "profile_hash": profile_hash,
        "prompts_hash": knowledge.prompts_hash,
        "code": code,
    }
    try:
        pr = github.pull(ref)
        poster = github.viewer()
    except GitHubError as error:
        return ReviewOutcome("failed", True, f"GitHub read failed: {error}", **base)

    # ``replay`` (dry runs only, see ``cli._run``) reviews a merged PR's final
    # head, so a rule change can be replayed on the PR a QA defect came from.
    if pr.state in ("merged", "closed") and not replay:
        return ReviewOutcome(
            "closed", False, f"the PR is {pr.state}: not reviewed", pr=pr, **base
        )

    # A head already reviewed is not reviewed again unless someone asked for
    # it (``re-review`` / ``--force``); even then, never twice by one release.
    local = already_posted(pr.head_sha, release if force else None)
    if local:
        return ReviewOutcome(
            "duplicate", False, "already reviewed", pr=pr, duplicate_url=local, **base
        )
    try:
        for existing in github.reviews(ref):
            # 077 F15: only a review the posting login wrote counts; a marker
            # anyone else pasted (the PR's author) must not suppress a review.
            if existing.author != poster:
                continue
            marker = parse_head_marker(existing.body)
            if (
                marker is not None
                and marker[0] == pr.head_sha
                and (not force or marker[1] == release)
            ):
                return ReviewOutcome(
                    "duplicate",
                    False,
                    "already reviewed",
                    pr=pr,
                    duplicate_url=existing.url or ref.url,
                    **base,
                )
        # A finished review of this head by this release whose post failed
        # is posted again: reviewing again would only spend the quota twice.
        unposted = unposted_review(pr.head_sha, release)
        if unposted is not None:
            return ReviewOutcome(
                "repost",
                False,
                "a finished review of this head is posted again",
                pr=pr,
                repost_effect=unposted,
                **base,
            )
        files = github.files(ref)
    except GitHubError as error:
        return ReviewOutcome(
            "failed", True, f"GitHub read failed: {error}", pr=pr, **base
        )

    try:
        checkout = workspaces.checkout(
            pr,
            scratch_dir,
            rules.guidance_paths,
            lifecycle=lifecycle,
            guidance_ref=guidance_ref if replay else None,
        )
    except WorkspaceError as error:
        workspaces.dispose(pr, scratch_dir)
        retryable = "is empty" not in str(error)
        return ReviewOutcome(
            "failed", retryable, f"checkout failed: {error}", pr=pr, **base
        )
    try:
        context_files, context_missing = _materialize_context(checkout, context_paths)
        key = knowledge_key(knowledge.prompts_hash, rules_digest(rules))
        previous = previous_review(pr.head_sha)
        reason = full_reason(scope=scope, previous=previous, key=key)
        prior: PriorReview | None = None
        if reason is None and previous is not None:
            delta = (
                workspaces.prior_delta(
                    pr, checkout, str(previous["head_sha"]), str(previous["merge_base"])
                )
                if previous.get("merge_base")
                else None
            )
            if delta is None:
                reason = "the previous review's head can no longer be read"
            else:
                prior = PriorReview(
                    run_id=str(previous["run_id"]),
                    head_sha=str(previous["head_sha"]),
                    url=previous.get("github_review_url"),
                    final_status=previous.get("final_status"),
                    findings=prior_findings(previous.get("findings_json")),
                    delta=delta,
                )
        # 079: the committed wiki pages picked for this PR (flag off: none read)
        wiki = _wiki_block(config, state_dir, repo_full, pr, checkout)
        # end 079
        pr = replace(pr, signoffs=load_signoffs(github, ref))
        try:
            result = run_pipeline(
                repo_name=repo_name,
                pr=pr,
                checkout=checkout,
                knowledge=knowledge,
                profile=profile,
                sessions=sessions,
                limits=config.limits,
                postfilter=config.postfilter,  # 080
                wiki=wiki.text if wiki is not None else "",  # 079
                context_files=tuple(context_files),
                rules=rules,
                prior=prior,
            )
        except ReviewerFailed as error:
            return ReviewOutcome(
                "failed",
                True,
                f"reviewer failed: {error}",
                pr=pr,
                merge_base=checkout.merge_base,
                calls=error.calls,
                unavailable=error.unavailable,
                available_at=getattr(error.__cause__, "earliest_reset", None),
                **base,
            )
        findings = list(result.findings)
        not_verified = [*context_missing, *result.not_verified]
        closure_unavailable = False
        try:
            inputs = github.closure_inputs(ref)
            audit = closure_audit(
                inputs,
                author=pr.author,
                is_reachable=is_reachable_from(checkout.dir, checkout.head_sha),
            )
            findings = [*closure_findings(audit), *findings]
            not_verified += audit.not_verified
        except (GitHubError, ClosureInputError, WorkspaceError) as error:
            # Never read a failed fetch as "no open findings".
            not_verified.append(f"closure audit unavailable: {error}")
            closure_unavailable = True
        escalation = rules.escalation
        triggers = escalation_triggers(
            findings=tuple(findings),
            escalations=result.escalations,
            design_drift_findings=(
                escalation.design_drift_findings if escalation else None
            ),
        )
        status, reasons = final_status(
            escalations=triggers,
            findings=tuple(findings),
            model_verdict=result.model_verdict,
            not_verified=tuple(not_verified),
            cost_known=result.usage_known,
            unverified_blocking=tuple(result.unverified_blocking),
            closure_unavailable=closure_unavailable,
        )
        view = ReviewView(
            premise=result.premise,
            final_status=status,
            status_reasons=reasons,
            escalations=triggers,
            escalate_to=escalation.owners if escalation else (),
            findings=tuple(findings),
            not_verified=tuple(not_verified),
            debt_added=result.debt_added,
            debt_removed=result.debt_removed,
            dead_code=result.dead_code,
            reviewed_lines=result.triage.reviewed_lines,
            passes=result.triage.passes,
            refuted=sum(1 for d in result.dropped if d.get("source") == "verifier"),
            usage_line=_usage_line(result),
            scope_note=_scope_note(prior, result, reason, previous),
            prior_outcomes=tuple(
                f"{o.id}: {o.status}" + (f" — {o.note}" if o.note else "")
                for o in result.prior_outcomes
            ),
        )
        draft = render_review(
            view=view,
            pr=pr,
            files=files,
            requester=requester_label,
            poster=poster,
            release=release,
            profile_id=profile_id,
        )
        coverage = {
            "not_verified": not_verified,
            "dropped": result.dropped,
            "closure_unavailable": closure_unavailable,
            "removed_instruction_files": list(checkout.removed_instruction_files),
            "reviewed_lines": result.triage.reviewed_lines,
            "passes": list(result.triage.passes),
            "usage_known": result.usage_known,
            "knowledge_key": key,
            "review_scope": _scope_record(prior, result, reason),
        }
        if wiki is not None:  # 079: only with pr-review.yaml `wiki: true`
            coverage["wiki"] = list(wiki.injected)
        outcome = ReviewOutcome(
            "ready",
            False,
            f"{len(findings)} finding(s) · {status}",
            pr=pr,
            merge_base=checkout.merge_base,
            final_status=status,
            status_reasons=reasons,
            findings=tuple(findings),
            coverage=coverage,
            calls=result.calls,
            draft=draft,
            **base,
        )
        matches = guard_output(
            [
                ("body", draft.body_without_inline),
                *(
                    (f"comment:{c['path']}:{c['line']}", str(c["body"]))
                    for c in draft.comments
                ),
            ]
        )
        if matches:
            outcome.outcome = "blocked"
            outcome.detail = "output guard blocked posting: " + ", ".join(
                sorted({f"{m.kind} in {m.location}" for m in matches})
            )
            outcome.coverage["guard"] = [m.__dict__ for m in matches]
        return outcome
    finally:
        workspaces.dispose(pr, scratch_dir)

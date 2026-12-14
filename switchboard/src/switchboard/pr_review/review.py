"""One review, end to end, without touching the journal.

PR read -> release -> dedup -> pinned checkout -> pipeline (stages 0-5) ->
closure audit (stage 6) -> final status (stage 7) -> render -> output guard.
The caller (:mod:`switchboard.pr_review.worker`) records the outcome
and enqueues the effects. Nothing here posts anything.
"""

from __future__ import annotations

import json
import os
import shutil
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
from switchboard.pr_review.gatecheck import (
    GATE_CHECK_SCHEMA,
    gate_check_prompt,
    human_reviews,
    load_tag_facts,
    normalize_gate_check,
    open_set,
    recheck_release,
    scratch_dirs,
)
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
    Knowledge,
    code_hash,
    load_knowledge,
    release_id,
    rules_digest,
)
from switchboard.pr_review.markers import is_agent_body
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
    render_gate_recheck,
    render_review,
)
from switchboard.pr_review.rereview import (
    PriorReview,
    finding_from_json,
    full_reason,
    knowledge_key,
    outcomes_summary,
    prior_findings,
)
from switchboard.pr_review.sessions import (
    Session,
    SessionFailed,
    SessionInput,
    Usage,
    UsageLimited,
)
from switchboard.pr_review.status import (
    Gate,
    canonical_status,
    escalation_triggers,
    final_status,
    gates,
    is_requested,
)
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
#: ``gates-unchanged``: a gate re-check found every gate as the last check
#: left it; nothing is posted.
Outcome = Literal[
    "ready", "duplicate", "blocked", "failed", "closed", "repost", "gates-unchanged"
]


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
    #: A gate re-check: the gates still open after it.
    open_gates: tuple[Gate, ...] = ()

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


def load_reviewers(github: Any, ref: PrRef, author: str) -> tuple[str, ...]:
    """Logins that reviewed the PR as a person: not its author, and not this
    bot (whose reviews carry the head marker, either spelling). A read
    failure gives none, so every gate reads as not requested -- the side
    that prompts a ping."""

    read = getattr(github, "reviews", None)
    if read is None:
        return ()
    try:
        items = read(ref)
    except GitHubError:
        return ()
    return tuple(
        dict.fromkeys(
            item.author
            for item in items
            if item.author.lower() != author.lower() and not is_agent_body(item.body)
        )
    )


#: A gate re-check reads no code: a few minutes is plenty.
GATE_CHECK_TIMEOUT_SECONDS = 5 * 60


def _coverage(run: Mapping[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(run.get("coverage_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def stored_gates(run: Mapping[str, Any]) -> tuple[Gate, ...]:
    """The gates of a stored run's full review (a re-check keeps them)."""

    return tuple(
        gate
        for gate in (Gate.from_json(item) for item in _coverage(run).get("gates") or ())
        if gate is not None
    )


def is_gated_run(run: Mapping[str, Any]) -> bool:
    """A posted run whose status is ``gated`` and that stored its gates (a
    run from before gates were stored is reviewed as before)."""

    return canonical_status(run.get("final_status")) == "gated" and bool(
        stored_gates(run)
    )


def gate_recheck(
    *,
    latest: Mapping[str, Any],
    pr: PullRequest,
    ref: PrRef,
    github: Any,
    sessions: Callable[[str], Session],
    profile: ExecutionProfile,
    knowledge: Knowledge,
    repo_name: str,
    requester_label: str,
    poster: str,
    escalate_to: tuple[str, ...],
    scratch_dir: Path,
    base: dict[str, Any],
    max_turns: int,
) -> ReviewOutcome:
    """Check a gated head's gates again: no checkout, no reviewer, no new
    findings (:mod:`switchboard.pr_review.gatecheck`). Posts only when a gate
    changed since the last check."""

    gates_then = stored_gates(latest)
    coverage_then = _coverage(latest)
    try:
        reviews = human_reviews(getattr(github, "reviews", None), ref)
        comments = tuple(
            c
            for c in github.issue_comments(ref)
            if is_signoff(c.body) and not is_agent_body(c.body)
        )
    except GitHubError as error:
        return ReviewOutcome(
            "failed", True, f"GitHub read failed: {error}", pr=pr, **base
        )
    pr = replace(
        pr,
        reviewers=tuple(
            dict.fromkeys(
                r.author for r in reviews if r.author.lower() != pr.author.lower()
            )
        ),
    )
    tag_facts = load_tag_facts(github, ref, gates_then)
    dirs = scratch_dirs(scratch_dir / "gate-check")
    session = sessions("verifier")
    try:
        output = session(
            SessionInput(
                cwd=dirs["tree"],
                inputs_dir=dirs["inputs"],
                git_dir=dirs["git"],
                private_dir=dirs["private"],
                prompt=gate_check_prompt(
                    repo_name=repo_name,
                    pr=pr,
                    gates=gates_then,
                    reviews=reviews,
                    comments=comments,
                    tag_facts=tag_facts,
                    checklist=knowledge.repo_checklist,
                    previous_url=latest.get("github_review_url"),
                ),
                schema=GATE_CHECK_SCHEMA,
                model=profile.verifier.model,
                effort=profile.verifier.effort,
                timeout_s=GATE_CHECK_TIMEOUT_SECONDS,
                max_turns=max_turns,
                tools="none",
                label="gate-check",
            )
        )
    except SessionFailed as error:
        call = CallRecord(
            "gate-check",
            session.provider,
            session.account,
            profile.verifier.model,
            None,
            None,
            "failed",
            0,
            error.usage or Usage(known=False),
            str(error)[:300],
        )
        return ReviewOutcome(
            "failed",
            True,
            f"gate re-check failed: {error}",
            pr=pr,
            calls=[call],
            unavailable=isinstance(error, UsageLimited),
            available_at=getattr(error, "earliest_reset", None),
            **base,
        )
    calls = [
        CallRecord(
            "gate-check",
            output.provider or session.provider,
            output.account,
            output.model or profile.verifier.model,
            output.resolved_model,
            None,
            "ok",
            output.duration_ms,
            output.usage,
        )
    ]
    results = tuple(
        replace(r, gate=replace(r.gate, requested=is_requested(r.gate.text, pr.asked)))
        for r in normalize_gate_check(output.raw, gates_then)
    )
    still = tuple(r.gate for r in results if not r.cleared)
    try:
        stored = json.loads(latest.get("findings_json") or "[]")
    except ValueError:
        stored = []
    findings = tuple(
        f
        for f in (
            finding_from_json(item)
            for item in (stored if isinstance(stored, list) else ())
            if isinstance(item, dict)
        )
        if f is not None
    )
    blocking = sum(1 for f in findings if f.severity == "blocking")
    status = "changes-needed" if blocking else "gated" if still else "ready"
    now = open_set(results)
    then = tuple(coverage_then.get("gates_open") or range(1, len(gates_then) + 1))
    cleared = len(gates_then) - len(still)
    reasons = (
        f"gate re-check: {cleared} of {len(gates_then)} gate(s) cleared; no new "
        "review, the findings of the review at this head stand",
        *(
            (
                f"{len(still)} gated item(s): the merge waits on people or events, "
                "not on code",
            )
            if still
            else ()
        ),
    )
    coverage = {
        "review_scope": {
            "mode": "gate-check",
            "prior_run_id": latest.get("run_id"),
        },
        "gates": [g.to_json() for g in gates_then],
        "gates_open": list(now),
        "gate_check": {
            "results": [r.to_json() for r in results],
            "tags": [fact.line() for fact in tag_facts],
        },
        "usage_known": output.usage.known,
    }
    common = {
        "pr": pr,
        "merge_base": latest.get("merge_base"),
        "final_status": status,
        "status_reasons": reasons,
        "findings": findings,
        "coverage": coverage,
        "calls": calls,
        "open_gates": still,
    }
    if tuple(now) == tuple(then):
        return ReviewOutcome(
            "gates-unchanged",
            False,
            f"gate re-check: {len(still)} gate(s) still open, none changed",
            duplicate_url=latest.get("github_review_url"),
            **common,
            **base,
        )
    base = {**base, "release": recheck_release(base["release"], results)}
    draft = render_gate_recheck(
        pr=pr,
        results=results,
        findings=findings,
        final_status=status,
        status_reasons=reasons,
        previous_url=latest.get("github_review_url"),
        escalate_to=escalate_to,
        requester=requester_label,
        poster=poster,
        release=base["release"],
        profile_id=base["profile_id"],
        usage_line=f"1 model call (gate re-check) on {calls[0].provider}",
    )
    outcome = ReviewOutcome(
        "ready",
        False,
        f"gate re-check · {status}",
        draft=draft,
        **common,
        **base,
    )
    matches = guard_output([("body", draft.body_without_inline)])
    if matches:
        outcome.outcome = "blocked"
        outcome.detail = "output guard blocked posting: " + ", ".join(
            sorted({f"{m.kind} in {m.location}" for m in matches})
        )
        outcome.coverage["guard"] = [m.__dict__ for m in matches]
    return outcome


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
    latest_review: Callable[[str], Mapping[str, Any] | None] = lambda head: None,
) -> ReviewOutcome:
    """``previous_review(head)`` is the PR's latest posted review of another
    head (``PrReviewStore.previous_review``): the base of an incremental
    re-review. ``scope="full"`` reviews the whole PR regardless.
    ``latest_review(head)`` is the PR's latest posted review of this head
    (``PrReviewStore.latest_posted``): a ``gated`` one is re-checked for its
    gates (:func:`gate_recheck`) instead of reviewed again."""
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

    # A gated head is not reviewed again: its gates are checked again, and
    # they clear without a new round (``re-review full`` still reviews).
    if scope != "full" and not replay:
        latest = latest_review(pr.head_sha)
        if latest is not None and is_gated_run(latest):
            try:
                return gate_recheck(
                    latest=latest,
                    pr=pr,
                    ref=ref,
                    github=github,
                    sessions=sessions,
                    profile=profile,
                    knowledge=knowledge,
                    repo_name=repo_name,
                    requester_label=requester_label,
                    poster=poster,
                    escalate_to=rules.escalation.owners if rules.escalation else (),
                    scratch_dir=scratch_dir,
                    base=base,
                    max_turns=config.limits.max_turns_per_call,
                )
            finally:
                shutil.rmtree(scratch_dir, ignore_errors=True)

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
        pr = replace(
            pr,
            signoffs=load_signoffs(github, ref),
            reviewers=load_reviewers(github, ref, pr.author),
        )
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
            asked=pr.asked,
        )
        open_gates = gates(
            findings=tuple(findings),
            escalations=triggers,
            not_verified=tuple(not_verified),
            asked=pr.asked,
        )
        view = ReviewView(
            premise=result.premise,
            final_status=status,
            status_reasons=reasons,
            escalations=triggers,
            escalate_to=escalation.owners if escalation else (),
            gates=open_gates,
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
            # What a gate re-check of this head judges again (gatecheck).
            "gates": [g.to_json() for g in open_gates],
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

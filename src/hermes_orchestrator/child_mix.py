"""Child-task inventory and model-mix baseline (INFRA-557, slice 1).

INFRA-557 is "Token S5" of the INFRA-552 token-baseline methodology's
successor line: INFRA-555 built the daily weighted-cost census
(:mod:`hermes_orchestrator.token_census`); this slice classifies WHAT
the census's ``children`` role actually spends its 70%+ share of cost
on, and measures, per class, what model ran and what it cost -- so a
later replay-harness slice can decide whether a cheaper model holds up
per class. This slice is read-only analysis plus one tested module: it
does not change which model any child launches on.

This module deliberately does NOT re-implement transcript scanning.
Every token/turn/cache figure here comes from
:func:`hermes_orchestrator.token_census.scan_transcript_turns` and
:meth:`hermes_orchestrator.token_census.Turn.weighted_cost`, and the
profile/project directory walk reuses
:func:`hermes_orchestrator.token_census._iter_profile_transcripts` and
:func:`hermes_orchestrator.token_census.resolve_project`. What this
module adds is the PARENT-to-CHILD linkage those functions never
needed (the census treats every ``subagents/`` transcript as one
undifferentiated ``children`` role bucket) and the classifier.

Parent -> child linkage (verified against real transcripts under
``~/.claude-max-*/projects/**``, not guessed -- see the INFRA-557
Linear issue for the instruction to check this on real files):

* A parent transcript is a session's top-level file,
  ``<project>/<session-id>.jsonl``. Every ``Agent`` tool call is an
  ``assistant`` record whose ``message.content`` includes a block with
  ``"type": "tool_use", "name": "Agent"``. Its ``input`` carries
  ``description``, ``prompt``, an optional explicit ``model`` override,
  and (when the caller named one) ``subagent_type``; when
  ``subagent_type`` is absent the harness defaults it to
  ``"general-purpose"`` (confirmed against the sibling
  ``<session-id>/subagents/agent-<id>.meta.json`` file's own
  ``"agentType"`` field, which is always present even when the
  tool_use ``input`` omitted ``subagent_type``).
* The link to the child's OWN transcript is the tool_use's matching
  ``tool_result``: a later ``user``-type record whose
  ``message.content[0].tool_use_id`` equals the ``Agent`` tool_use's
  ``id``, carrying ``toolUseResult.agentId`` (a short hex id, e.g.
  ``"ae355a0634d620d9f"``, NOT the tool_use id). Every observed launch
  is async (``toolUseResult.status == "async_launched"``); the
  synchronous, in-line-result shape described in older tool docs was
  not found in any transcript scanned for this baseline (a caveat
  documented in the baseline doc: if the harness ever grew a sync path,
  it would not be linked here).
* The child's own transcript is
  ``<project>/<session-id>/subagents/agent-<agentId>.jsonl`` -- same
  directory nesting :func:`hermes_orchestrator.token_census.classify_seat`
  already recognizes via its ``"subagents" in path.parts`` check, just
  addressed directly instead of globbed.
* A resume is a later ``SendMessage`` tool_use in the SAME parent
  transcript whose ``input["to"]`` equals that ``agentId``.
* The child's finished RESULT reaches the parent as a ``user``-type
  record (queued, then delivered) whose message text contains a
  ``<task-notification>`` block with a matching ``<task-id>`` and a
  terminal ``<status>`` (``completed`` or ``failed``); its ``<result>``
  text is this module's ``result_text``, and its ``<usage>`` block
  gives a coarse cross-check (``subagent_tokens``, ``tool_uses``,
  ``duration_ms``) that this module does NOT use for accounting (the
  per-turn cache breakdown needed for weighted cost only exists in the
  child's own transcript) but is stable enough to sanity-check against.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hermes_orchestrator.token_census import (
    Turn,
    _iter_profile_transcripts,
    _parse_timestamp,
    load_project_repo_names,
    percentile,
    resolve_project,
    scan_transcript_turns,
)
from hermes_orchestrator.transcript_lines import GuardedLines, iter_lines

# ---------------------------------------------------------------------
# Classifier.
# ---------------------------------------------------------------------

#: The child-task classes the operator approved (INFRA-557 comment,
#: 2026-09-25). Adjust only with evidence from a classifier audit (see
#: ``sample_by_class`` in the baseline doc).
CLASSES: tuple[str, ...] = (
    "inspection",
    "implementation",
    "correction",
    "critique",
    "planning",
    "other",
)

#: subagent_type -> class, for the small set of dedicated agent
#: definitions that unambiguously name their own job (see
#: ``.claude/agents/*.md`` frontmatter / the Agent tool's registry).
#: General-purpose dispatch (``general-purpose``, ``claude``, ``fork``,
#: or any subagent_type not listed here) falls through to the
#: description/prompt keyword rules below -- these accounted for 47% of
#: child launches in the INFRA-557 baseline window and carry no
#: dedicated type to key off of.
SUBAGENT_TYPE_CLASS: dict[str, str] = {
    "explore": "inspection",
    "inspector-haiku": "inspection",
    "critic-opus": "critique",
    "plan": "planning",
    "planner-fable": "planning",
    "implementer-sonnet": "implementation",
    "implementer-opus": "implementation",
    "claude-code-guide": "other",
    "statusline-setup": "other",
}

#: Ordered keyword/phrase rules over ``description + " " + prompt``
#: (lowercased, prompt capped -- see ``classify``), for the
#: general-purpose/claude/fork pool. Checked IN ORDER, first match
#: wins, so more specific classes are listed before the classes they'd
#: otherwise be swallowed by:
#:
#: 1. ``correction`` before ``critique``: a description like "INFRA-401
#:    critique fixes" or a prompt opening "You are the fix child for..."
#:    mentions "critique" but is APPLYING fixes, not reviewing -- caught
#:    here first so the bare word "critique" left for rule 2 only
#:    matches genuine read-only review prompts.
#: 2. ``critique`` before ``planning``/``inspection``: a pre-submission
#:    critique prompt is typically phrased "independent, bounded,
#:    READ-ONLY ... reviewer", which would otherwise hit the
#:    ``inspection`` rule's "read-only" keyword.
#: 3. ``planning`` before ``inspection``/``implementation``: design-doc
#:    and plan-drafting briefs use verbs ("explore the design space")
#:    that would otherwise read as inspection.
#: 4. ``inspection`` before ``implementation``: a "bounded" read-only
#:    diagnosis/exploration brief also uses the word "bounded", which
#:    the implementation rule keys on.
#: 5. ``implementation`` last among the keyword rules: the broadest net
#:    (bounded slice/feature work), so it must not steal anything the
#:    earlier, more specific rules already claimed.
KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "correction",
        (
            "correction",
            "critique fix",
            "critique findings",
            "fix child",
            "fold critique",
            "fold the pre-submission critique",
            "rework child",
            "rework:",
            "merge conflict",
            "conflict resolution",
            "reconcile",
        ),
    ),
    (
        "critique",
        (
            "pre-submission critique",
            "pre-submit critique",
            "critique reviewer",
            "independent critique",
            "critique for the",
            "pre-submission review",
        ),
    ),
    (
        "planning",
        (
            "planning child",
            "design doc",
            "propose a plan",
            "draft a plan",
            "write a plan",
            "planning:",
        ),
    ),
    (
        "inspection",
        (
            "explore",
            "read-only diagnosis",
            "diagnos",
            "investigat",
            "locate",
            "grep for",
            "map ",
            "status check",
            "inspect",
            "audit",
            "read-only lookup",
        ),
    ),
    (
        "implementation",
        (
            "implement",
            "bounded implementation",
            "bounded build",
            "bounded change",
            "bounded feature",
            "build child",
            "slice",
            "add tests",
            "write tests",
            "port ",
        ),
    ),
)

#: How much of the prompt the keyword rules look at. Every observed
#: brief states its own job in the opening paragraph; capping avoids
#: false hits from incidental words deep in a long prompt (e.g. a
#: correction brief that later tells an implementer NOT to "explore"
#: past its allowed files).
_PROMPT_KEYWORD_WINDOW = 1500


def classify(subagent_type: str, description: str, prompt: str) -> str:
    """Deterministic class for one child task. See ``KEYWORD_RULES``'s
    own docstring for why the keyword rules are checked in that order.
    Falls through to ``"other"`` when nothing matches -- expected to be
    a small residue; the baseline doc reports its size and a sample for
    manual audit rather than forcing every task into a class."""

    key = (subagent_type or "general-purpose").strip().lower()
    mapped = SUBAGENT_TYPE_CLASS.get(key)
    if mapped is not None:
        return mapped

    haystack = f"{description or ''} {(prompt or '')[:_PROMPT_KEYWORD_WINDOW]}".lower()
    for class_, phrases in KEYWORD_RULES:
        if any(phrase in haystack for phrase in phrases):
            return class_
    return "other"


# ---------------------------------------------------------------------
# Parent -> child linkage.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChildInvocation:
    """One ``Agent`` tool_use call in a parent transcript."""

    tool_use_id: str
    subagent_type: str
    model_override: str | None
    description: str
    prompt: str
    at: float
    cwd: str | None
    agent_id: str | None
    parent_path: Path
    profile_alias: str
    project: str


@dataclass(frozen=True, slots=True)
class SendMessageCall:
    to: str
    at: float


def _iter_records(path: Path) -> Iterable[dict[str, Any]]:
    # INFRA-612: streamed one line at a time, never read whole; a read
    # error part way through simply ends the records.
    try:
        lines = GuardedLines(iter_lines(path))
    except OSError:
        return
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def collect_child_invocations(
    parent_path: Path,
    *,
    profile_alias: str,
    project_repo_names: Mapping[str, str],
) -> list[ChildInvocation]:
    """Every ``Agent`` tool_use call in one PARENT transcript, linked to
    its ``agentId`` where the matching ``tool_result`` was found (a
    launch whose result never appears -- transcript truncated mid-call
    -- yields ``agent_id=None`` and is dropped by callers that need a
    child transcript, but is still counted for the "what was asked for"
    side of the inventory)."""

    project = resolve_project(parent_path, project_repo_names)
    pending: dict[str, ChildInvocation] = {}
    linked: dict[str, ChildInvocation] = {}
    order: list[str] = []

    for record in _iter_records(parent_path):
        record_type = record.get("type")
        if record_type == "assistant":
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            at = _parse_timestamp(record.get("timestamp"))
            cwd = record.get("cwd")
            for block in message.get("content") or []:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("name") == "Agent"
                ):
                    tool_use_id = block.get("id")
                    if not isinstance(tool_use_id, str):
                        continue
                    tool_input = block.get("input")
                    tool_input = tool_input if isinstance(tool_input, dict) else {}
                    subagent_type = tool_input.get("subagent_type") or "general-purpose"
                    invocation = ChildInvocation(
                        tool_use_id=tool_use_id,
                        subagent_type=str(subagent_type),
                        model_override=(
                            str(tool_input["model"])
                            if tool_input.get("model")
                            else None
                        ),
                        description=str(tool_input.get("description") or ""),
                        prompt=str(tool_input.get("prompt") or ""),
                        at=at if at is not None else 0.0,
                        cwd=str(cwd) if isinstance(cwd, str) else None,
                        agent_id=None,
                        parent_path=parent_path,
                        profile_alias=profile_alias,
                        project=project,
                    )
                    pending[tool_use_id] = invocation
                    order.append(tool_use_id)
        elif record_type == "user":
            tool_use_result = record.get("toolUseResult")
            agent_id = (
                tool_use_result.get("agentId")
                if isinstance(tool_use_result, dict)
                else None
            )
            if not isinstance(agent_id, str):
                continue
            message = record.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            tool_use_id = None
            if isinstance(content, list) and content and isinstance(content[0], dict):
                tool_use_id = content[0].get("tool_use_id")
            if isinstance(tool_use_id, str) and tool_use_id in pending:
                invocation = pending.pop(tool_use_id)
                linked[tool_use_id] = _replace_agent_id(invocation, agent_id)

    results = []
    for tid in order:
        found = linked.get(tid) or pending.get(tid)
        if found is not None:
            results.append(found)
    return results


def _replace_agent_id(invocation: ChildInvocation, agent_id: str) -> ChildInvocation:
    return ChildInvocation(
        tool_use_id=invocation.tool_use_id,
        subagent_type=invocation.subagent_type,
        model_override=invocation.model_override,
        description=invocation.description,
        prompt=invocation.prompt,
        at=invocation.at,
        cwd=invocation.cwd,
        agent_id=agent_id,
        parent_path=invocation.parent_path,
        profile_alias=invocation.profile_alias,
        project=invocation.project,
    )


def collect_send_message_calls(parent_path: Path) -> list[SendMessageCall]:
    """Every ``SendMessage`` tool_use call in one parent transcript --
    the resumes -- keyed on the recipient ``agentId`` in ``input["to"]``.
    """

    calls: list[SendMessageCall] = []
    for record in _iter_records(parent_path):
        if record.get("type") != "assistant":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        at = _parse_timestamp(record.get("timestamp"))
        for block in message.get("content") or []:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "SendMessage"
            ):
                tool_input = block.get("input")
                to = tool_input.get("to") if isinstance(tool_input, dict) else None
                if isinstance(to, str):
                    calls.append(
                        SendMessageCall(to=to, at=at if at is not None else 0.0)
                    )
    return calls


def child_transcript_path(parent_path: Path, agent_id: str) -> Path:
    """``<project>/<session-id>/subagents/agent-<agentId>.jsonl`` for
    a parent transcript at ``<project>/<session-id>.jsonl``."""

    session_dir = parent_path.with_suffix("")
    return session_dir / "subagents" / f"agent-{agent_id}.jsonl"


#: A finished child's result reaches the parent as a task-notification
#: with a matching task-id and a terminal status. Matched loosely (not
#: full XML parsing -- these are plain-text blocks in a chat message,
#: not a document this module owns) the same way the harness's own
#: prompt templates describe the shape to the model.
_TASK_NOTIFICATION_RE = re.compile(
    r"<task-id>(?P<task_id>[0-9a-f]+)</task-id>.*?<status>(?P<status>[a-z_]+)</status>",
    re.DOTALL,
)


def find_result_delivery(parent_path: Path, agent_id: str) -> tuple[float, str] | None:
    """The earliest ``(timestamp, status)`` at which a task-notification
    for ``agent_id`` reached a terminal state in the parent's own
    context (``completed`` or any other non-``running`` status). This
    is the "child result" moment the follow-up-cost window starts from.
    Matched against ``type == "user"`` records only -- the point the
    notification actually enters the parent's conversational context
    and the parent can act on it -- NOT the earlier
    ``type == "queue-operation"`` enqueue marker some transcripts also
    carry for the same notification: using the enqueue timestamp would
    count any of the parent's unrelated work between enqueue and actual
    delivery as "follow-up" on this child, overstating it. ``None``
    when no such notification appears (older-format or truncated
    transcript, or the notification only ever manifested as an enqueue
    -- callers must treat follow-up cost as unmeasured in that case,
    not zero)."""

    for record in _iter_records(parent_path):
        if record.get("type") != "user":
            continue
        message = record.get("message")
        text: str | None = None
        if isinstance(message, str):
            text = message
        elif isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                text = content
        if text is None or f"<task-id>{agent_id}</task-id>" not in text:
            continue
        match = _TASK_NOTIFICATION_RE.search(text)
        if not match or match.group("task_id") != agent_id:
            continue
        at = _parse_timestamp(record.get("timestamp"))
        if at is None:
            continue
        return at, match.group("status")
    return None


_RESULT_TEXT_RE = re.compile(r"<result>(.*?)</result>", re.DOTALL)


def extract_result_text(parent_path: Path, agent_id: str) -> str | None:
    """The child's own reported result text, from the first terminal
    task-notification found for ``agent_id`` (see
    ``find_result_delivery``)."""

    for record in _iter_records(parent_path):
        if record.get("type") != "user":
            continue
        message = record.get("message")
        text: str | None = None
        if isinstance(message, str):
            text = message
        elif isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                text = content
        if text is None or f"<task-id>{agent_id}</task-id>" not in text:
            continue
        match = _RESULT_TEXT_RE.search(text)
        if match:
            return match.group(1).strip()
    return None


# ---------------------------------------------------------------------
# Per-child metrics.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChildMetrics:
    model: str
    turns: int
    in_tok: int
    out_tok: int
    cache_write: int
    cache_read: int
    weighted_cost: float
    duration_seconds: float | None


def measure_child(child_path: Path) -> ChildMetrics | None:
    """Metrics for one child, from its OWN transcript, reusing
    :func:`scan_transcript_turns` (the exact same dedup-by-requestId,
    cache-breakdown parsing the parent census uses -- ``seat_roles``
    passed empty since a subagent path is always classified ``child``
    by :func:`hermes_orchestrator.token_census.classify_seat`
    regardless). ``None`` when the transcript is missing/unreadable or
    has no usage-bearing turn at all (the launch never produced a
    scored turn -- e.g. it failed before its first model call)."""

    if not child_path.is_file():
        return None
    turns = scan_transcript_turns(
        child_path, profile_alias="", seat_roles={}, since=0.0
    )
    if not turns:
        return None

    model = next((t.model for t in reversed(turns) if t.model), "")
    in_tok = sum(t.in_tok for t in turns)
    out_tok = sum(t.out for t in turns)
    cache_write = sum(t.write for t in turns)
    cache_read = sum(t.cr for t in turns)
    weighted_cost = sum(t.weighted_cost() for t in turns)
    duration = turns[-1].at - turns[0].at if len(turns) > 1 else 0.0

    return ChildMetrics(
        model=model,
        turns=len(turns),
        in_tok=in_tok,
        out_tok=out_tok,
        cache_write=cache_write,
        cache_read=cache_read,
        weighted_cost=weighted_cost,
        duration_seconds=duration,
    )


# ---------------------------------------------------------------------
# Parent follow-up.
# ---------------------------------------------------------------------


def follow_up_cost(
    parent_turns: Sequence[Turn],
    boundary_ats: Sequence[float],
    *,
    result_at: float,
) -> float:
    """Sum of the parent's OWN weighted cost between ``result_at`` (the
    child's result reaching the parent, from ``find_result_delivery``)
    and the next Agent/SendMessage call the parent makes afterward (the
    first entry of ``boundary_ats`` strictly after ``result_at``), or
    the end of the transcript if there is none. This is a cheap proxy
    for "how much did the parent spend re-checking/re-doing this
    child's work", not an attribution of WHICH turns were about this
    child specifically -- if the parent is juggling multiple live
    children, turns in this window may include work unrelated to this
    one. Documented as a caveat in the baseline doc, not resolved here:
    resolving it needs per-turn topic attribution the transcript does
    not carry."""

    window_end = min(
        (at for at in boundary_ats if at > result_at), default=float("inf")
    )
    return sum(
        turn.weighted_cost()
        for turn in parent_turns
        if result_at <= turn.at < window_end
    )


# ---------------------------------------------------------------------
# Worktree/branch/sha extraction, for the replay corpus.
# ---------------------------------------------------------------------

_WORKTREE_RE = re.compile(
    r"(?:worktree|Work ONLY in(?: that directory:)?)\s+(?P<path>/[^\s,()]+)"
)
_BRANCH_RE = re.compile(r"branch\s+(?P<branch>[A-Za-z0-9._/-]+)")


def extract_worktree_and_branch(prompt: str) -> tuple[str | None, str | None]:
    """Best-effort ``(worktree_path, branch)`` named in a child's own
    prompt text -- every implementation/correction brief observed in
    the baseline window states both up front (e.g. "...in the git
    worktree /Users/.../hermes-orchestrator-issue-INFRA-225 (branch
    feature/infra-225-dashboard-process, ...)"). Either or both may be
    ``None`` for an inspection/critique/planning brief that names no
    worktree of its own."""

    worktree_match = _WORKTREE_RE.search(prompt)
    branch_match = _BRANCH_RE.search(prompt)
    return (
        worktree_match.group("path") if worktree_match else None,
        branch_match.group("branch") if branch_match else None,
    )


#: Substring that marks a ``parent_cwd``/``worktree`` path as belonging
#: to this repo (hermes-orchestrator, aka the ``harness`` GitHub repo) --
#: every real worktree/checkout path for this repo carries this
#: substring (e.g. ``.../hermes-orchestrator-issue-INFRA-999``,
#: ``/Users/josystem/hermes-orchestrator-live``). A child launched in a
#: different repo (``jo-ai``, ``jo-loans``, ``3149``, ...) never does.
_HARNESS_REPO_PATH_HINT = "hermes-orchestrator"

#: The ``origin`` remote every real hermes-orchestrator/harness checkout
#: points at. Used to confirm a candidate ``repo_root`` really is this
#: repo (not just a path that happens to look like it) before running
#: any git command against it.
_HARNESS_REPO_ORIGIN_HINT = "Jo-Solutions-Engineering/harness"


def _looks_like_harness_repo_path(path: str | None) -> bool:
    """Whether ``path`` (a ``parent_cwd`` or parsed ``worktree``) plausibly
    names a hermes-orchestrator/harness checkout, by substring -- see
    ``_HARNESS_REPO_PATH_HINT``. This is the ONLY signal available for a
    worktree that's since been deleted (``resolve_base_sha`` never
    requires the path to exist on disk)."""

    return path is not None and _HARNESS_REPO_PATH_HINT in path


def _origin_is_harness_repo(repo_root: Path, *, timeout: float) -> bool:
    """Whether ``repo_root``'s own ``origin`` remote is the real
    hermes-orchestrator/harness repo -- the actual safety check (the
    path-text check above is just a cheap pre-filter to skip other
    repos' children without shelling out for every record)."""

    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and _HARNESS_REPO_ORIGIN_HINT in result.stdout


def _fetch_feature_branches(repo_root: Path, *, timeout: float) -> None:
    """Read-only refresh of every ``origin/feature/*`` remote-tracking
    ref in ``repo_root`` -- correction/implementation briefs extend an
    existing ``feature/...`` branch that may have been pushed after
    ``repo_root``'s last ordinary fetch. Best-effort: a network hiccup
    here just means branch resolution falls through to
    ``main_at_time`` below, not a hard failure."""

    try:
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "fetch",
                "origin",
                "+refs/heads/feature/*:refs/remotes/origin/feature/*",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def _ref_exists(repo_root: Path, ref: str, *, timeout: float) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _rev_list_before(
    repo_root: Path, ref: str, when_iso: str, *, timeout: float
) -> str | None:
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "rev-list",
                "-1",
                f"--before={when_iso}",
                ref,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def resolve_base_sha(
    *,
    cwd: str | None,
    worktree: str | None,
    branch: str | None,
    at: float,
    repo_root: Path | None,
    timeout: float = 15.0,
) -> tuple[str | None, str]:
    """``(base_sha, base_sha_source)`` for one child's replay record, now
    that per-child worktrees are routinely deleted after their slice
    merges (the old ``resolve_git_sha_at`` looked the branch up INSIDE
    the child's own worktree, so it always returned ``None`` once that
    worktree was gone -- see the INFRA-557 defect this replaces).

    Instead this resolves the sha from ``repo_root`` -- a live checkout
    of the SAME repo the caller passes in (the only one that's still
    guaranteed to exist), never the child's own vanished worktree:

    * ``repo_root=None`` (the caller opted out of resolution, e.g. most
      unit tests) or a ``worktree``/``cwd`` that doesn't look like a
      hermes-orchestrator/harness path (``_looks_like_harness_repo_path``)
      or whose ``repo_root`` doesn't actually point at that repo's
      ``origin`` -> ``(None, "none")``. Only ever resolved for this
      repo -- a child that ran in a different repo (``jo-ai``,
      ``jo-loans``, ...) always gets ``(None, "none")``.
    * ``branch`` named AND present on ``origin`` (after a best-effort
      ``origin/feature/*`` refresh) -> the branch's most recent commit
      strictly before ``at``, source ``"branch"`` -- correction briefs
      extend an existing branch, so this is the right base.
    * otherwise, ``origin/main``'s most recent commit strictly before
      ``at``, source ``"main_at_time"`` -- new-slice briefs branch off
      whatever main was at the time.
    * if neither lookup finds a commit, ``(None, "none")``.
    """

    if repo_root is None:
        return None, "none"
    if not (
        _looks_like_harness_repo_path(worktree) or _looks_like_harness_repo_path(cwd)
    ):
        return None, "none"
    if not _origin_is_harness_repo(repo_root, timeout=timeout):
        return None, "none"

    when = datetime.fromtimestamp(at, tz=UTC).isoformat()

    if branch:
        _fetch_feature_branches(repo_root, timeout=max(timeout, 60.0))
        ref = f"origin/{branch}"
        if _ref_exists(repo_root, ref, timeout=timeout):
            sha = _rev_list_before(repo_root, ref, when, timeout=timeout)
            if sha:
                return sha, "branch"

    sha = _rev_list_before(repo_root, "origin/main", when, timeout=timeout)
    if sha:
        return sha, "main_at_time"
    return None, "none"


# ---------------------------------------------------------------------
# End-to-end record assembly.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChildRecord:
    invocation: ChildInvocation
    class_: str
    metrics: ChildMetrics | None
    resume_count: int
    follow_up_cost: float | None
    result_status: str | None
    result_text: str | None


def build_child_records(
    *,
    parent_transcripts: Iterable[tuple[str, Path]],
    project_repo_names: Mapping[str, str],
    since_epoch: float,
) -> list[ChildRecord]:
    """Every child invocation across ``parent_transcripts`` (profile
    alias, parent transcript path pairs -- already filtered to
    top-level session files, i.e. NOT under a ``subagents/`` directory,
    and to the desired time window by the caller), classified and
    measured. A parent whose own ``Agent`` tool_use calls are all older
    than ``since_epoch`` still contributes nothing (invocations are
    filtered by their own timestamp, independent of the parent file's
    mtime the caller filtered on)."""

    records: list[ChildRecord] = []
    for profile_alias, parent_path in parent_transcripts:
        invocations = collect_child_invocations(
            parent_path,
            profile_alias=profile_alias,
            project_repo_names=project_repo_names,
        )
        invocations = [inv for inv in invocations if inv.at >= since_epoch]
        if not invocations:
            continue

        send_messages = collect_send_message_calls(parent_path)
        boundary_ats = sorted(
            {inv.at for inv in invocations} | {call.at for call in send_messages}
        )
        parent_turns = scan_transcript_turns(
            parent_path, profile_alias=profile_alias, seat_roles={}, since=0.0
        )

        for invocation in invocations:
            class_ = classify(
                invocation.subagent_type, invocation.description, invocation.prompt
            )
            resume_count = sum(
                1
                for call in send_messages
                if call.to == invocation.agent_id and call.at > invocation.at
            )

            metrics: ChildMetrics | None = None
            follow_up: float | None = None
            result_status: str | None = None
            result_text: str | None = None
            if invocation.agent_id:
                child_path = child_transcript_path(parent_path, invocation.agent_id)
                metrics = measure_child(child_path)
                delivery = find_result_delivery(parent_path, invocation.agent_id)
                if delivery is not None:
                    result_at, result_status = delivery
                    follow_up = follow_up_cost(
                        parent_turns, boundary_ats, result_at=result_at
                    )
                    result_text = extract_result_text(parent_path, invocation.agent_id)

            records.append(
                ChildRecord(
                    invocation=invocation,
                    class_=class_,
                    metrics=metrics,
                    resume_count=resume_count,
                    follow_up_cost=follow_up,
                    result_status=result_status,
                    result_text=result_text,
                )
            )
    return records


# ---------------------------------------------------------------------
# Aggregation and reporting.
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChildMixResult:
    generated_at: datetime
    window_days: float
    records: tuple[ChildRecord, ...]

    def measured(self) -> list[ChildRecord]:
        return [r for r in self.records if r.metrics is not None]

    def total_weighted_cost(self) -> float:
        return sum(
            r.metrics.weighted_cost for r in self.measured() if r.metrics is not None
        )

    def class_share(self, class_: str) -> float:
        total = self.total_weighted_cost()
        if total <= 0:
            return 0.0
        in_class = sum(
            r.metrics.weighted_cost
            for r in self.measured()
            if r.metrics is not None and r.class_ == class_
        )
        return in_class / total

    def by_class_model(self) -> dict[tuple[str, str], list[ChildRecord]]:
        buckets: dict[tuple[str, str], list[ChildRecord]] = defaultdict(list)
        for record in self.measured():
            if record.metrics is None:
                continue
            buckets[(record.class_, record.metrics.model or "unknown")].append(record)
        return dict(buckets)

    def other_count(self) -> int:
        return sum(1 for r in self.records if r.class_ == "other")


def sample_by_class(
    records: Sequence[ChildRecord], n: int = 10
) -> dict[str, list[str]]:
    """Up to ``n`` descriptions per class, most-recent first, for a
    human to spot-check the classifier against."""

    by_class: dict[str, list[ChildRecord]] = defaultdict(list)
    for record in records:
        by_class[record.class_].append(record)
    out: dict[str, list[str]] = {}
    for class_, group in by_class.items():
        group.sort(key=lambda r: r.invocation.at, reverse=True)
        out[class_] = [r.invocation.description for r in group[:n]]
    return out


def render_markdown(result: ChildMixResult) -> str:
    lines = [
        f"# Child-task mix — {result.generated_at.isoformat(timespec='seconds')}",
        "",
        f"Window: {result.window_days:g} day(s). "
        f"{len(result.records)} child invocation(s) found, "
        f"{len(result.measured())} with a measurable child transcript.",
        "",
        "## Class x model",
        "",
        "| class | model | count | median weighted cost | p90 weighted cost | "
        "median tokens | median turns | resumes (total) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    buckets = result.by_class_model()
    for (class_, model), group in sorted(buckets.items()):
        measured_group = [r for r in group if r.metrics is not None]
        costs = [r.metrics.weighted_cost for r in measured_group if r.metrics]
        tokens = [
            r.metrics.in_tok
            + r.metrics.out_tok
            + r.metrics.cache_write
            + r.metrics.cache_read
            for r in measured_group
            if r.metrics
        ]
        turns = [r.metrics.turns for r in measured_group if r.metrics]
        resumes = sum(r.resume_count for r in group)
        lines.append(
            f"| {class_} | {model} | {len(group)} | "
            f"{percentile(costs, 50):,.0f} | {percentile(costs, 90):,.0f} | "
            f"{percentile(tokens, 50):,.0f} | {percentile(turns, 50):.1f} | {resumes} |"
        )
    lines += [
        "",
        "## Class share of measured child cost",
        "",
        "| class | share |",
        "|---|---|",
    ]
    for class_ in CLASSES:
        lines.append(f"| {class_} | {result.class_share(class_):.1%} |")
    lines += [
        "",
        f"## `other` residue: {result.other_count()} invocation(s)",
        "",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------
# Replay corpus.
# ---------------------------------------------------------------------


def select_corpus(
    records: Sequence[ChildRecord], *, per_class: int = 20
) -> list[ChildRecord]:
    """The most recent ``per_class`` COMPLETED children per class
    (``result_status == "completed"`` and a measured child transcript)
    -- "completed" so the replay corpus doesn't include a launch that
    failed before producing a real result to compare a candidate model
    against."""

    by_class: dict[str, list[ChildRecord]] = defaultdict(list)
    for record in records:
        if record.metrics is None or record.result_status != "completed":
            continue
        by_class[record.class_].append(record)
    selected: list[ChildRecord] = []
    for group in by_class.values():
        group.sort(key=lambda r: r.invocation.at, reverse=True)
        selected.extend(group[:per_class])
    return selected


def corpus_record(
    record: ChildRecord,
    *,
    project_repo_names: Mapping[str, str],
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """One replay-corpus JSONL record, in the offline replay harness's
    OWN field names (:mod:`hermes_orchestrator.child_replay`'s
    ``CorpusRecord``/``parse_corpus_record``) -- ``model_used``,
    ``base_sha``/``base_sha_source`` and ``result``, not this module's
    own internal ``ChildMetrics.model``/``resolve_base_sha``/
    ``ChildRecord.result_text`` names. ``repo_root`` is a live checkout
    of the SAME repo the child ran in (never the child's own,
    routinely-deleted worktree) -- see ``resolve_base_sha``; ``None``
    (the default) skips base-sha resolution entirely, which is what
    every caller that isn't the CLI's ``--repo-root`` wants."""

    invocation = record.invocation
    metrics = record.metrics
    assert metrics is not None  # select_corpus already filtered this
    worktree, branch = extract_worktree_and_branch(invocation.prompt)
    base_sha, base_sha_source = resolve_base_sha(
        cwd=invocation.cwd,
        worktree=worktree,
        branch=branch,
        at=invocation.at,
        repo_root=repo_root,
    )
    return {
        "class": record.class_,
        "subagent_type": invocation.subagent_type,
        "model_used": metrics.model,
        "prompt": invocation.prompt,
        "parent_cwd": invocation.cwd,
        "worktree": worktree,
        "branch": branch,
        "base_sha": base_sha,
        "base_sha_source": base_sha_source,
        "result": record.result_text,
        "metrics": {
            "turns": metrics.turns,
            "in_tok": metrics.in_tok,
            "out_tok": metrics.out_tok,
            "cache_write": metrics.cache_write,
            "cache_read": metrics.cache_read,
            "weighted_cost": metrics.weighted_cost,
            "duration_seconds": metrics.duration_seconds,
            "resume_count": record.resume_count,
            "follow_up_cost": record.follow_up_cost,
        },
    }


def write_corpus(
    records: Sequence[ChildRecord],
    out_path: Path,
    *,
    project_repo_names: Mapping[str, str],
    per_class: int = 20,
    repo_root: Path | None = None,
) -> int:
    """Write the replay corpus JSONL, one record per line. Returns the
    number of records written. ``out_path`` is expected to sit OUTSIDE
    this repo (a scratch/private location) -- the corpus carries real
    prompts and result text, not something to check in. ``repo_root``
    is forwarded to :func:`corpus_record` for ``base_sha`` resolution;
    ``None`` (the default) leaves every record's ``base_sha`` null."""

    selected = select_corpus(records, per_class=per_class)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w") as handle:
        for record in selected:
            handle.write(
                json.dumps(
                    corpus_record(
                        record,
                        project_repo_names=project_repo_names,
                        repo_root=repo_root,
                    )
                )
                + "\n"
            )
    return len(selected)


# ---------------------------------------------------------------------
# Orchestration and CLI.
# ---------------------------------------------------------------------


def run_child_mix(
    *,
    claude_home: Path,
    out_path: Path,
    corpus_path: Path | None,
    projects_config: Path,
    window_days: float = 14.0,
    per_class: int = 20,
    now: datetime | None = None,
    repo_root: Path | None = None,
) -> ChildMixResult:
    now = now or datetime.now(UTC)
    since = now - timedelta(days=window_days)
    since_epoch = since.timestamp()
    project_repo_names = load_project_repo_names(projects_config)

    parent_transcripts = [
        (alias, path)
        for alias, path in _iter_profile_transcripts(claude_home, since_epoch)
        if "subagents" not in path.parts
    ]
    records = build_child_records(
        parent_transcripts=parent_transcripts,
        project_repo_names=project_repo_names,
        since_epoch=since_epoch,
    )

    result = ChildMixResult(
        generated_at=now, window_days=window_days, records=tuple(records)
    )

    markdown = render_markdown(result)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(markdown)

    if corpus_path is not None:
        write_corpus(
            records,
            corpus_path,
            project_repo_names=project_repo_names,
            per_class=per_class,
            repo_root=repo_root,
        )

    return result


def build_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="child-mix",
        add_help=add_help,
        description=(
            "Child-task inventory and model-mix baseline (INFRA-557): "
            "classifies every Agent tool_use call by class, links it to "
            "its child transcript, and reports weighted cost, tokens, "
            "turns and resumes per class x model."
        ),
    )
    parser.add_argument(
        "--days",
        type=float,
        default=14.0,
        help="scan window in days (default: 14, the INFRA-557 cap)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("usage/child-mix-latest.md"),
        help="markdown output path (default: usage/child-mix-latest.md)",
    )
    parser.add_argument(
        "--corpus-out",
        type=Path,
        default=None,
        help=(
            "optional replay-corpus JSONL output path (should be OUTSIDE "
            "this repo -- it carries real prompts and results)"
        ),
    )
    parser.add_argument(
        "--per-class",
        type=int,
        default=20,
        help="max corpus records per class (default: 20)",
    )
    parser.add_argument(
        "--claude-home",
        type=Path,
        default=Path.home(),
        help="directory containing the .claude-max-* profiles (default: $HOME)",
    )
    parser.add_argument(
        "--projects-config",
        type=Path,
        default=Path("config/projects.yaml"),
        help="config/projects.yaml path, for project resolution",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help=(
            "a live hermes-orchestrator/harness checkout to resolve "
            "corpus base_sha from (see resolve_base_sha) -- required for "
            "--corpus-out records to get a non-null base_sha; omit to "
            "leave base_sha/base_sha_source null (no git calls made). "
            "Never resolved for a record whose worktree/parent_cwd isn't "
            "a hermes-orchestrator path, regardless of this flag."
        ),
    )
    return parser


def run(args: argparse.Namespace) -> int:
    result = run_child_mix(
        claude_home=args.claude_home,
        out_path=args.out,
        corpus_path=args.corpus_out,
        projects_config=args.projects_config,
        window_days=args.days,
        per_class=args.per_class,
        repo_root=args.repo_root,
    )
    print(render_markdown(result), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())

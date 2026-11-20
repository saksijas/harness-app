"""The ceiling of a composed agent (B-R6, B-R7, B-R33, Review Focus 3): what
an agent of a capability on a runtime may have. It is the only source of a
composed child's RunSpec (`RunManager._spec`), so an agent never gets more
than its capability allows, whatever a persona or the orchestrator says.

| capability, runtime | pair_role | tools                  | cwd      |
|---------------------|-----------|------------------------|----------|
| build, claude       | author    | COMPOSE_BUILD_TOOLS    | worktree |
| build, codex        | None      | (Codex: workspaceWrite, no network) | worktree |
| review, codex       | reviewer  | (Codex: the reviewer sandbox)       | checkout |
| review/read, claude | None      | READ_ONLY_TOOLS        | checkout |
| read, codex         | None      | (Codex: readOnly)      | checkout |
| research, claude    | None      | COMPOSE_RESEARCH_TOOLS | scratch  |

Research runs on Claude only, with no checkout at all ("no repo", so the
Rule of Two holds). No agent can publish (B-R5) or load a connector (B-R33).
031 Task 10 (operator ruling R-A): a Claude build agent keeps the Pair
author's guards and the parent's PairContext (`pair_role="author"`) but not
its web tools (COMPOSE_BUILD_TOOLS), author hosts or GitHub login (the
runtimes drop both for `RunSpec.compose_child`).
"""

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Literal

from switchboard.compose import records
from switchboard.config import Config, RepoConfig
from switchboard.core import worktrees
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.runtimes.tool_profiles import (
    COMPOSE_BUILD_TOOLS,  # 031 Task 10 (was PAIR_AUTHOR_TOOLS)
    COMPOSE_RESEARCH_TOOLS,
    READ_ONLY_TOOLS,
)

CAPABILITIES = ("read", "review", "build", "research")
RUNTIMES = ("claude", "codex")
RESEARCH_ON_CLAUDE = "research agents run on claude"
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


@dataclass(frozen=True)
class AgentCeiling:
    capability: str
    runtime: str
    repo: str
    branch: str | None  # sb/<child-id> for build; None otherwise
    checkout_ref: str | None  # the 40-hex start; None for research
    pair_role: Literal["author", "reviewer"] | None
    tools: tuple[str, ...]  # Claude built-ins; () on Codex
    network: bool  # research only: the model plus WebSearch/WebFetch
    can_publish: bool  # always False (B-R5); kept so the invariant world can assert it
    cwd_kind: Literal["worktree", "checkout", "scratch"]
    connectors: tuple[str, ...] = ()  # always () (B-R33)


def check(capability: str, runtime: str) -> None:
    """ValueError for an unknown capability or runtime, or research on
    codex. No IO."""
    if capability not in CAPABILITIES:
        raise ValueError(
            f"unknown capability {capability!r}; one of {', '.join(CAPABILITIES)}"
        )
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime!r}; one of {', '.join(RUNTIMES)}")
    if capability == "research" and runtime != "claude":
        raise ValueError(RESEARCH_ON_CLAUDE)


def _rev_parse(repo: RepoConfig, ref: str) -> str:
    """The commit `ref` names in `repo`, or "" (blocking git)."""
    try:
        return worktrees._quiet(
            repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"
        )
    except worktrees.WorktreeError:
        return ""


def _start_inputs(
    config: Config, core: Core, task: Task, ref: str | None
) -> tuple[RepoConfig, str | None, str | None]:
    """The repo, the task branch and an adopted target's head (B-R28), read
    from Core (on the event loop); ValueError for a bad ref or repo."""
    try:
        repo = config.repo(task.repo)
    except KeyError:
        raise ValueError(
            f"task {task.id}'s repo {task.repo} is not registered"
        ) from None
    if ref is not None and (not _REF.fullmatch(ref) or ".." in ref):
        raise ValueError(f"checkout_ref {ref!r} is not a commit of {repo.alias}")
    c = records.get(core, task.id)
    target = json.loads(c.target_json) if c.target_json else {}
    head = target.get("head_sha") if isinstance(target, dict) else None
    head = head if isinstance(head, str) and _HEX40.fullmatch(head) else None
    # linear branch names: a name Core made from a Linear issue is GitHub's
    # only; a local branch of that name in the operator's clone is not ours
    branch = c.branch
    if branch and not branch.startswith("sb/") and not c.target_json:
        branch = None
    # end linear branch names
    return repo, branch, head


def _start_from(
    repo: RepoConfig, ref: str | None, branch: str | None, head: str | None
) -> str:
    """The 40-hex commit an agent starts from: `ref` (a SHA or a ref name
    of the repo), else the task branch's tip, else the adopted target's
    head, else the default branch's head. ValueError when none resolves.
    Blocking (git): run it in a thread."""
    if ref is not None:
        sha = _rev_parse(repo, ref)
        if not _HEX40.fullmatch(sha):
            raise ValueError(f"checkout_ref {ref!r} is not a commit of {repo.alias}")
        return sha
    if branch and (tip := worktrees.branch_head(repo, branch)):
        return tip
    if head is not None:
        return head
    tip = worktrees.branch_head(repo, repo.default_branch)
    if tip is None:
        raise ValueError(
            f"repo {repo.alias} has no {repo.default_branch} to start from"
        )
    return tip


async def resolve_start(
    core: Core, config: Config, task: Task, ref: str | None
) -> str:
    """`_start_from` with Core read on the event loop and git in a thread:
    what `spawn` stores as the agent's `checkout_ref` (a given SHA is checked
    to be a commit of the repo too)."""
    repo, branch, head = _start_inputs(config, core, task, ref)
    return await asyncio.to_thread(_start_from, repo, ref, branch, head)


# 031 Task 10: the table above as code (no IO), read by ceiling_for and by
# doctor's `compose research` and `compose build` lines.
def profile(
    capability: str, runtime: str
) -> tuple[
    Literal["author", "reviewer"] | None,
    tuple[str, ...],
    Literal["worktree", "checkout", "scratch"],
]:
    """(pair_role, Claude tools, cwd kind) of an agent of `capability` on
    `runtime` (checked by `check` first)."""
    check(capability, runtime)
    if capability == "build":
        if runtime == "claude":
            # the author's guards, not its web tools (R-A)
            return "author", COMPOSE_BUILD_TOOLS, "worktree"
        return None, (), "worktree"
    if capability == "research":
        return None, COMPOSE_RESEARCH_TOOLS, "scratch"
    if capability == "review" and runtime == "codex":
        return "reviewer", (), "checkout"
    if runtime == "claude":  # review or read
        return None, READ_ONLY_TOOLS, "checkout"
    return None, (), "checkout"


# end 031 Task 10


def ceiling_for(
    core: Core,
    config: Config,
    task: Task,
    *,
    capability: str,
    runtime: str,
    ordinal: int,
    checkout_ref: str | None,
) -> AgentCeiling:
    """The ceiling of the composed task `task`'s agent number `ordinal`.
    `repo` is the task's, always; `branch` is the agent's own `sb/<id>` once
    its row exists (a spawn checks the ceiling before it writes one).
    ValueError: an unknown capability or runtime, research on codex, or a
    `checkout_ref` that is not a commit of the repo. A 40-hex
    `checkout_ref` (resolve_start's, as the agent row stores it) is taken
    as it is, with no git; any other ref is resolved here, blocking (git),
    so callers on the event loop pass resolve_start's SHA."""
    check(capability, runtime)
    agent = next(
        (a for a in records.agents(core, task.id) if a.ordinal == ordinal), None
    )
    branch = f"sb/{agent.agent_id}" if agent and capability == "build" else None
    start: str | None = None
    if capability != "research":
        if checkout_ref is not None and _HEX40.fullmatch(checkout_ref):
            start = checkout_ref
        else:
            repo, branch_, head = _start_inputs(config, core, task, checkout_ref)
            start = _start_from(repo, checkout_ref, branch_, head)
    pair_role, tools, cwd_kind = profile(capability, runtime)  # 031 Task 10
    return AgentCeiling(
        capability=capability,
        runtime=runtime,
        repo=task.repo,
        branch=branch,
        checkout_ref=start,
        pair_role=pair_role,
        tools=tools,
        network=capability == "research",
        can_publish=False,
        cwd_kind=cwd_kind,
        connectors=(),
    )

"""The ceiling of a composed agent (B-R6, B-R7, B-R33, Review Focus 3): what
an agent of a capability on a runtime may have. It is the only source of a
composed child's RunSpec (`RunManager._spec`), so an agent never gets more
than its capability allows, whatever a persona or the orchestrator says.

| capability, runtime | pair_role | tools                  | cwd      |
|---------------------|-----------|------------------------|----------|
| build, claude       | author    | PAIR_AUTHOR_TOOLS      | worktree |
| build, codex        | None      | (Codex: workspaceWrite, no network) | worktree |
| review, codex       | reviewer  | (Codex: the reviewer sandbox)       | checkout |
| review/read, claude | None      | READ_ONLY_TOOLS        | checkout |
| read, codex         | None      | (Codex: readOnly)      | checkout |
| research, claude    | None      | COMPOSE_RESEARCH_TOOLS | scratch  |

Research runs on Claude only, with no checkout at all ("no repo", so the
Rule of Two holds). No agent can publish (B-R5) or load a connector (B-R33).
"""

import json
import re
from dataclasses import dataclass
from typing import Literal

from switchboard.compose import records
from switchboard.config import Config
from switchboard.core import worktrees
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.runtimes.tool_profiles import (
    COMPOSE_RESEARCH_TOOLS,
    PAIR_AUTHOR_TOOLS,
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


def _resolve(core: Core, config: Config, task: Task, ref: str | None) -> str:
    """The 40-hex commit an agent starts from: `ref` (a SHA or a ref name
    of the task's repo), else the task branch's tip, else an adopted
    target's head (B-R28), else the default branch's head. ValueError when
    none resolves."""
    try:
        repo = config.repo(task.repo)
    except KeyError:
        raise ValueError(
            f"task {task.id}'s repo {task.repo} is not registered"
        ) from None
    if ref is not None:
        if not _REF.fullmatch(ref) or ".." in ref:
            raise ValueError(f"checkout_ref {ref!r} is not a commit of {repo.alias}")
        try:
            sha = worktrees._quiet(
                repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"
            )
        except worktrees.WorktreeError:
            sha = ""
        if not _HEX40.fullmatch(sha):
            raise ValueError(f"checkout_ref {ref!r} is not a commit of {repo.alias}")
        return sha
    c = records.get(core, task.id)
    if c.branch and (tip := worktrees.branch_head(repo, c.branch)):
        return tip
    target = json.loads(c.target_json) if c.target_json else {}
    head = target.get("head_sha") if isinstance(target, dict) else None
    if isinstance(head, str) and _HEX40.fullmatch(head):
        return head
    tip = worktrees.branch_head(repo, repo.default_branch)
    if tip is None:
        raise ValueError(
            f"repo {repo.alias} has no {repo.default_branch} to start from"
        )
    return tip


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
    `checkout_ref` that is not a commit of the repo. Blocking (git)."""
    if capability not in CAPABILITIES:
        raise ValueError(
            f"unknown capability {capability!r}; one of {', '.join(CAPABILITIES)}"
        )
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime!r}; one of {', '.join(RUNTIMES)}")
    if capability == "research" and runtime != "claude":
        raise ValueError(RESEARCH_ON_CLAUDE)
    agent = next(
        (a for a in records.agents(core, task.id) if a.ordinal == ordinal), None
    )
    branch = f"sb/{agent.agent_id}" if agent and capability == "build" else None
    start = (
        None if capability == "research" else _resolve(core, config, task, checkout_ref)
    )
    pair_role: Literal["author", "reviewer"] | None = None
    tools: tuple[str, ...] = ()
    cwd_kind: Literal["worktree", "checkout", "scratch"] = "checkout"
    if capability == "build":
        cwd_kind = "worktree"
        if runtime == "claude":
            pair_role, tools = "author", PAIR_AUTHOR_TOOLS
    elif capability == "research":
        cwd_kind, tools = "scratch", COMPOSE_RESEARCH_TOOLS
    elif capability == "review" and runtime == "codex":
        pair_role = "reviewer"
    elif runtime == "claude":  # review or read
        tools = READ_ONLY_TOOLS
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

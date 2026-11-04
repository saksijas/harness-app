"""015 (W1, W6): the documents a composed build or review agent is held to.

When a build or review agent's run starts (`RunManager._agent_workspace`,
after `fetch.prefetch`), Core reads the repo's `review.checklist` and
`review.target_documents` at the tip of its default branch. It never reads
them from the agent's branch, so a candidate cannot weaken the text it is
judged by. They are kept as one task event on the agent (EVENT), so every
restatement of the agent's first prompt is the same text.
`agents.prompt_for` fences them (repository files are untrusted text).

Never a blocked start: nothing configured, no default branch, a missing,
binary or oversized file, or a git error each mean no section.
"""

import asyncio
import logging
from typing import Any

from switchboard.config import Config, RepoConfig
from switchboard.core.service import Core

log = logging.getLogger(__name__)

EVENT = "compose.review_docs"
CAPABILITIES = ("build", "review")
CAP = 20_000  # bytes per document (agent_steps.CHECKLIST_CAP)
MAX_TARGETS = 3


def read(repo: RepoConfig) -> dict[str, Any] | None:
    """{sha, checklist, targets: [{path, text}]} at the default branch's tip,
    or None when there is nothing to read. Blocking git."""
    from switchboard.core import worktrees
    from switchboard.workflow import gitops

    rel = repo.review.checklist
    paths = list(repo.review.target_documents)[:MAX_TARGETS]
    if not rel and not paths:
        return None
    sha = worktrees.branch_head(repo, repo.default_branch)
    if not sha:
        return None
    checklist = gitops.show_at(repo, sha, rel, CAP) if rel else None
    targets = []
    for path in paths:
        if (text := gitops.show_at(repo, sha, path, CAP)) is not None:
            targets.append({"path": path, "text": text})
    if checklist is None and not targets:
        return None
    return {"sha": sha, "checklist": checklist, "targets": targets}


async def capture(core: Core, config: Config, agent_id: str) -> None:
    """Record EVENT for agent `agent_id` when it is a build or review agent
    and its repo has documents to read. Never raises."""
    from switchboard.compose import records

    try:
        agent = records.agent(core, agent_id)
        if agent.capability not in CAPABILITIES:
            return
        repo = config.repo(core.get_task(agent.task_id).repo)
        docs = await asyncio.to_thread(read, repo)
        if docs is not None:
            core.record_event("task", agent_id, EVENT, **docs)
    except Exception:
        log.exception("review documents for agent %s not read", agent_id)


def latest(core: Any, agent_id: str) -> dict[str, Any] | None:
    """The agent's last EVENT, or None."""
    found = None
    for event in core.events_for("task", agent_id):
        if event.get("kind") == EVENT:
            found = event
    return found

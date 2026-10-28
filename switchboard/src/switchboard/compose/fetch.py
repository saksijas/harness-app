"""What an agent's checkout fetches before the agent starts (orchestrator
first, item 3).

Before a composed agent's workspace is made, Core fetches from the task
repo's GitHub into the clone's own refs/switchboard/fetch/... (which every
worktree and checkout of the clone shares):
- the task's target: its PR's head (`pr:N`) and its branch (`branch:<name>`);
- every PR (`github.com/<slug>/pull/N`) and branch
  (`github.com/<slug>/tree/<name>`) of the same repo that the agent's brief
  or the task's goal links, at most MAX_REFS in all.

Never a blocked start: GitHub off, no slug or a failed fetch is a Core line
in the task's notebook. What was fetched is the agent's task event
FETCHED_EVENT, which `agents.prompt_for` lists in its first prompt.
"""

import asyncio
import json
import logging
import re
from typing import Any

from switchboard.compose import notebook, records
from switchboard.config import Config
from switchboard.core.github import github_auth
from switchboard.core.service import Core

log = logging.getLogger(__name__)

MAX_REFS = 8
FETCHED_EVENT = "compose.fetched"
_NAME = r"[A-Za-z0-9_.-]{1,100}"
_PR_LINK = re.compile(rf"https://github\.com/({_NAME}/{_NAME})/pull/([0-9]{{1,9}})\b")
_TREE_LINK = re.compile(
    rf"https://github\.com/({_NAME}/{_NAME})/tree/([A-Za-z0-9._/-]{{1,200}})"
)


def wanted(slug: str, target: dict[str, Any] | None, *texts: str) -> list[str]:
    """The fetch_ref specs for the task: the target's PR and branch first,
    then each same-repo PR and branch link in `texts`, in order, distinct,
    at most MAX_REFS. Pure."""
    out: list[str] = []

    def add(spec: str) -> None:
        if spec not in out and len(out) < MAX_REFS:
            out.append(spec)

    if isinstance(target, dict):
        if isinstance(target.get("pr_number"), int):
            add(f"pr:{target['pr_number']}")
        if isinstance(target.get("branch"), str) and target["branch"]:
            add(f"branch:{target['branch']}")
    same = slug.casefold()
    for text in texts:
        found: list[tuple[int, str]] = []
        for m in _PR_LINK.finditer(text or ""):
            if m[1].casefold() == same:
                found.append((m.start(), f"pr:{int(m[2])}"))
        for m in _TREE_LINK.finditer(text or ""):
            if m[1].casefold() == same:
                found.append((m.start(), f"branch:{m[2].rstrip('/.')}"))
        for _, spec in sorted(found):
            add(spec)
    return out


def _fetch_all(config: Config, alias: str, specs: list[str]) -> list[dict[str, str]]:
    """Each spec fetched in turn (blocking git): {spec, ref, sha} or
    {spec, error} (Core's words only)."""
    from switchboard.orchestrator import repo_tools

    from switchboard.workflow import gitops

    repo = config.repo(alias)
    auth = github_auth(config)
    assert auth is not None  # prefetch checked it
    auth = gitops.remote_auth(auth, config.settings.db_path.parent)
    got: list[dict[str, str]] = []
    for spec in specs:
        try:
            remote, local = repo_tools.fetch_spec(spec)
            sha = repo_tools.fetch_into(auth, repo, remote, local)
            got.append({"spec": spec, "ref": local, "sha": sha})
        except repo_tools.Refused as exc:
            got.append({"spec": spec, "error": str(exc)[:200]})
        except Exception:
            log.exception("prefetch of %s for %s failed", spec, alias)
            got.append({"spec": spec, "error": "git could not fetch it"})
    return got


async def prefetch(core: Core, config: Config, agent_id: str) -> list[dict[str, str]]:
    """Fetch what agent `agent_id`'s task names (see the module docstring).
    Never raises; [] when there is nothing to fetch or no way to."""
    try:
        agent = records.agent(core, agent_id)
        parent = core.get_task(agent.task_id)
        repo = config.repo(parent.repo)
        if not repo.github or github_auth(config) is None:
            return []
        c = records.get(core, parent.id)
        target = json.loads(c.target_json) if c.target_json else None
        child = core.get_task(agent_id)
        specs = wanted(repo.github, target, child.body or "", parent.body or "")
        if not specs:
            return []
        got = await asyncio.to_thread(_fetch_all, config, repo.alias, specs)
        fetched = [g for g in got if "ref" in g]
        failed = [g["spec"] for g in got if "error" in g]
        with core.tx():
            if fetched:
                core._event("task", agent_id, FETCHED_EVENT, refs=fetched)
            if failed:
                notebook.core_line_tx(
                    core, parent.id,
                    f"{agent_id}: Core could not fetch {', '.join(failed)}",
                )  # fmt: skip
        return got
    except Exception:
        log.exception("prefetch for agent %s failed", agent_id)
        return []


def fetched_line(core: Core, agent_id: str) -> str | None:
    """The first prompt's line naming what Core fetched for the agent."""
    refs: list[str] = []
    for event in core.events_for("task", agent_id):
        if event["kind"] != FETCHED_EVENT:
            continue
        for r in event.get("refs") or []:
            if isinstance(r, dict) and isinstance(r.get("ref"), str):
                refs.append(f"{r['ref']} ({str(r.get('sha', ''))[:12]})")
    if not refs:
        return None
    return (
        "Core fetched these refs from GitHub into this repository (git show "
        "<ref>:<path>, git log <ref>): " + ", ".join(dict.fromkeys(refs)) + "."
    )

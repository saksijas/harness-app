"""GitHub for agents: who gets `gh`, at which level, with which credential.

On a full-access repo (laptop only, `config.repo_full_access`) every
non-Pair agent run gets a `GhAccess`, signed in with the daemon's own login
(`gh_config_dir`):

- `read`: planners, reviewers, stack reviewers, helpers, composed read,
  review and research agents, Scout. gh reads of every registered repo
  (runtimes/gh_guard lists them).
- `act`: builder-capability runs (build, fix, correction, fixup
  deliveries), never a helper: `read` plus comments, title, body and
  labels, review-thread replies and resolves, and CI re-runs, on the
  task's own PR only. Core confirms a thread or a workflow run belongs to
  that PR with the daemon's login before it allows the write
  (`verify_write`).

Never anyone's: `git push`, `gh pr create|ready|merge` and token reads.
Core publishes (runtimes/policy.CORE_PUBLISHES).

The 036 seam: `access_for` decides who gets gh and `GhCredential` which
credential they get. Today it is `ConfigDirCredential` (GH_CONFIG_DIR and
an allowRead of that dir); follow-up 036 swaps in a per-task installation
token, and no runtime code changes.

Accepted risk until 036: a sandboxed agent can read the daemon's gh login
file (gh_config_dir is in its allowRead). The token-read deny, the blanked
token names and the redaction of runtime events keep the token out of
transcripts and logs; a prompt-injected shell could still read it.
"""

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from switchboard.config import Config, repo_full_access

Level = Literal["read", "act"]
# The names that would override the pinned config dir (core/github.TOKEN_ENVS,
# spelled out so this module stays importable from a hook process).
TOKEN_ENVS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
LOGIN_SOURCE = "gh_config_dir"
ACCESS_EVENT = "run.runtime.gh_access"
WRITE_EVENT = "run.runtime.gh_write"
TASK_WRITE_EVENT = "agent.gh_write"
NO_PR_YET = "this task has no PR yet; Core opens it after review"
VERIFY_TIMEOUT = 20.0
# C0 (spike, 2026-10-23, codex-cli 0.159.3): thread/start accepts a `hooks`
# table in its config without an error, but neither `hooks/list` nor
# `config/read` shows it, a hook from the user layer is listed as
# `untrusted`, and no turn could prove that a PreToolUse deny stops a shell
# command (the Codex account is cooling down until Oct 27). Fail closed:
# full-access Codex builders get no gh (spec.gh None, token names blanked)
# until live check L-GH-5 passes; then set this True.
CODEX_HOOKS_PROVEN = False
CODEX_FALLBACK = "codex hooks unavailable"


@dataclass(frozen=True)
class OwnPr:
    """The task's own pull request: the only one an `act` run may write to."""

    slug: str
    number: int
    head_ref: str | None


class GhCredential(Protocol):
    """How a run's gh is signed in (the 036 seam)."""

    def env(self) -> dict[str, str]: ...
    def allow_read(self) -> tuple[Path, ...]: ...
    def describe(self) -> str: ...


@dataclass(frozen=True)
class ConfigDirCredential:
    """The daemon's own gh login: GH_CONFIG_DIR, read through the Claude
    sandbox's allowRead. 036 replaces this with a per-task installation
    token; nothing else changes."""

    gh_dir: Path

    def env(self) -> dict[str, str]:
        """GH_CONFIG_DIR and no prompts; every token name blanked, so an
        operator token in a full-access env cannot override the login that
        doctor reports."""
        return {
            "GH_CONFIG_DIR": str(self.gh_dir),
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
            **dict.fromkeys(TOKEN_ENVS, ""),
        }

    def allow_read(self) -> tuple[Path, ...]:
        return tuple(dict.fromkeys((self.gh_dir, _resolved(self.gh_dir))))

    def describe(self) -> str:
        return LOGIN_SOURCE


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


@dataclass(frozen=True)
class GhAccess:
    level: Level
    repo_slug: str  # the task's repo (what gh's `{owner}/{repo}` fills in)
    registered_slugs: tuple[str, ...]  # every repo in repos.yaml with `github`
    own_pr: OwnPr | None  # act only; read at every run open
    credential: GhCredential
    secret_paths: tuple[Path, ...]  # the gh dir, as given and resolved

    def event_data(self) -> dict[str, Any]:
        pr = self.own_pr
        return {
            "level": self.level,
            "login_source": self.credential.describe(),
            "own_pr": None if pr is None else f"{pr.slug}#{pr.number}",
        }

    def to_json(self) -> dict[str, Any]:
        """The hook process's context (runtimes/gh_hook)."""
        pr = self.own_pr
        return {
            "level": self.level,
            "repo_slug": self.repo_slug,
            "registered_slugs": list(self.registered_slugs),
            "own_pr": None
            if pr is None
            else {"slug": pr.slug, "number": pr.number, "head_ref": pr.head_ref},
            "gh_dir": str(self.secret_paths[0]) if self.secret_paths else "",
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "GhAccess":
        pr = data.get("own_pr")
        gh_dir = Path(str(data["gh_dir"]))
        cred = ConfigDirCredential(gh_dir)
        return cls(
            level="act" if data.get("level") == "act" else "read",
            repo_slug=str(data["repo_slug"]),
            registered_slugs=tuple(str(s) for s in data.get("registered_slugs", ())),
            own_pr=None
            if not isinstance(pr, dict)
            else OwnPr(str(pr["slug"]), int(pr["number"]), pr.get("head_ref")),
            credential=cred,
            secret_paths=cred.allow_read(),
        )


def _eligible(
    config: Config,
    repo_alias: str,
    pair_role: str | None,
    compose_ceiling: Any,
) -> bool:
    s = config.settings
    if s.gh_config_dir is None or s.worker_user:
        return False
    if not repo_full_access(config, repo_alias) or pair_role is not None:
        return False
    # A composed build agent is the Pair author (its own guard and login).
    if compose_ceiling is not None and (
        getattr(compose_ceiling, "pair_role", None) is not None
        or getattr(compose_ceiling, "capability", None) == "build"
    ):
        return False
    repo = next((r for r in config.repos if r.alias == repo_alias), None)
    return repo is not None and bool(repo.github)


def _level(capability: str, helper: bool, compose_ceiling: Any) -> Level:
    if capability == "build" and not helper and compose_ceiling is None:
        return "act"
    return "read"


def codex_fallback(
    config: Config,
    task: Any,
    *,
    capability: str,
    helper: bool = False,
    pair_role: str | None = None,
    compose_ceiling: Any = None,
    runtime: str = "claude",
) -> bool:
    """C0's fail-closed switch applies: a full-access Codex builder that
    would get gh, while Codex hooks are unproven (CODEX_HOOKS_PROVEN)."""
    return (
        not CODEX_HOOKS_PROVEN
        and runtime == "codex"
        and _eligible(config, task.repo, pair_role, compose_ceiling)
        and _level(capability, helper, compose_ceiling) == "act"
    )


def access_for(
    core: Any,
    config: Config,
    task: Any,
    *,
    capability: str,
    helper: bool = False,
    pair_role: str | None = None,
    compose_ceiling: Any = None,
    runtime: str = "claude",
) -> GhAccess | None:
    """The run's gh, or None: gh_config_dir unset, a server, a repo that is
    not full access, a Pair run (a composed build agent is one), a repo
    without `github`, or C0's Codex fallback. `act` for a build-capability
    run that is not a helper, else `read`. The own PR is read now (every
    run open), never cached."""
    if not _eligible(config, task.repo, pair_role, compose_ceiling):
        return None
    if codex_fallback(
        config, task, capability=capability, helper=helper, pair_role=pair_role,
        compose_ceiling=compose_ceiling, runtime=runtime,
    ):  # fmt: skip
        return None
    repo = config.repo(task.repo)
    level = _level(capability, helper, compose_ceiling)
    gh_dir = config.settings.gh_config_dir
    assert gh_dir is not None
    cred = ConfigDirCredential(gh_dir)
    registered = tuple(dict.fromkeys(str(r.github) for r in config.repos if r.github))
    return GhAccess(
        level=level,
        repo_slug=str(repo.github),
        registered_slugs=registered,
        own_pr=own_pr(core, task, str(repo.github)) if level == "act" else None,
        credential=cred,
        secret_paths=cred.allow_read(),
    )


# --- the own PR ---------------------------------------------------------------


def own_pr(core: Any, task: Any, slug: str | None = None) -> OwnPr | None:
    """The task's own PR, read now. Sources, in order: a target-PR
    delivery (`kv['workflow.target_pr.<wf_id>']`), a fix delivery's watched
    PR, the delivered task's watch or publication receipt, a composed
    parent's PR (on `slug`, the task's repo). None when no source answers
    (or one cannot be read: fail closed, every write is then denied)."""
    try:
        return _own_pr(core, task, slug)
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return None


def _own_pr(core: Any, task: Any, slug: str | None) -> OwnPr | None:
    from switchboard.workflow import records, targets

    conn = core.conn
    wf = records.workflow_for_task(core, task.id)
    if wf is not None and (n := targets.target_pr(core, wf.id)) is not None:
        return OwnPr(wf.repo_slug, n, wf.branch)
    row = conn.execute(
        "SELECT brief_json FROM task_sources WHERE task_id = ? AND source = ?"
        " ORDER BY rowid DESC LIMIT 1",
        (task.id, "pr_watch"),
    ).fetchone()
    if row is not None:
        label = json.loads(row["brief_json"] or "{}").get("external_label")
        watch = conn.execute(
            "SELECT slug, number, head_ref FROM pr_watches WHERE id = ?", (label,)
        ).fetchone()
        if watch is not None:
            head = watch["head_ref"] or (wf.branch if wf is not None else None)
            return OwnPr(watch["slug"], int(watch["number"]), head)
    watch = conn.execute(
        "SELECT slug, number, head_ref FROM pr_watches WHERE task_id = ?"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task.id,),
    ).fetchone()
    if watch is not None:
        head = watch["head_ref"] or (wf.branch if wf is not None else None)
        return OwnPr(watch["slug"], int(watch["number"]), head)
    if wf is not None:
        op = conn.execute(
            "SELECT receipt_json FROM publication_ops WHERE workflow_id = ?"
            " AND kind = 'pr' AND state = 'succeeded' AND receipt_json IS NOT NULL"
            " ORDER BY rowid DESC LIMIT 1",
            (wf.id,),
        ).fetchone()
        if op is not None:
            number = json.loads(op["receipt_json"]).get("number")
            if isinstance(number, int):
                return OwnPr(wf.repo_slug, number, wf.branch)
    if task.parent_id:
        from switchboard.compose import records as compose_records

        if compose_records.is_composed(core, task.parent_id):
            parent = compose_records.get(core, task.parent_id)
            if parent.pr_number is not None and slug:
                return OwnPr(slug, int(parent.pr_number), parent.branch)
    return None


# --- Core's check of a write --------------------------------------------------

_THREAD_QUERY = (
    "query($id: ID!) { node(id: $id) { __typename ... on PullRequestReviewThread"
    " { pullRequest { number repository { nameWithOwner } } } } }"
)
_ID = re.compile(r"^[A-Za-z0-9_=-]{1,200}$")


async def verify_write(
    config: Config,
    access: GhAccess,
    check: tuple[str, str],
    *,
    runner: Any = None,
    timeout: float | None = None,  # None: VERIFY_TIMEOUT
) -> str | None:
    """None when `check` (gh_guard's `("thread", id)` or `("run", id)`)
    belongs to the run's own PR, asked with the daemon's login; else the
    deny reason. Any error, timeout or unexpected shape denies."""
    from switchboard.core import github

    timeout = VERIFY_TIMEOUT if timeout is None else timeout
    pr = access.own_pr
    if pr is None:
        return NO_PR_YET
    auth = github.github_auth(config)
    if auth is None:
        return "Core could not confirm the write: GitHub is not set up"
    kind, ident = check
    if not _ID.fullmatch(str(ident)):
        return f"Core could not confirm the write: {kind} id {ident!r} is malformed"
    kw = {"runner": runner} if runner is not None else {}
    try:
        if kind == "thread":
            data = await asyncio.wait_for(
                github.gh_json(
                    auth,
                    [
                        "api",
                        "graphql",
                        "-f",
                        f"query={_THREAD_QUERY}",
                        "-f",
                        f"id={ident}",
                    ],
                    timeout,
                    **kw,
                ),
                timeout + 5,
            )
            node = (data or {}).get("data", {}).get("node") or {}
            got = node.get("pullRequest") or {}
            slug = (got.get("repository") or {}).get("nameWithOwner")
            number = got.get("number")
            if not isinstance(slug, str) or not isinstance(number, int):
                return (
                    f"Core could not confirm review thread {ident} belongs to"
                    f" PR #{pr.number}; try again"
                )
            if slug.casefold() != pr.slug.casefold() or number != pr.number:
                return (
                    f"review thread {ident} is on {slug}#{number}, not this task's"
                    f" own PR {pr.slug}#{pr.number}"
                )
            return None
        if kind == "run":
            if not str(ident).isdigit():
                return f"Core could not confirm the write: run id {ident!r}"
            data = await asyncio.wait_for(
                github.gh_json(
                    auth,
                    ["api", f"repos/{pr.slug}/actions/runs/{ident}"],
                    timeout,
                    **kw,
                ),
                timeout + 5,
            )
            branch = (data or {}).get("head_branch")
            full = ((data or {}).get("repository") or {}).get("full_name")
            if not isinstance(branch, str) or not isinstance(full, str):
                return (
                    f"Core could not confirm workflow run {ident} belongs to"
                    f" PR #{pr.number}; try again"
                )
            if full.casefold() != pr.slug.casefold() or pr.head_ref is None:
                return (
                    f"workflow run {ident} is not a run of this task's own PR"
                    f" {pr.slug}#{pr.number}"
                )
            if branch != pr.head_ref:
                return (
                    f"workflow run {ident} ran on {branch}, not on this task's own"
                    f" PR's branch {pr.head_ref}"
                )
            return None
    except (github.GitHubError, TimeoutError, OSError, ValueError, AttributeError):
        return f"Core could not confirm the {kind} {ident} with GitHub; try again"
    return f"Core could not confirm the write ({kind})"

"""The PRs a native session opens (091 Task 3; spec 2026-11-25-091 §7.2).

The session opens its PRs itself (`gh pr create`, allowed by the floor);
RunManager.tool_result hands each PR URL the call printed to `record`, which
reads the PR's files and draft flag from GitHub, writes its `native_prs` row
with a role, starts its PR watch (as a delivery PR's) and records
`native.pr_recorded`. Recording is idempotent per PR; a failure is a
`native.pr_record_failed` task event, never the session's tool call failing.
"""

import json
import logging
import re
from typing import Any, Literal

from switchboard.native import store
from switchboard.native.store import NativePr

log = logging.getLogger(__name__)

URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
RECORDED = "native.pr_recorded"
RECORD_FAILED = "native.pr_record_failed"
NOT_OURS = "native.pr_not_ours"  # fix round 1: its head is not this task's
DOCS_DIR = "docs/"


def role_of(
    files: list[str], docs_dirs: tuple[str, ...]
) -> Literal["plan", "implementation"]:
    """`plan` only when every file is under one of `docs_dirs` or ends
    `.md` (and there is at least one file); else `implementation`."""
    dirs = tuple(d.rstrip("/") + "/" for d in docs_dirs if d and d.strip("/"))

    def docs(path: str) -> bool:
        return path.endswith(".md") or path.startswith(dirs)

    return "plan" if files and all(docs(f) for f in files) else "implementation"


def creates_pr(command: Any) -> bool:
    """`command` has a plain `gh pr create` part, read by Core's lexer the
    way the floor's guard reads it (a line it cannot read: no)."""
    from switchboard.runtimes import pair_guard
    from switchboard.runtimes.approval_kind import split_commands, unwrap

    if not isinstance(command, str):
        return False
    segments = split_commands(pair_guard.heredoc_messages(command)[0])
    for seg in segments or []:
        run = unwrap(seg)
        words = run[0] if run else []
        if words[:1] == ["rtk"]:
            words = words[2:] if words[1:2] == ["proxy"] else words[1:]
        if not words or pair_guard.program(words[0]) != "gh":
            continue
        args = words[1:]
        while args[:1] in (["-R"], ["--repo"]):
            args = args[2:]
        if args[:2] == ["pr", "create"]:
            return True
    return False


def _text(content: Any) -> str:
    """A tool result's text: Claude's string, or its text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    try:
        return json.dumps(content)
    except (TypeError, ValueError):
        return str(content)


def urls_in(content: Any) -> list[str]:
    """Each PR URL in a tool result, once, in order."""
    found = [m.group(0) for m in URL.finditer(_text(content))]
    return list(dict.fromkeys(found))


def _failed(core: Any, task_id: str, run_id: str, url: str, reason: str) -> None:
    try:
        core.record_event(
            "task", task_id, RECORD_FAILED, run_id=run_id, url=url, reason=reason[:300]
        )
    except Exception:
        log.exception("could not record %s for %s", RECORD_FAILED, task_id)


# 091 final fix C2: what the task's pre-push hook let go, not the reader's
def _pushed_by_hook(manager: Any, task_id: str) -> set[tuple[str, str]]:
    """Every (remote ref, sha) this task's pre-push hook let go
    (native/push_hook.py, `<hooks dir>/pushed`)."""
    from switchboard.native import push_hook

    state = manager.config.settings.db_path.parent
    return push_hook.pushed(push_hook.hooks_dir(state, task_id))


# end 091 final fix C2


async def _title(auth: Any, slug: str, number: int) -> str:
    """091 Task 8: the PR's title; "" when GitHub does not say (the ping then
    uses the task's title)."""
    from switchboard.core.github import GitHubError
    from switchboard.prwatch import gh_reads

    try:
        return await gh_reads.pr_title(auth, slug, number)
    except (GitHubError, ValueError):  # ReadError, RateLimited: cosmetic
        return ""


async def record(manager: Any, run_id: str, url: str) -> NativePr | None:
    """The PR `url` that the native run `run_id` opened, recorded: its row
    (role from its files, the draft flag from GitHub), its PR watch
    (`origin="delivery"`, the task's id) and `native.pr_recorded`, in one
    transaction. None: already recorded, or not recorded (a
    `native.pr_record_failed` event says why). Never raises."""
    from switchboard.core.github import github_auth
    from switchboard.prwatch import gh_reads
    from switchboard.prwatch import store as prwatch_store

    core = manager.core
    try:
        task_id = core.get_run(run_id).task_id
    except Exception:
        log.exception("native PR %s: run %s not found", url, run_id)
        return None
    try:
        m = URL.fullmatch(url)
        if m is None:
            _failed(core, task_id, run_id, url, "not a pull request URL")
            return None
        task = core.get_task(task_id)
        repo = manager.config.repo(task.repo)
        slug, number = m.group(1), int(m.group(2))
        if not repo.github or slug.casefold() != repo.github.casefold():
            _failed(core, task_id, run_id, url, f"not the task's repo ({repo.github})")
            return None
        slug = repo.github
        if store.pr_for(core, slug, number) is not None:
            return None
        auth = github_auth(manager.config)
        if auth is None:
            _failed(core, task_id, run_id, url, "GitHub is not set up (gh_config_dir)")
            return None
        try:
            files = await gh_reads.pr_files(auth, slug, number)
            state = await gh_reads.pr_state(auth, slug, number)
            title = await _title(auth, slug, number)  # 091 Task 8
        except Exception as exc:
            _failed(
                core, task_id, run_id, url,
                f"could not read the PR from GitHub ({type(exc).__name__}: {exc})",
            )  # fmt: skip
            return None
        # fix round 1: only a PR from the task's own branch or (091 final fix
        # C2) one whose head ref and head SHA this task's pre-push hook let go
        ours = {b for b in (task.branch, core.get_run(run_id).branch) if b}
        pushed = _pushed_by_hook(manager, task_id)
        if (
            state.head_ref not in ours
            and (f"refs/heads/{state.head_ref}", state.head_sha) not in pushed
        ):
            core.record_event(
                "task", task_id, NOT_OURS, run_id=run_id, url=url,
                head=state.head_ref,
            )  # fmt: skip
            return None
        docs_dirs = tuple(d for d in (repo.plan_docs_dir, DOCS_DIR) if d)
        role = role_of(files, docs_dirs)
        with core.tx():
            row = store.add_pr_tx(
                core, task_id, slug=slug, number=number, url=state.url or url,
                role=role, draft=state.is_draft, title=title,
            )  # fmt: skip
            if row is None:
                return None
            prwatch_store.start_watch_tx(
                core.conn, slug=slug, number=number, url=row.url, task_id=task_id,
                origin="delivery", now=core.clock(),
                settings=manager.config.settings.pr_watch,
            )  # fmt: skip
            core._event(
                "task", task_id, RECORDED, run_id=run_id, slug=slug, number=number,
                url=row.url, role=role, draft=row.draft,
            )  # fmt: skip
        # 091 Task 8: a PR recorded ready asks its reviewers on Slack, off this
        # call (`park` and the tool result never wait on Slack)
        if not row.draft:
            from switchboard.native import review_ping

            try:
                manager._spawn_helper(review_ping.ping_safely(manager, row))
            except Exception:
                log.exception("native PR %s: the review ping was not started", url)
        # end 091 Task 8
        # 091 Task 6: "Plan PR opened" / "PR opened" for a PR recorded ready
        if not row.draft:
            try:
                opened(manager.core, manager.notify_operator, row)
            except Exception:
                log.exception("native PR %s: the opened notice failed", url)
        # end 091 Task 6
        return row
    except Exception as exc:
        log.exception("native PR %s of run %s not recorded", url, run_id)
        _failed(core, task_id, run_id, url, f"{type(exc).__name__}: {exc}")
        return None


# 091 Task 6
def opened(core: Any, post: Any, row: NativePr) -> bool:
    """The one-line notice that `row` (not a draft) is out; once per PR."""
    from switchboard.native import status

    kind, label = (
        (status.PLAN_PR_OPENED, "Plan PR opened")
        if row.role == "plan"
        else (status.PR_OPENED, "PR opened")
    )
    return status.notify_once(
        core, post, row.task_id, kind, str(row.number), f"{label}: {row.url}"
    )


# end 091 Task 6

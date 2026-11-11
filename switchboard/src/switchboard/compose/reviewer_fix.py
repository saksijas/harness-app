"""002a reviewer-fix (spec 2026-11-10-071-merge-lane-design D10, D11): a
review agent's verdict may carry a small mechanical fix as a diff. The
reviewer stays read-only (015): it never writes. Core never writes in a task
worktree either (M4S `WORKTREE_WRITERS`). Core builds the fix as a separate,
labelled commit on the repo side (a temporary index, `apply --cached`,
`commit-tree` on the reviewed head, a keep-ref), and the task's idle build
agent whose HEAD is that head fast-forwards to it in its own worktree when
the orchestrator hands it the notebook line. A fresh review covers the new
head like any other; Core never publishes the fix and never counts it as
reviewed.

Harness's bounds, as code: only modified existing files (no new, deleted,
renamed or binary file, no mode change), at most MAX_FILES files and
MAX_LINES changed lines, every path in the reviewed change and none agent
config. Only a `changes` verdict carries one, and it names the findings it
fixes. Behind `review.reviewer_fix` (off until 008 judges it). A refused or
non-applying fix builds no commit and no ref: one Core line hands its
findings to the builder as ordinary findings, and the tool's answer tells
the reviewer why.
"""

import asyncio
import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.compose import notebook, records
from switchboard.core import worktrees
from switchboard.core.service import Core
from switchboard.core.worktrees import NO_GLOBAL_GIT_CONFIG, WorktreeError

log = logging.getLogger(__name__)

MAX_FILES, MAX_LINES, MAX_PATCH, NOTE_MAX = 3, 50, 20_000, 200
EVENT = "compose.reviewer_fix"
REF_PREFIX = "refs/switchboard/reviewer-fix/"
AUTHOR = ("Switchboard reviewer-fix", "reviewer-fix@example.com")
GIT_TIMEOUT = 30.0
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
# Header lines that make a diff more than a modification of existing files.
_NOT_A_MODIFICATION = (
    "new file mode", "deleted file mode", "rename from", "rename to",
    "copy from", "copy to", "old mode", "new mode", "similarity index",
    "dissimilarity index", "Binary files", "GIT binary patch",
)  # fmt: skip

OFF = "reviewer-fix is off (review.reviewer_fix)"


class Refused(Exception):
    """A fix Core does not apply; the message is plain words."""


@dataclass(frozen=True)
class Parsed:
    files: tuple[str, ...]
    lines: int


def on(config: Any) -> bool:
    return bool(config.settings.review.reviewer_fix)


def _path(raw: str, prefix: str) -> str:
    from switchboard.workflow.schemas import _rel_path

    if not raw.startswith(prefix) or raw.startswith(f'{prefix}"'):
        raise Refused(f"a file header is not {prefix}<path>")
    path = raw[len(prefix) :].split("\t", 1)[0]
    try:
        return _rel_path(path)
    except ValueError as exc:
        raise Refused(f"{path!r} is not a plain repo path") from exc


def parse(patch: str) -> Parsed:
    """The diff's files and changed-line count, or Refused (the bounds)."""
    if not isinstance(patch, str) or not patch.strip():
        raise Refused("the patch is empty")
    if len(patch) > MAX_PATCH:
        raise Refused(f"the patch is over {MAX_PATCH} characters")
    files: list[str] = []
    lines = 0
    old: str | None = None
    left = right = 0  # the open hunk's old and new lines still to come
    for line in patch.splitlines():
        if left or right:  # inside a hunk: its header's counts say where it ends
            tag = line[:1]
            if tag == "\\":
                continue  # "\ No newline at end of file"
            if (
                tag not in (" ", "-", "+", "")
                or (tag == "-" and not left)
                or (tag == "+" and not right)
            ):
                raise Refused("a hunk does not match its header")
            left -= tag in (" ", "", "-")
            right -= tag in (" ", "", "+")
            lines += tag in ("-", "+")
            continue
        if line.startswith(_NOT_A_MODIFICATION):
            raise Refused("it only may modify existing files (no new, deleted,"
                          " renamed, binary or mode change)")  # fmt: skip
        if line.startswith(("diff --git ", "index ", "\\")):
            continue
        if line.startswith("--- "):
            old = _path(line[4:], "a/")
            continue
        if line.startswith("+++ "):
            new = _path(line[4:], "b/")
            if old != new:
                raise Refused("a file is renamed or created")
            if new in files:
                raise Refused(f"{new} appears twice")
            files.append(new)
            old = None
            continue
        if (m := _HUNK.match(line)) is not None:
            if not files or old is not None:
                raise Refused("a hunk comes before its file header")
            left, right = int(m[1] or 1), int(m[2] or 1)
            continue
        if line.strip():
            raise Refused("the patch is not a unified diff")
    if not files or lines == 0:
        raise Refused("the patch changes nothing")
    if len(files) > MAX_FILES:
        raise Refused(f"it touches {len(files)} files (at most {MAX_FILES})")
    if lines > MAX_LINES:
        raise Refused(f"it changes {lines} lines (at most {MAX_LINES})")
    return Parsed(tuple(files), lines)


def check_paths(parsed: Parsed, changed: list[str]) -> None:
    """Every path is in the reviewed change and none is agent config."""
    from switchboard.workflow import gitops

    if hits := gitops.agent_config_paths(list(parsed.files)):
        raise Refused(f"{hits[0]} is agent config: only the builder changes it")
    outside = [p for p in parsed.files if p not in set(changed)]
    if outside:
        raise Refused(f"{outside[0]} is not in the reviewed change")


def build_commit(
    repo: Any, head: str, patch: str, message: str, ref_prefix: str, at: str
) -> str:
    """The fix as a commit whose one parent is `head`, built in a temporary
    index on the repo side (never a worktree), kept by the ref
    `<ref_prefix><sha12>` (created only when absent). Refused when it does
    not apply. Blocking git."""
    if not _HEX40.fullmatch(head):
        raise Refused("the reviewed head is not a commit")
    with tempfile.TemporaryDirectory(prefix="sb-reviewer-fix-") as tmp:
        index, diff = Path(tmp) / "index", Path(tmp) / "fix.patch"
        diff.write_text(patch if patch.endswith("\n") else patch + "\n")
        name, email = AUTHOR
        env = {
            **NO_GLOBAL_GIT_CONFIG,
            "GIT_INDEX_FILE": str(index),
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
            "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at,
        }  # fmt: skip

        def git(*args: str) -> str:
            return worktrees._run_git(
                repo.path, list(args), extra_env=env, timeout=GIT_TIMEOUT
            )

        git("read-tree", head)
        try:
            git("apply", "--cached", "--check", str(diff))
        except WorktreeError as exc:
            raise Refused("the patch does not apply at the reviewed head") from exc
        git("apply", "--cached", str(diff))
        tree = git("write-tree")
        commit = git("commit-tree", tree, "-p", head, "-m", message)
        if not _HEX40.fullmatch(commit):
            raise Refused("git did not return a commit")
        git("update-ref", f"{ref_prefix}{commit[:12]}", commit, "0" * 40)
    return commit


def _head(repo: Any, worktree: str) -> str | None:
    from switchboard.workflow import gitops

    path = Path(worktree)
    code, out, _ = gitops._git_raw(
        repo, ["rev-parse", "--verify", "-q", "HEAD^{commit}"],
        admin_dir=gitops.admin_dir(repo, path), work_tree=path,
    )  # fmt: skip
    return out.strip() if code == 0 else None


async def _target(core: Core, repo: Any, agent: records.Agent, head: str) -> str:
    """The task's one idle build agent whose HEAD is `head`, or Refused."""
    idle = [
        (a.agent_id, core.get_task(a.agent_id).worktree)
        for a in records.agents(core, agent.task_id)
        if a.capability == "build" and a.state == "idle"
    ]
    found = []
    for agent_id, worktree in idle:
        if worktree and await asyncio.to_thread(_head, repo, worktree) == head:
            found.append(agent_id)
    if len(found) != 1:
        raise Refused(
            "no idle build agent is at the reviewed head"
            if not found
            else "more than one build agent is at the reviewed head"
        )
    return found[0]


def ids(fix: dict) -> str:
    return ", ".join(str(n) for n in fix["findings"])


def refused_line(review_id: str, fix: dict, why: str) -> str:
    return (
        f"{review_id} reviewer-fix not applied ({why}): findings {ids(fix)} go"
        f" to the builder as ordinary findings ({fix['note']})"
    )


def line(review_id: str, build_id: str, head: str, commit: str, parsed: Parsed) -> str:
    n = len(parsed.files)
    return (
        f"{review_id} reviewer-fix: commit {commit[:12]} for {build_id}"
        f" ({n} file{'' if n == 1 else 's'}, {parsed.lines} lines): {build_id}"
        f" fast-forwards to it (git merge --ff-only {commit}) and pushes; a"
        f" fresh review checks only the fix ({head[:12]}..{commit[:12]})"
    )


async def on_verdict(manager: Any, core: Core, agent: records.Agent, body: dict) -> str:
    """After a recorded verdict: build its `fix`, if any. The note for the
    tool's answer ('' when the verdict has no fix). Never raises."""
    fix = body.get("fix")
    if not fix or agent.capability != "review":
        return ""
    why = ""
    try:
        if not on(manager.config):
            raise Refused(OFF)
        if body.get("kind") != "changes":
            raise Refused("a fix rides only a `changes` verdict")
        from switchboard.compose import review_pipeline

        parsed = parse(fix["patch"])
        head = str(agent.checkout_ref or "")
        if not _HEX40.fullmatch(head):
            raise Refused("the review has no reviewed commit")
        repo = manager.config.repo(core.get_task(agent.task_id).repo)
        try:
            _, changed = await asyncio.to_thread(
                review_pipeline.changed_paths, repo, head
            )
        except (WorktreeError, ValueError) as exc:
            raise Refused("the reviewed change could not be read") from exc
        check_paths(parsed, changed)
        build_id = await _target(core, repo, agent, head)
        message = (
            f"reviewer-fix: {ids(fix)}\n\n{fix['note']}\n\n"
            f"Reviewer-Fix: {agent.agent_id}\nReviewed-Head: {head}\n"
        )
        try:
            commit = await asyncio.to_thread(
                build_commit, repo, head, fix["patch"], message,
                f"{REF_PREFIX}{agent.agent_id}/", core.clock().isoformat(),
            )  # fmt: skip
        except WorktreeError as exc:
            raise Refused("git could not build the commit") from exc
    except Refused as exc:
        why = str(exc)
    except Exception:
        log.exception("reviewer-fix of %s failed", agent.agent_id)
        why = "Core could not build it"
    if why:
        if why != OFF:  # off: the verdict only, as before 002a
            with core.tx():
                notebook.core_line_tx(
                    core, agent.task_id, refused_line(agent.agent_id, fix, why)
                )
        return (
            f" Core did not apply your fix: {why}. Your findings go to the"
            " builder as usual."
        )
    with core.tx():
        core._event(
            "task", agent.agent_id, EVENT, build_agent=build_id, head=head,
            commit=commit, files=list(parsed.files), lines=parsed.lines,
            findings=fix["findings"],
        )  # fmt: skip
        notebook.core_line_tx(
            core, agent.task_id, line(agent.agent_id, build_id, head, commit, parsed)
        )
    return (
        f" Core built your fix as commit {commit[:12]} for {build_id}; the"
        " orchestrator hands it to the builder, and a fresh review checks it."
    )

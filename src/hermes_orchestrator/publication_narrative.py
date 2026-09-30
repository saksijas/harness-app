"""The readable facts one Harness pull-request body is written from.

INFRA-455. ``codex_queue.publication_content`` is a PURE function: it
takes a wake event, its manifest, and -- new here -- one
:class:`PublicationNarrative`, and returns a title and a body. It does
no I/O at all. Everything in a narrative therefore has to be read
BEFORE that call, by the caller, and every one of those reads is
individually fallible: a narrative field that could not be read is
simply absent, and an absent field degrades the rendered body (down to
the pre-INFRA-455 text in the limit) but NEVER fails a publication.

The three inputs and their authoritative sources, each confirmed
read-only against the live state database before it was relied on:

``issue_title``
    ``work_nodes.title`` for the bound roadmap node -- the column is
    ``NOT NULL`` and, live, exactly ONE roadmap row has an empty title
    (``roadmap:ao-388``); every other row carries real prose, including
    all twelve of the most recent candidate wakes.
    ``work_nodes.deliverable``, by contrast, is empty on DOZENS of rows,
    which is why the title -- not the deliverable -- is the title
    source. (Both are live observations of a table this system writes
    continuously, so exact row counts drift by the hour and none is
    quoted here: the *shapes* are what this module relies on, and the
    query below is what makes the one empty title harmless. Read
    2026-09-21: 627 roadmap rows, 1 empty title, 65 empty deliverables.)

``commits``
    ``git log --reverse --no-merges base..candidate`` in the project's
    primary checkout (``ProjectConfig.repo_path``). The candidate was
    built in a worktree of that same repository, so its objects are in
    that object store even after the worktree is gone.

``issue_base_url``
    The Linear URL rule this codebase ALREADY has -- ``remote/views.py``
    builds ``f"{base.rstrip('/')}/{issue_id}"`` -- applied to a base
    DISCOVERED from the operator's own stored data rather than invented:
    the ``https://linear.app/<workspace>/issue`` prefix of a URL already
    written into some ``work_nodes.deliverable`` of the same project.
    Live (read 2026-09-21: 450 such rows across both projects), every
    one of them names the same workspace -- and because a workspace is
    really per ISSUE while this read is per PROJECT, that agreement is
    ENFORCED rather than assumed: a project whose rows name two
    workspaces gets no link line and a warning, not a link into a
    workspace the reader cannot open. No Linear base URL is stored
    anywhere else (no column, no setting), and inventing one is out of
    scope, so a project with no such row simply gets no link line.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hermes_orchestrator.manifests import CandidateManifest, WakeEvent

if TYPE_CHECKING:  # pragma: no cover - typing only
    from hermes_orchestrator.config import Settings
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.git import GitRunner


@dataclass(frozen=True, slots=True)
class PublicationNarrative:
    """The human facts about one candidate, all of them optional.

    ``commits`` is ordered OLDEST FIRST (the order a reader wants) and
    holds ``(subject, body)`` exactly as git printed it -- unparsed, so
    the pure renderer owns every formatting decision.
    """

    issue_title: str | None = None
    commits: tuple[tuple[str, str], ...] = ()
    issue_base_url: str | None = None


def candidate_pull_request_title(
    issues: Sequence[str], candidate_sha: str
) -> str:
    """The pre-INFRA-455 candidate pull-request title, ``"<issues>:
    candidate <sha12>"``, where ``<issues>`` is EVERY issue the
    candidate's manifest names, comma-joined in manifest order.

    ``codex_queue.publication_content`` renders it for every candidate
    with no readable narrative; INFRA-469's corrections close reads it
    back to recognise a pull request Harness opened before its
    publication journal existed. One builder, so the two cannot drift.
    """

    return f"{', '.join(issues)}: candidate {candidate_sha[:12]}"


#: The narrative of a candidate nothing could be read for: renders the
#: pre-INFRA-455 title and body, byte for byte.
EMPTY_NARRATIVE = PublicationNarrative()

#: ``(project_key, event, manifest) -> PublicationNarrative``. Wired in
#: ``merge_flow`` beside ``publication_target``; never called anywhere
#: outside a ``try``/``except`` (see
#: ``reviewer_delivery_preflight._publication_refusal``).
PublicationNarrator = Callable[
    [str, WakeEvent, CandidateManifest], PublicationNarrative
]

#: Every read here degrades to "absent" rather than raising, which is
#: correct -- and, with no signal at all, undetectable. The NUL-argv bug
#: this module shipped its first version with is the proof: it would have
#: made :func:`read_commits` return ``()`` on every production call and
#: nothing -- no test, no log, no counter, no journal event -- would have
#: said so. The same class of regression (a relocated ``repo_path`` after
#: INFRA-385, a pruned worktree whose objects were GC'd, a rename of
#: ``work_nodes.title``) would silently return every pull request to the
#: pre-INFRA-455 text, indefinitely. So each branch says which read
#: failed, at DEBUG because it is not an error; the caller
#: (``reviewer_delivery_preflight``) warns once. No rendered body, no
#: credential path and no token is ever logged.
_LOG = logging.getLogger(__name__)

#: A git object name we are willing to put in an argv vector.
_SHA = re.compile(r"[0-9a-f]{7,40}")

#: The record/field separators ``git log --format`` writes for us: ASCII
#: RS between commits and NUL between a commit's subject and body, so a
#: subject or body containing newlines can never be misparsed.
_RECORD = "\x1e"
_FIELD = "\x00"

#: The same two separators as git's own ``--format`` escapes. They have
#: to be written this way: an argv element may not contain a literal NUL
#: at all (``subprocess`` raises ``ValueError: embedded null byte``), so
#: git is asked to emit them rather than handed them.
_FORMAT = "--format=%s%x00%b%x1e"

#: Read at most this many commits. A squash-of-forty candidate is real;
#: an unbounded log on a long-lived branch is not worth the bytes.
_MAX_COMMITS = 120

#: ``https://linear.app/<workspace>/issue`` -- the base the existing
#: ``{base}/{issue_id}`` rule is applied to.
_LINEAR_BASE = re.compile(r"(https://linear\.app/[^\s/]+/issue)/")


def read_node_title(database: Database, project_key: str, issue_id: str) -> str | None:
    """The bound roadmap node's issue title, or ``None``.

    ``AND trim(title) <> ''`` because one issue can have MORE THAN ONE
    roadmap row: live, two ``(project_key, issue_id)`` pairs do, one of
    them INFRA-388 (``roadmap:agent-orchestration:infra-388`` carries the
    prose, ``roadmap:ao-388`` carries ``''``). Without the filter
    ``ORDER BY node_id LIMIT 1`` takes the first row rather than the
    first TITLED one, so the right title is read by lexical luck and a
    sibling that sorts earlier silently downgrades the title to a commit
    subject. The Python-side whitespace check below stays: SQLite's
    ``trim()`` removes spaces only, so a tab-only title passes this
    filter.
    """

    try:
        rows = database.execute(
            "SELECT title FROM work_nodes "
            "WHERE project_key = ? AND issue_id = ? AND kind = 'roadmap' "
            "AND trim(title) <> '' "
            "ORDER BY node_id LIMIT 1",
            (project_key, issue_id),
        ).fetchall()
    except Exception:
        _LOG.debug(
            "node title unreadable for %s in %s: no title in the body",
            issue_id,
            project_key,
            exc_info=True,
        )
        return None
    if not rows:
        _LOG.debug(
            "no titled roadmap node for %s in %s: no title in the body",
            issue_id,
            project_key,
        )
        return None
    return _text(rows[0][0]) or None


def read_issue_base_url(database: Database, project_key: str) -> str | None:
    """This project's ``https://linear.app/<workspace>/issue`` base, as
    observed in its own nodes' deliverables, or ``None``.

    The base is read per PROJECT while a Linear workspace is really per
    ISSUE, so EXACTLY ONE observed base is the condition, not the first
    one found: a single mistaken deliverable naming another workspace
    would otherwise mislabel every future pull request in the project
    with a link into a workspace the reader cannot open, and nothing
    would detect it. Live, all 451 rows name one workspace
    (``jo-solutions``) -- this makes that observation an invariant rather
    than a coincidence, and a project whose rows disagree simply gets no
    link line, exactly like a project with no such row.
    """

    found: set[str] = set()
    try:
        cursor = database.execute(
            "SELECT deliverable FROM work_nodes "
            "WHERE project_key = ? AND deliverable LIKE ?",
            (project_key, "%https://linear.app/%/issue/%"),
        )
        for row in cursor:
            base = _LINEAR_BASE.search(_text(row[0]))
            if base is not None:
                found.add(base.group(1))
                # Two is already the answer: stop reading rows.
                if len(found) > 1:
                    break
    except Exception:
        _LOG.debug(
            "issue base url unreadable for %s: no link line in the body",
            project_key,
            exc_info=True,
        )
        return None
    if len(found) > 1:
        _LOG.warning(
            "%s names more than one linear workspace (%s): no link line in "
            "the body until its deliverables agree",
            project_key,
            ", ".join(sorted(found)),
        )
        return None
    if not found:
        _LOG.debug(
            "no issue base url observed for %s: no link line in the body",
            project_key,
        )
        return None
    return found.pop()


def read_commits(
    runner: GitRunner,
    repo_path: Path,
    *,
    base_sha: str,
    candidate_sha: str,
) -> tuple[tuple[str, str], ...]:
    """``base..candidate``'s ``(subject, body)`` pairs, oldest first.

    Every failure mode returns ``()``: a path that is not a repository,
    an unreadable or shallow clone, a sha that is not present, a
    subprocess error, a timeout (``GitRunner`` raises ``GitError`` for
    both of the last two), or a non-zero exit for any other reason.
    """

    if not _SHA.fullmatch(base_sha) or not _SHA.fullmatch(candidate_sha):
        _LOG.debug(
            "a publication sha is not a git object name: rendering the prior "
            "text (base=%r candidate=%r)",
            base_sha,
            candidate_sha,
        )
        return ()
    try:
        result = runner.run(
            (
                "git",
                "log",
                "--reverse",
                "--no-merges",
                f"--max-count={_MAX_COMMITS}",
                _FORMAT,
                f"{base_sha}..{candidate_sha}",
                "--",
            ),
            repo_path,
        )
    except Exception:
        _LOG.debug(
            "commit read failed in %s for %s..%s: rendering the prior text",
            repo_path,
            base_sha,
            candidate_sha,
            exc_info=True,
        )
        return ()
    if result.returncode != 0:
        _LOG.debug(
            "commit read exited non-zero (%d) in %s for %s..%s: rendering "
            "the prior text",
            result.returncode,
            repo_path,
            base_sha,
            candidate_sha,
        )
        return ()
    commits: list[tuple[str, str]] = []
    for record in result.stdout.split(_RECORD):
        if not record.strip():
            continue
        subject, _, body = record.lstrip("\n").partition(_FIELD)
        commits.append((subject, body))
    return tuple(commits)


def build_publication_narrator(
    *,
    settings: Settings,
    database: Database,
    runner: GitRunner | None = None,
) -> PublicationNarrator:
    """The production narrator: three independent reads, each of which
    contributes its field or nothing at all."""

    from hermes_orchestrator.git import SubprocessGitRunner

    git = runner if runner is not None else SubprocessGitRunner(timeout=20.0)

    def narrate(
        project_key: str, event: WakeEvent, manifest: CandidateManifest
    ) -> PublicationNarrative:
        issue_id = (
            manifest.linear_issues[0] if manifest.linear_issues else event.issue_id
        )
        title = read_node_title(database, project_key, issue_id)
        base_url = read_issue_base_url(database, project_key)
        commits: tuple[tuple[str, str], ...] = ()
        repo_path = _repo_path(settings, project_key)
        if repo_path is not None:
            commits = read_commits(
                git,
                repo_path,
                base_sha=manifest.base_sha,
                candidate_sha=manifest.candidate_sha,
            )
        return PublicationNarrative(
            issue_title=title, commits=commits, issue_base_url=base_url
        )

    return narrate


def _repo_path(settings: Settings, project_key: str) -> Path | None:
    try:
        return Path(settings.projects[project_key].repo_path)
    except Exception:
        _LOG.debug(
            "no configured repo_path for %s: no commits in the body",
            project_key,
            exc_info=True,
        )
        return None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""

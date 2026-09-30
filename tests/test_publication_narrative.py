"""INFRA-455: the three fallible reads a readable pull-request body needs.

``publication_content`` is pure, so these reads are what actually has to
work in production -- and what actually has to degrade rather than raise.
Every row and every commit below has the shape the live state database
and the live repository carry: ``work_nodes`` rows with the real column
set, a real git repository read with the real ``SubprocessGitRunner``,
and a ``deliverable`` carrying the operator's own Linear URL.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.git import GitError, GitResult, SubprocessGitRunner
from hermes_orchestrator.publication_narrative import (
    read_commits,
    read_issue_base_url,
    read_node_title,
)

PROJECT = "agent-orchestration"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _node(
    database: Database,
    *,
    node_id: str,
    issue_id: str | None,
    title: str,
    deliverable: str | None,
    project_key: str = PROJECT,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes (node_id, schema_version, project_key, "
            "kind, issue_id, title, deliverable, state, created_at, "
            "updated_at) VALUES (?, 1, ?, 'roadmap', ?, ?, ?, 'running', "
            "'2026-09-22T03:00:00+00:00', '2026-09-22T03:00:00+00:00')",
            (node_id, project_key, issue_id, title, deliverable),
        )


def _repository(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "Harness",
        "GIT_AUTHOR_EMAIL": "harness@example.invalid",
        "GIT_COMMITTER_NAME": "Harness",
        "GIT_COMMITTER_EMAIL": "harness@example.invalid",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(root),
    }

    def run(*args: str) -> str:
        return subprocess.run(
            ("git", *args),
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    run("init", "--quiet", "--initial-branch", "main")
    (root / "app.py").write_text("one\n")
    run("add", "-A")
    run("commit", "--quiet", "-m", "INFRA-455: the base commit")
    (root / "app.py").write_text("two\n")
    run("add", "-A")
    run(
        "commit",
        "--quiet",
        "-m",
        "INFRA-455: fold the machine ids into a details block\n\n"
        "The body survives, the trailer does not.\n\n"
        "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>\n",
    )
    (root / "app.py").write_text("three\n")
    run("add", "-A")
    run("commit", "--quiet", "-m", "INFRA-455: record the contract")
    return root


class _Runner:
    """The REAL :class:`SubprocessGitRunner` -- the production runner, so
    the production argv is really executed -- or a configured failure.
    Those are the only two shapes production can present to
    :func:`read_commits`, and the real class is what makes this the
    regression test for the NUL-argv bug: a ``--format`` argument
    carrying a literal NUL makes ``subprocess`` raise ``ValueError:
    embedded null byte``, which ``SubprocessGitRunner.run`` does NOT
    translate, so it would escape to ``read_commits``.
    """

    def __init__(self, *, fails: BaseException | None = None) -> None:
        self.fails = fails
        self.calls: list[tuple[str, ...]] = []
        self._real = SubprocessGitRunner(timeout=20.0)

    def run(
        self,
        args: tuple[str, ...],
        cwd: Path,
        *,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> GitResult:
        self.calls.append(args)
        if self.fails is not None:
            raise self.fails
        return self._real.run(args, cwd, input=input, env=env)


def _shas(root: Path) -> tuple[str, str]:
    listed = subprocess.run(
        ("git", "log", "--reverse", "--format=%H"),
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return listed[0], listed[-1]


def test_node_title_is_read_for_the_bound_issue(database: Database) -> None:
    """``work_nodes.title`` is the issue-title source: the column is NOT
    NULL and live rows carry real prose."""

    _node(
        database,
        node_id="roadmap:ao-455",
        issue_id="INFRA-455",
        title=(
            "Harness pull requests must be human-readable: real title, "
            "what/why/files/verification body, machine ids folded"
        ),
        deliverable=None,
    )
    _node(
        database,
        node_id="roadmap:ao-432",
        issue_id="INFRA-432",
        title="Worktree cleanup must not reclaim a checkout a live process is using",
        deliverable=None,
    )

    assert read_node_title(database, PROJECT, "INFRA-432") == (
        "Worktree cleanup must not reclaim a checkout a live process is using"
    )
    # No node, another project's node, and an unbound node all read as
    # absent rather than raising.
    assert read_node_title(database, PROJECT, "INFRA-999") is None
    assert read_node_title(database, "pr2-reboot", "INFRA-455") is None


def test_a_blank_or_missing_node_title_reads_as_absent(database: Database) -> None:
    """One live row has a whitespace-only title, and several of tonight's
    nodes had empty deliverables: neither may become a blank headline."""

    _node(
        database,
        node_id="roadmap:ao-empty",
        issue_id="INFRA-500",
        title="   ",
        deliverable="",
    )

    assert read_node_title(database, PROJECT, "INFRA-500") is None
    assert read_issue_base_url(database, PROJECT) is None


def test_the_issue_base_url_is_discovered_from_the_projects_own_nodes(
    database: Database,
) -> None:
    """The URL format is not invented: the base is the prefix of a URL the
    operator already wrote into a deliverable of this same project, and
    the join rule is ``remote/views.py``'s own ``{base}/{issue_id}``."""

    _node(
        database,
        node_id="roadmap:ao-241",
        issue_id="INFRA-241",
        title="Make claude-code-local environment materialization deterministic",
        deliverable=(
            "Milestone: Work survives session and custody changes. Current "
            "scope and acceptance: https://linear.app/jo-solutions/issue/"
            "INFRA-241/make-claudecodelocal-environment-materialization-"
            "deterministic. Planning only."
        ),
    )

    base = read_issue_base_url(database, PROJECT)

    assert base == "https://linear.app/jo-solutions/issue"
    assert f"{base}/INFRA-455" == "https://linear.app/jo-solutions/issue/INFRA-455"
    # A project with no such row gets no link line, never a guessed one.
    assert read_issue_base_url(database, "pr2-reboot") is None


def test_a_closed_database_reads_as_absent(database: Database, tmp_path: Path) -> None:
    """A read that raises for any reason contributes nothing."""

    database.close()

    assert read_node_title(database, PROJECT, "INFRA-455") is None
    assert read_issue_base_url(database, PROJECT) is None


def test_commits_are_read_oldest_first_with_bodies(tmp_path: Path) -> None:
    """The real read, against a real repository: subjects and bodies,
    oldest first, parsed across the newlines a body contains."""

    root = _repository(tmp_path / "repo")
    base, head = _shas(root)

    commits = read_commits(_Runner(), root, base_sha=base, candidate_sha=head)

    assert [subject for subject, _ in commits] == [
        "INFRA-455: fold the machine ids into a details block",
        "INFRA-455: record the contract",
    ]
    assert "The body survives, the trailer does not." in commits[0][1]
    assert "Co-Authored-By" in commits[0][1]


@pytest.mark.parametrize(
    "case",
    ["no_repository", "absent_sha", "malformed_sha", "runner_raises", "timeout"],
)
def test_every_commit_read_failure_degrades_to_no_commits(
    tmp_path: Path, case: str
) -> None:
    """Acceptance (4): no repository, a sha that is not present, a sha
    that is not a sha, a subprocess error and a timeout all read as "no
    commits" -- which renders today's text. None of them raises, so none
    of them can fail a publication."""

    root = _repository(tmp_path / "repo")
    base, head = _shas(root)

    if case == "no_repository":
        empty = tmp_path / "not-a-repo"
        empty.mkdir()
        assert read_commits(_Runner(), empty, base_sha=base, candidate_sha=head) == ()
    elif case == "absent_sha":
        assert (
            read_commits(_Runner(), root, base_sha="a" * 40, candidate_sha=head) == ()
        )
    elif case == "malformed_sha":
        runner = _Runner()
        assert (
            read_commits(
                runner, root, base_sha="--output=/tmp/pwned", candidate_sha=head
            )
            == ()
        )
        # Refused before any argv was built at all.
        assert runner.calls == []
    elif case == "runner_raises":
        assert (
            read_commits(
                _Runner(fails=OSError("git is not installed")),
                root,
                base_sha=base,
                candidate_sha=head,
            )
            == ()
        )
    else:
        assert (
            read_commits(
                _Runner(fails=GitError("git invocation failed: TimeoutExpired")),
                root,
                base_sha=base,
                candidate_sha=head,
            )
            == ()
        )


def test_a_shallow_clone_without_the_base_reads_as_no_commits(
    tmp_path: Path,
) -> None:
    """A shallow checkout whose grafted history does not contain the base
    is the realistic version of "the range cannot be walked"."""

    root = _repository(tmp_path / "repo")
    base, head = _shas(root)
    shallow = tmp_path / "shallow"
    subprocess.run(
        ("git", "clone", "--quiet", "--depth", "1", f"file://{root}", str(shallow)),
        capture_output=True,
        text=True,
        check=True,
    )

    assert read_commits(_Runner(), shallow, base_sha=base, candidate_sha=head) == ()


def test_each_degraded_read_logs_what_it_could_not_read(
    database: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A silent degradation with no log is undetectable -- and this
    module is the proof: the NUL-argv bug would have made
    :func:`read_commits` return ``()`` on every production call, and no
    test, log, counter or journal event would have said so. Degrading is
    right; degrading with no evidence is not. The log names which read
    failed and never the body, a token or a credential path."""

    database.close()
    root = tmp_path / "not-a-repo"
    root.mkdir()

    with caplog.at_level(
        logging.DEBUG, logger="hermes_orchestrator.publication_narrative"
    ):
        assert read_node_title(database, PROJECT, "INFRA-455") is None
        assert read_issue_base_url(database, PROJECT) is None
        assert read_commits(
            _Runner(fails=GitError("git invocation failed")),
            root,
            base_sha="a" * 40,
            candidate_sha="b" * 40,
        ) == ()
        assert read_commits(
            _Runner(), root, base_sha="a" * 40, candidate_sha="b" * 40
        ) == ()
        assert read_commits(
            _Runner(), root, base_sha="not-a-sha", candidate_sha="b" * 40
        ) == ()

    logged = [record.getMessage() for record in caplog.records]
    assert any("node title" in message for message in logged)
    assert any("issue base url" in message for message in logged)
    assert any("commit read failed" in message for message in logged)
    assert any("non-zero" in message for message in logged)
    assert any("is not a git object name" in message for message in logged)
    for message in logged:
        assert "token" not in message.lower()


def test_the_node_title_comes_from_a_TITLED_row_not_the_first_row(
    database: Database,
) -> None:
    """m4: live, two ``(project_key, issue_id)`` pairs have TWO roadmap
    rows -- and one of them is INFRA-388, the very pair this module's
    docstring singles out for its empty title:

    ``roadmap:agent-orchestration:infra-388`` carries the prose,
    ``roadmap:ao-388`` carries ``''``. Today the titled row happens to
    sort first ('a' < 'o'), so the right title is read by LEXICAL LUCK.
    A row that sorts before it makes the title read as absent while a
    sibling row holds it, silently downgrading the title to a commit
    subject.
    """

    _node(
        database,
        node_id="roadmap:aa-388",
        issue_id="INFRA-388",
        title="",
        deliverable=None,
    )
    _node(
        database,
        node_id="roadmap:agent-orchestration:infra-388",
        issue_id="INFRA-388",
        title=(
            "URGENT FIRST: protect account stores and honor manual worker logins"
        ),
        deliverable=None,
    )

    assert read_node_title(database, PROJECT, "INFRA-388") == (
        "URGENT FIRST: protect account stores and honor manual worker logins"
    )


def test_a_tab_only_title_still_reads_as_absent(database: Database) -> None:
    """SQLite's ``trim()`` removes spaces only, so the Python-side
    whitespace check is not dead code: a tab-only title passes the SQL
    filter and must still read as absent rather than becoming a blank
    headline."""

    _node(
        database,
        node_id="roadmap:ao-tabs",
        issue_id="INFRA-501",
        title="\t\n",
        deliverable=None,
    )

    assert read_node_title(database, PROJECT, "INFRA-501") is None


def test_two_workspaces_in_one_project_yield_no_link_rather_than_the_wrong_one(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """m5: the base is per PROJECT while a Linear workspace is per ISSUE.
    ``ORDER BY node_id LIMIT 1`` silently picked one, so a single
    mistaken deliverable naming another workspace mislabelled every
    future pull request in that project with a link into a workspace the
    reader cannot open -- and nothing detected it. Live, all 451 rows
    name exactly one workspace; this makes that observation an invariant
    instead of a coincidence."""

    _node(
        database,
        node_id="roadmap:aa-1",
        issue_id="INFRA-1",
        title="One",
        deliverable="https://linear.app/another-workspace/issue/INFRA-1/one",
    )
    _node(
        database,
        node_id="roadmap:zz-2",
        issue_id="INFRA-2",
        title="Two",
        deliverable="https://linear.app/jo-solutions/issue/INFRA-2/two",
    )

    with caplog.at_level(
        logging.WARNING, logger="hermes_orchestrator.publication_narrative"
    ):
        assert read_issue_base_url(database, PROJECT) is None

    assert any(
        "more than one linear workspace" in record.getMessage()
        for record in caplog.records
    )


def test_one_workspace_across_many_rows_is_the_base(database: Database) -> None:
    """The live shape: many rows, one workspace, one base."""

    for index in range(5):
        _node(
            database,
            node_id=f"roadmap:ao-{index}",
            issue_id=f"INFRA-{index}",
            title=f"Node {index}",
            deliverable=(
                f"Scope: https://linear.app/jo-solutions/issue/INFRA-{index}/x"
            ),
        )

    assert read_issue_base_url(database, PROJECT) == (
        "https://linear.app/jo-solutions/issue"
    )


def test_the_real_runners_oserror_translation_degrades_to_no_commits(
    tmp_path: Path,
) -> None:
    """``read_commits``'s docstring relies on ``SubprocessGitRunner``
    translating ``OSError``/``TimeoutExpired`` into ``GitError``, and
    nothing exercised that translation. An unfindable ``git`` is the
    realistic ``OSError``: the real runner raises ``GitError`` and the
    read degrades to no commits rather than failing the publication."""

    root = _repository(tmp_path / "repo")
    base, head = _shas(root)
    runner = SubprocessGitRunner(env={"PATH": str(tmp_path / "no-bin")})

    with pytest.raises(GitError):
        runner.run(("git", "log", "-1"), root)

    assert read_commits(runner, root, base_sha=base, candidate_sha=head) == ()

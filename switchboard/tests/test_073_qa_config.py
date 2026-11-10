"""073: `repos.yaml` `qa` (spec 2026-11-10-073-human-qa-design) and
migration 45.

Ways it can fail: QA is on without a `qa` block; a `qa` without `github`
loads; a tester with no login, a bad login or a name with markup loads;
more than 5 testers load; a `preview_url` that is not https, or that names
another placeholder, loads and fails at the first ask; the open-ask index
lets a task have two open asks."""

import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import QaConfig, RepoConfig
from switchboard.core.migrations import migrate
from switchboard.core.store import SCHEMA

ANA = {"name": "Ana", "github": "ana-qa"}


def repo(**kw) -> RepoConfig:
    return RepoConfig(alias="app", path="/tmp/app", github="acme/app", **kw)


def test_off_by_default():
    assert repo().qa is None


def test_a_tester_and_a_preview_template():
    qa = repo(
        qa={"testers": [ANA], "preview_url": "https://pr-{number}.example.com/{branch}"}
    ).qa
    assert qa is not None and qa.testers[0].github == "ana-qa"
    assert qa.preview("sb/t_1", 7) == "https://pr-7.example.com/sb/t_1"
    assert QaConfig(testers=[ANA]).preview("b", 1) is None


def test_qa_needs_github():
    with pytest.raises(ValidationError, match="qa needs github"):
        RepoConfig(alias="app", path="/tmp/app", qa={"testers": [ANA]})


@pytest.mark.parametrize(
    "qa",
    [
        {"testers": []},
        {"testers": [ANA] * 6},
        {"testers": [{"name": "Ana"}]},
        {"testers": [{"name": "Ana", "github": "-bad"}]},
        {"testers": [{"name": "<b>Ana</b>", "github": "ana"}]},
        {"testers": [{"name": "", "github": "ana"}]},
        {"testers": [ANA], "preview_url": "http://pr-{number}.example.com"},
        {"testers": [ANA], "preview_url": "https://pr-{sha}.example.com"},
        {"testers": [ANA], "via": "telegram"},
    ],
)
def test_bad_qa_is_a_config_error(qa):
    with pytest.raises(ValidationError):
        repo(qa=qa)


def test_one_open_ask_per_task(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.executescript(SCHEMA)
    migrate(conn)
    row = (
        "INSERT INTO compose_qa (id, task_id, slug, number, pr_url, heads, testers,"
        " comment_id, state, asked_at) VALUES (?, 't1', 'a/b', 1, 'u', '[]', '[]',"
        " 1, ?, 'now')"
    )
    conn.execute(row, ("q1", "asked"))
    conn.execute(row, ("q2", "failed"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(row, ("q3", "asked"))

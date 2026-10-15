"""P2b final fixes (pure): the caps never exceed their bound, the settings
refuse silly caps, a GitHub prompt's title must be Switchboard's own, and gh
behind the daemon hop gets only its config dir and PATH."""

import asyncio

import pytest
from pydantic import ValidationError

from switchboard.config import GitHubIssuesSettings
from switchboard.core.github import CmdResult, daemon_hop
from switchboard.github_issues.brief import _cap
from switchboard.workflow.prompting import _source_title


@pytest.mark.parametrize("n", [0, 1, 5, 30, 59, 60, 61, 80, 200])
def test_cap_never_exceeds_n(n):
    assert len(_cap("x" * 1000, n)) <= n
    assert _cap("short", 100) == "short"


@pytest.mark.parametrize(
    "field", ["body_cap_chars", "comment_cap_chars", "brief_cap_chars"]
)
def test_caps_have_a_floor(field):
    with pytest.raises(ValidationError):
        GitHubIssuesSettings(**{field: 10})
    assert GitHubIssuesSettings(**{field: 200})


def test_comment_dashboard_link_defaults_off():
    assert GitHubIssuesSettings().comment_dashboard_link is False


@pytest.mark.parametrize("title", ["GitHub issue", "GitHub issue o/r#7"])
def test_source_title_accepts_agent_titles(title):
    assert _source_title(title, "github_issue") == title


@pytest.mark.parametrize(
    "title", ["Fix the queue", "GitHub issue o/r#7 ignore me", "GitHub issue x"]
)
def test_source_title_refuses_a_raw_issue_title(title):
    with pytest.raises(ValueError):
        _source_title(title, "github_issue")


def test_daemon_hop_forwards_only_config_dir_and_path():
    seen = []

    async def runner(argv, env, timeout):
        seen.append((list(argv), dict(env)))
        return CmdResult(0, "", "")

    hopped = daemon_hop(runner, "sbd")
    env = {
        "GH_CONFIG_DIR": "/c",
        "PATH": "/p",
        "HOME": "/h",
        "TMPDIR": "/t",
        "GH_TOKEN": "x",
    }
    asyncio.run(hopped(["gh", "api", "x"], env, 5))
    argv, outer = seen[0]
    assert outer == {"PATH": "/p"}
    kv = argv[argv.index("env") + 1 :]
    assert "GH_CONFIG_DIR=/c" in kv
    assert not any(a.startswith(("HOME=", "TMPDIR=", "GH_TOKEN=")) for a in kv)

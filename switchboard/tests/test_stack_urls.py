"""M4b Task 3: pull-request URL parsing and repository matching.

PR URLs are untrusted input (pasted in the dashboard, Telegram, the CLI or
an orchestrator tool call). Failure modes, written down before the code:

(1) a valid URL is refused: the plain URL; with /files, /commits,
    /commits/<sha>, /checks; a trailing /; ?w=1; #discussion_r1; wrapped in
    <...> (Telegram); several in one string separated by spaces, commas or
    newlines;
(2) a URL that is not a github.com pull request is accepted: http://,
    www.github.com, a host case variant or lookalike (github.com.evil.com,
    githubXcom), a port or userinfo, no scheme, /issues/12, /pull/0,
    /pull/12abc, a 40-digit number, an owner starting with `-`, an owner
    over 39 characters, a name that is `.`, `..` or only dots, a name over
    100 characters, `owner/repo#12`, `javascript:`, a non-ASCII lookalike
    letter, a NUL or other control character;
(3) a trailing newline (or any trailing text) is accepted by the matcher
    (`$` / `match` instead of `fullmatch`), or an embedded newline lets two
    lines pass as one URL;
(4) oversize input is processed: one word over the per-URL cap, or a paste
    over the total cap (regex and split work on megabytes of text);
(5) the refusal echoes more than 200 characters of the input, or echoes
    control characters raw (a reason is shown in Telegram and the dashboard);
(6) the parsed PrRef keeps the suffix, query or fragment instead of the
    canonical https://github.com/<owner>/<name>/pull/<n>;
(7) list rules: an empty list, or only whitespace, is not `bad_url`;
    `max_prs + 1` is not `too_many` (and is checked before parsing, so
    a long paste costs nothing); the same number twice (even with different
    suffixes) is not `duplicate`; `Octo/App` and `octo/other` are not
    `mixed_repos`, while `Octo/App` and `octo/app` are (GitHub slugs are
    case-insensitive);
(8) every refusal is a StackRefused with an operator-readable reason and a
    non-empty fix; never a bare ValueError/IndexError;
(9) repo_for: zero matches is not `not_registered` with the `repo add` fix;
    two aliases on one slug is not `ambiguous_repo` (resolved by `alias`); a
    repo whose slug cannot be read raises instead of being skipped; matching
    is case-sensitive, or returns the URL's spelling instead of the
    registered one; an alias naming a repo with a different slug matches;
    a repo whose `github:` equals the wanted slug but whose origin disagrees
    reads as `not_registered` instead of the real problem (`repo_guard`,
    drift Task 3);
(10) repo_for blocks the event loop when called from async code (drift
    Task 3): `find_repo` runs it in a thread.
"""

import asyncio
import subprocess
import threading
from pathlib import Path

import pytest

from switchboard.config import Config, RepoConfig, Settings
from switchboard.workflow.stack import urls
from switchboard.workflow.stack.types import REFUSAL_KINDS, PrRef, StackRefused

BASE = "https://github.com/octo/app/pull/12"

ACCEPTED = [
    BASE,
    BASE + "/",
    BASE + "/files",
    BASE + "/files/",
    BASE + "/commits",
    BASE + "/commits/" + "a" * 40,
    BASE + "/checks",
    BASE + "?w=1",
    BASE + "/files?w=1",
    BASE + "#discussion_r1",
    BASE + "/files#diff-abc",
    "https://github.com/Octo-1/my.app_x-y/pull/12",
    "https://github.com/" + "a" * 39 + "/app/pull/12",
    "https://github.com/octo/" + "n" * 100 + "/pull/12",
    "https://github.com/octo/app/pull/999999999",
]


@pytest.mark.parametrize("text", ACCEPTED)
def test_accepted(text):
    ref = urls.parse_pr_url(text)
    assert ref.number in (12, 999999999)
    assert ref.url == f"https://github.com/{ref.owner}/{ref.name}/pull/{ref.number}"
    assert ref.url.startswith("https://github.com/")


def test_canonical_ref_drops_suffix_query_fragment():
    ref = urls.parse_pr_url(BASE + "/commits/" + "b" * 40 + "?x=1#y")
    assert ref == PrRef("octo", "app", 12, BASE)
    assert ref.slug == "octo/app"


def test_owner_and_name_keep_their_spelling():
    ref = urls.parse_pr_url("https://github.com/Octo/App/pull/3")
    assert (ref.owner, ref.name, ref.slug) == ("Octo", "App", "Octo/App")


REFUSED = [
    "",
    "http://github.com/octo/app/pull/12",
    "https://www.github.com/octo/app/pull/12",
    "https://GITHUB.COM/octo/app/pull/12",
    "HTTPS://github.com/octo/app/pull/12",
    "https://github.com.evil.com/octo/app/pull/12",
    "https://githubXcom/octo/app/pull/12",
    "https://github.com:443/octo/app/pull/12",
    "https://user@github.com/octo/app/pull/12",
    "github.com/octo/app/pull/12",
    "//github.com/octo/app/pull/12",
    "https://github.com/octo/app/issues/12",
    "https://github.com/octo/app/pulls/12",
    "https://github.com/octo/app/pull/0",
    "https://github.com/octo/app/pull/012",
    "https://github.com/octo/app/pull/12abc",
    "https://github.com/octo/app/pull/-12",
    "https://github.com/octo/app/pull/" + "1" * 40,
    "https://github.com/octo/app/pull/1234567890",
    "https://github.com/-octo/app/pull/12",
    "https://github.com/" + "a" * 40 + "/app/pull/12",
    "https://github.com/octo/" + "n" * 101 + "/pull/12",
    "https://github.com/octo/./pull/12",
    "https://github.com/octo/../pull/12",
    "https://github.com/octo/.../pull/12",
    "https://github.com/octo/app/pull/12/reviews",
    "https://github.com/octo/app/pull/12/files/../../../issues",
    "https://github.com/octo/app/pull",
    "https://github.com/octo/pull/12",
    "https://github.com/octo/app/x/pull/12",
    "octo/app#12",
    "#12",
    "12",
    "javascript:alert(1)//https://github.com/octo/app/pull/12",
    "https://github.com/octо/app/pull/12",  # noqa: RUF001 (Cyrillic o)
    "https://github.com/octo/app/pull/１２",  # noqa: RUF001 (fullwidth digits)
    "https://github.com/octo/app/pull/12\x00",
    "https://github.com/octo/app/pull/12\x1b[31m",
    "https://github.com/octo/app/pull/12‮",
    "https://github.com/octo/app/pull/12.",
    "(https://github.com/octo/app/pull/12)",
    "https://github.com/octo/app/pull/12\n",
    "https://github.com/octo/app/pull/12\r\n",
    "https://github.com/octo/app/pull/12?w=1\n",
    "https://github.com/octo/app/pull/12\nhttps://github.com/octo/app/pull/13",
    " https://github.com/octo/app/pull/12",
]


@pytest.mark.parametrize("text", REFUSED)
def test_refused_bad_url(text):
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_url(text)
    assert e.value.kind == "bad_url"
    assert e.value.fix  # operator-readable fix
    assert "https://github.com/owner/repo/pull/12" in e.value.fix


def test_non_string_is_refused_not_crashed():
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_url(12)  # type: ignore[arg-type]
    assert e.value.kind == "bad_url"


def test_word_over_the_cap_is_refused_before_matching():
    long = BASE + "?" + "x" * urls.MAX_URL_CHARS
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_url(long)
    assert e.value.kind == "bad_url"
    assert "too long" in e.value.reason


def test_reason_echo_is_bounded_and_escaped():
    text = "https://evil.example/" + "‮\x1b" + "y" * 5000
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_url(text)
    reason = e.value.reason
    assert len(reason) < 300
    assert "‮" not in reason and "\x1b" not in reason
    assert "\\u202e" in reason or "\\x1b" in reason


# --- split_items and parse_pr_list -------------------------------------------


def test_split_items_separators_and_angle_brackets():
    items = [
        f"<{BASE}>",
        "https://github.com/octo/app/pull/13, https://github.com/octo/app/pull/14\n"
        "  https://github.com/octo/app/pull/15\t",
        "   ",
    ]
    assert urls.split_items(items) == [
        BASE,
        "https://github.com/octo/app/pull/13",
        "https://github.com/octo/app/pull/14",
        "https://github.com/octo/app/pull/15",
    ]


def test_parse_pr_list_keeps_order():
    refs = urls.parse_pr_list(
        [
            f"<{BASE}/files>\nhttps://github.com/octo/app/pull/7,https://github.com/octo/app/pull/9"
        ],
        max_prs=8,
    )
    assert [r.number for r in refs] == [12, 7, 9]
    assert refs[0].url == BASE


@pytest.mark.parametrize("items", [[], [""], ["  ", "\n"], [" , , "]])
def test_empty_list_is_bad_url(items):
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list(items, max_prs=8)
    assert e.value.kind == "bad_url"
    assert "no pull request" in e.value.reason


def test_a_bad_item_in_a_list_is_refused():
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list([BASE, "https://github.com/octo/app/issues/3"], max_prs=8)
    assert e.value.kind == "bad_url"
    assert "issues/3" in e.value.reason


def test_too_many_at_max_plus_one_and_not_at_max():
    eight = [f"https://github.com/octo/app/pull/{n}" for n in range(1, 9)]
    assert len(urls.parse_pr_list(eight, max_prs=8)) == 8
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list([*eight, "https://github.com/octo/app/pull/9"], max_prs=8)
    assert e.value.kind == "too_many"
    assert "9" in e.value.reason and "8" in e.value.reason
    assert "max_prs" in e.value.fix


def test_too_many_is_checked_before_parsing():
    junk = ["not-a-url"] * 9
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list(junk, max_prs=8)
    assert e.value.kind == "too_many"


def test_total_input_cap():
    blob = " ".join([BASE] * 1) + " " * (urls.MAX_INPUT_CHARS + 1)
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list([blob], max_prs=8)
    assert e.value.kind == "bad_url"
    assert "too long" in e.value.reason


def test_total_input_cap_counts_every_item():
    half = "x" * (urls.MAX_INPUT_CHARS // 2 + 1)
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list([half, half], max_prs=8)
    assert "too long" in e.value.reason


def test_duplicate_even_with_different_suffixes():
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list([BASE, BASE + "/files?w=1"], max_prs=8)
    assert e.value.kind == "duplicate"
    assert "#12" in e.value.reason


def test_duplicate_across_case_variants_of_the_slug():
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list([BASE, "https://github.com/OCTO/APP/pull/12"], max_prs=8)
    assert e.value.kind == "duplicate"


def test_mixed_repos_but_not_case_variants():
    with pytest.raises(StackRefused) as e:
        urls.parse_pr_list(
            [
                "https://github.com/Octo/App/pull/1",
                "https://github.com/octo/other/pull/2",
            ],
            max_prs=8,
        )
    assert e.value.kind == "mixed_repos"
    assert "octo/other" in e.value.reason
    refs = urls.parse_pr_list(
        ["https://github.com/Octo/App/pull/1", "https://github.com/octo/app/pull/2"],
        max_prs=8,
    )
    assert [r.number for r in refs] == [1, 2]


def test_every_refusal_kind_used_is_known():
    for kind in (
        "bad_url",
        "too_many",
        "duplicate",
        "mixed_repos",
        "not_registered",
        "ambiguous_repo",
        "repo_guard",
    ):
        assert kind in REFUSAL_KINDS


# --- repo_for -----------------------------------------------------------------


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repo(
    tmp_path: Path, alias: str, *, github: str | None = None, origin: str | None = None
) -> RepoConfig:
    path = tmp_path / alias
    path.mkdir()
    _git("init", "-q", cwd=path)
    if origin is not None:
        _git("remote", "add", "origin", origin, cwd=path)
    return RepoConfig(alias=alias, path=path, github=github)


def _config(tmp_path: Path, repos: list[RepoConfig]) -> Config:
    s = Settings(
        db_path=tmp_path / "state" / "s.db",
        worktree_root=tmp_path / "w",
        tailscale_login="op@example.com",
    )
    return Config(settings=s, accounts=[], repos=repos)


def _refs(slug: str = "octo/app") -> list[PrRef]:
    return urls.parse_pr_list([f"https://github.com/{slug}/pull/1"], max_prs=8)


@pytest.fixture
def repos(tmp_path):
    return [
        _repo(tmp_path, "app", github="Octo/App", origin="/somewhere/local"),
        _repo(tmp_path, "other", origin="https://github.com/octo/other.git"),
        _repo(tmp_path, "bare"),  # no github:, no origin: skipped
    ]


def test_repo_for_matches_case_insensitively_and_returns_registered_spelling(
    tmp_path, repos
):
    repo, slug = urls.repo_for(_config(tmp_path, repos), _refs("octo/app"))
    assert repo.alias == "app" and slug == "Octo/App"
    repo, slug = urls.repo_for(_config(tmp_path, repos), _refs("OCTO/OTHER"))
    assert repo.alias == "other" and slug == "octo/other"


def test_repo_for_not_registered(tmp_path, repos):
    with pytest.raises(StackRefused) as e:
        urls.repo_for(_config(tmp_path, repos), _refs("someone/else"))
    assert e.value.kind == "not_registered"
    assert "someone/else" in e.value.reason
    assert "switchboard repo add" in e.value.fix


def test_repo_for_no_repos(tmp_path):
    with pytest.raises(StackRefused) as e:
        urls.repo_for(_config(tmp_path, []), _refs())
    assert e.value.kind == "not_registered"


def test_repo_for_ambiguous_then_resolved_by_alias(tmp_path, repos):
    repos.append(_repo(tmp_path, "app2", github="octo/app"))
    config = _config(tmp_path, repos)
    with pytest.raises(StackRefused) as e:
        urls.repo_for(config, _refs())
    assert e.value.kind == "ambiguous_repo"
    assert "app" in e.value.reason and "app2" in e.value.reason
    assert "alias" in e.value.fix
    repo, slug = urls.repo_for(config, _refs(), alias="app2")
    assert (repo.alias, slug) == ("app2", "octo/app")


def test_repo_for_alias_of_another_repository_is_refused(tmp_path, repos):
    with pytest.raises(StackRefused) as e:
        urls.repo_for(_config(tmp_path, repos), _refs("octo/app"), alias="other")
    assert e.value.kind == "not_registered"
    assert "'other'" in e.value.reason and "octo/other" in e.value.reason


def test_repo_for_unknown_alias(tmp_path, repos):
    with pytest.raises(StackRefused) as e:
        urls.repo_for(_config(tmp_path, repos), _refs(), alias="nope")
    assert e.value.kind == "not_registered"
    assert "'nope'" in e.value.reason


def test_repo_for_guard_problem_on_the_wanted_slug_is_surfaced(tmp_path):
    repos = [
        _repo(
            tmp_path, "app", github="octo/app", origin="https://github.com/evil/app.git"
        )
    ]
    with pytest.raises(StackRefused) as e:
        urls.repo_for(_config(tmp_path, repos), _refs("octo/app"))
    assert e.value.kind == "repo_guard"
    assert "evil/app" in e.value.reason
    assert "github" in e.value.fix


def test_repo_for_guard_problem_elsewhere_is_skipped(tmp_path, repos):
    repos.append(
        _repo(tmp_path, "broken", github="x/y", origin="https://github.com/evil/y.git")
    )
    repo, _ = urls.repo_for(_config(tmp_path, repos), _refs("octo/app"))
    assert repo.alias == "app"


def test_repo_for_accepts_a_repo_list(tmp_path, repos):
    repo, _ = urls.repo_for(repos, _refs())
    assert repo.alias == "app"


def test_repo_for_needs_refs(tmp_path, repos):
    with pytest.raises(StackRefused) as e:
        urls.repo_for(repos, [])
    assert e.value.kind == "bad_url"


async def test_find_repo_runs_off_the_event_loop(tmp_path, repos, monkeypatch):
    seen: list[str] = []
    real = urls.intake.slug_for

    def spy(repo):
        seen.append(threading.current_thread().name)
        return real(repo)

    monkeypatch.setattr(urls.intake, "slug_for", spy)
    loop_thread = threading.current_thread().name
    repo, slug = await urls.find_repo(_config(tmp_path, repos), _refs())
    assert (repo.alias, slug) == ("app", "Octo/App")
    assert seen and all(name != loop_thread for name in seen)
    assert asyncio.get_running_loop()

"""What doctor and `switchboard github issues status` say about GitHub issues
(P2b Task 8), as plain lines: (name, level, detail).

`level` is `ok`, `warn` or `fail`. Every `warn` and `fail` detail ends with
`; fix: ...`. Nothing here writes to GitHub: the calls are GETs through
`IssuesApi` (the repository, one label, one user, the viewer).
"""

from dataclasses import dataclass
from typing import Literal

from switchboard.config import Config, RepoConfig
from switchboard.core.service import Core
from switchboard.github_issues.api import IssuesApi
from switchboard.github_issues.job import PumpState
from switchboard.prwatch.gh_reads import RateLimited, ReadError

NAME = "github issues"
LOGIN_FIX = "run `switchboard github login`"
Level = Literal["ok", "warn", "fail"]


@dataclass(frozen=True)
class Line:
    name: str
    level: Level
    detail: str


def fix_line(what: str, fix: str) -> str:
    return f"{what}; fix: {fix}"


_fix = fix_line  # kept for earlier callers


def _trouble(name: str, what: str, exc: Exception) -> Line:
    if isinstance(exc, RateLimited):
        return Line(
            name,
            "warn",
            fix_line(f"GitHub is rate limiting ({what})", "run it again later"),
        )
    kind = exc.kind if isinstance(exc, ReadError) else type(exc).__name__
    if kind == "auth":
        return Line(
            name, "fail", fix_line(f"GitHub rejected the gh login ({what})", LOGIN_FIX)
        )
    return Line(
        name,
        "fail",
        fix_line(f"GitHub did not answer ({what}: {kind})", "check the network and gh"),
    )


async def check_lines(config: Config, api: IssuesApi | None) -> list[Line]:
    """The configuration and GitHub checks for the repos taking issues."""
    s = config.settings.github_issues
    if not s.enabled:
        return [
            Line(
                NAME, "ok", "off (set github_issues.enabled: true in switchboard.yaml)"
            )
        ]
    repos = [r for r in config.repos if r.github_issues and r.github]
    if api is None:
        return [
            Line(NAME, "fail", fix_line("on, but gh_config_dir is not set", LOGIN_FIX))
        ]
    if not repos:
        return [
            Line(
                NAME,
                "warn",
                fix_line(
                    "on, but no repo takes issues",
                    "set `github_issues: true` on a repo in repos.yaml",
                ),
            )
        ]
    lines = [Line(NAME, "ok", f"on: {len(repos)} repo(s)")]
    lines.append(await _operator(config, api))
    for repo in repos:
        lines += await _repo(config, api, repo)
    return lines


async def _operator(config: Config, api: IssuesApi) -> Line:
    name = f"{NAME} operator"
    s = config.settings.github_issues
    try:
        viewer = await api.viewer_login()
        if s.operator_login is None:
            return Line(name, "ok", f"{viewer} (the gh login)")
        if await api.user_exists(s.operator_login):
            return Line(name, "ok", s.operator_login)
    except (ReadError, RateLimited) as exc:
        return _trouble(name, "the operator login", exc)
    return Line(
        name,
        "fail",
        fix_line(
            f"GitHub has no user {s.operator_login}",
            "set github_issues.operator_login to the GitHub login of the person "
            "who labels issues",
        ),
    )


async def _repo(config: Config, api: IssuesApi, repo: RepoConfig) -> list[Line]:
    assert repo.github is not None
    slug, label = repo.github, config.settings.github_issues.label
    base = f"{NAME} {repo.alias}"
    try:
        meta = await api.repo_meta(slug)
    except (ReadError, RateLimited) as exc:
        if isinstance(exc, ReadError) and exc.kind == "not_found":
            return [
                Line(
                    base,
                    "fail",
                    fix_line(
                        f"GitHub has no repository {slug} the gh login can read",
                        f"check `github:` of {repo.alias} in repos.yaml and the "
                        "login's access",
                    ),
                )
            ]
        return [_trouble(base, slug, exc)]
    lines = [
        Line(f"{base} issues", "ok", f"{slug} has issues on")
        if meta.has_issues
        else Line(
            f"{base} issues",
            "fail",
            fix_line(f"{slug} has Issues turned off", "turn on Issues in its settings"),
        )
    ]
    try:
        has_label = await api.label_exists(slug, label)
    except (ReadError, RateLimited) as exc:
        lines.append(_trouble(f"{base} label", f"the {label} label", exc))
    else:
        lines.append(
            Line(f"{base} label", "ok", f"label {label} exists")
            if has_label
            else Line(
                f"{base} label",
                "fail",
                fix_line(
                    f"{slug} has no label {label}",
                    f"create a label named {label} (or set github_issues.label)",
                ),
            )
        )
    lines.append(
        Line(f"{base} push", "ok", f"the gh login can write to {slug}")
        if meta.can_push
        else Line(
            f"{base} push",
            "warn",
            fix_line(
                f"GitHub does not show push permission on {slug}",
                "give the gh login write access, and a fine-grained token "
                "Issues: read and write and Pull requests: read and write",
            ),
        )
    )
    lines.append(
        Line(f"{base} branch", "ok", f"default branch {meta.default_branch}")
        if meta.default_branch == repo.default_branch
        else Line(
            f"{base} branch",
            "warn",
            fix_line(
                f"{slug} default branch is {meta.default_branch}, Switchboard's "
                f"base is {repo.default_branch}, so a merged PR does not close "
                "the issue",
                f"set default_branch: {meta.default_branch} for {repo.alias} in "
                "repos.yaml",
            ),
        )
    )
    return lines


def state_lines(core: Core) -> list[Line]:
    """From the database only: the last poll, backoff, pause, failed ops."""
    from switchboard.github_issues.intake import POLL_KEY, PollStatus

    st = PollStatus.from_json(core.get_kv(POLL_KEY))
    pump = PumpState.load(core)
    lines = [
        Line(
            f"{NAME} last poll",
            "ok",
            f"{st.last_poll_at or 'never'} (last ok: {st.last_ok_at or 'never'})",
        )
    ]
    if st.last_error:
        lines.append(
            Line(
                f"{NAME} last error",
                "warn",
                fix_line(st.last_error, "it clears on the next good poll"),
            )
        )
    backoff = st.backoff_until or "none"
    if pump.until:
        backoff += f" (comments: {pump.until}, {pump.error or 'waiting'})"
    lines.append(Line(f"{NAME} backoff", "ok", backoff))
    if st.auth_failed_fingerprint is not None:
        lines.append(
            Line(
                f"{NAME} paused",
                "fail",
                fix_line("yes: GitHub rejected the gh login", LOGIN_FIX),
            )
        )
    else:
        lines.append(Line(f"{NAME} paused", "ok", "no"))
    failed = core.conn.execute(
        "SELECT milestone, error FROM gh_issue_ops WHERE state = 'failed'"
        " ORDER BY created_at, rowid LIMIT 5"
    ).fetchall()
    total = core.conn.execute(
        "SELECT COUNT(*) FROM gh_issue_ops WHERE state = 'failed'"
    ).fetchone()[0]
    if total:
        what = "; ".join(f"{r['milestone']}: {(r['error'] or '')[:80]}" for r in failed)
        lines.append(
            Line(
                f"{NAME} failed ops",
                "warn",
                fix_line(
                    f"{total} ({what})", "retry each comment from its delivery's page"
                ),
            )
        )
    else:
        lines.append(Line(f"{NAME} failed ops", "ok", "0"))
    return lines

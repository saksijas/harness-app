"""Pull-request URLs for stack reviews (M4b spec §2.2).

PR URLs are untrusted input (dashboard, Telegram, CLI, orchestrator tool
calls). They are parsed strictly: length caps first, then one `fullmatch`
of an ASCII-only pattern (no `$`, so a trailing newline never passes),
`https://github.com/` only. A PrRef carries only the canonical URL.

Pure, except `repo_for`, which reads each registered repo's slug (git
config; blocking). From async code use `find_repo`, which runs it in a
thread (M4 rule: no git on the event loop)."""

import asyncio
import re
from collections.abc import Sequence

from switchboard.config import Config, RepoConfig
from switchboard.workflow import intake
from switchboard.workflow.stack.types import PrRef, StackRefused

MAX_URL_CHARS = 512  # one URL, suffixes included
MAX_INPUT_CHARS = 32_000  # everything pasted in one request
ECHO_CHARS = 200  # how much of a bad input a reason may quote

# ASCII only (re.ASCII; the classes are explicit ranges anyway). The suffix
# allows exactly what GitHub's PR pages use; the query and fragment are
# printable ASCII without spaces, and are dropped.
PR_URL_RE = re.compile(
    r"https://github\.com/"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/"
    r"(?P<name>[A-Za-z0-9._-]{1,100})/pull/(?P<number>[1-9][0-9]{0,8})"
    r"(?:/files|/commits(?:/[0-9a-fA-F]{7,64})?|/checks)?/?"
    r"(?:\?[!-~]*)?(?:#[!-~]*)?",
    re.ASCII,
)
_SPLIT = re.compile(r"[\s,]+")
URL_HELP = (
    "use links like https://github.com/owner/repo/pull/12, bottom of the stack first"
)


def _echo(text: str) -> str:
    """A bounded, escaped quote of untrusted input for a refusal reason."""
    shown = repr(text[:ECHO_CHARS])
    if len(shown) > ECHO_CHARS + 2 or len(text) > ECHO_CHARS:
        shown = shown[:ECHO_CHARS] + "..."
    return shown


def split_items(items: Sequence[str]) -> list[str]:
    """One item may hold several URLs (a pasted block), separated by
    whitespace or commas; Telegram wraps links in <>."""
    words: list[str] = []
    for item in items:
        for word in _SPLIT.split(item.strip()):
            word = word.strip().removeprefix("<").removesuffix(">")
            if word:
                words.append(word)
    return words


def parse_pr_url(text: str) -> PrRef:
    if not isinstance(text, str):
        raise StackRefused("bad_url", "a pull request URL must be text", URL_HELP)
    if len(text) > MAX_URL_CHARS:
        raise StackRefused(
            "bad_url",
            f"pull request URL too long ({len(text)} characters, at most "
            f"{MAX_URL_CHARS}): {_echo(text)}",
            URL_HELP,
        )
    m = PR_URL_RE.fullmatch(text)
    if m is None or not m["name"].strip("."):
        raise StackRefused(
            "bad_url", f"not a GitHub pull request URL: {_echo(text)}", URL_HELP
        )
    owner, name, number = m["owner"], m["name"], int(m["number"])
    return PrRef(
        owner, name, number, f"https://github.com/{owner}/{name}/pull/{number}"
    )


def parse_pr_list(items: Sequence[str], *, max_prs: int) -> list[PrRef]:
    """The PRs in the given order (bottom of the stack first). Refused:
    nothing given, over the caps, a bad URL, more than one repository
    (case-insensitive), a PR listed twice."""
    if isinstance(items, str) or not all(isinstance(i, str) for i in items):
        raise StackRefused(
            "bad_url", "pull request URLs must be a list of text", URL_HELP
        )
    total = sum(len(i) for i in items)
    if total > MAX_INPUT_CHARS:
        raise StackRefused(
            "bad_url",
            f"input too long ({total} characters, at most {MAX_INPUT_CHARS})",
            URL_HELP,
        )
    words = split_items(items)
    if not words:
        raise StackRefused("bad_url", "no pull request URLs", URL_HELP)
    if len(words) > max_prs:
        raise StackRefused(
            "too_many",
            f"{len(words)} pull requests; at most {max_prs}",
            "review a shorter stack, or raise stack_review.max_prs",
        )
    refs = [parse_pr_url(w) for w in words]
    slugs = sorted({r.slug.casefold() for r in refs})
    if len(slugs) > 1:
        raise StackRefused(
            "mixed_repos",
            "the pull requests are in different repositories: " + ", ".join(slugs),
            "a stack lives in one repository; list only its pull requests",
        )
    seen: set[int] = set()
    for r in refs:
        if r.number in seen:
            raise StackRefused(
                "duplicate", f"PR #{r.number} is listed twice", "list each PR once"
            )
        seen.add(r.number)
    return refs


def _repos(config: Config | Sequence[RepoConfig]) -> list[RepoConfig]:
    return list(config.repos) if isinstance(config, Config) else list(config)


def _guard(exc: intake.AdmissionRefused) -> StackRefused:
    return StackRefused("repo_guard", exc.reason, exc.fix)


def repo_for(
    config: Config | Sequence[RepoConfig],
    refs: Sequence[PrRef],
    *,
    alias: str | None = None,
) -> tuple[RepoConfig, str]:
    """The registered repo whose slug is the PRs' repository, compared
    case-insensitively; returns the registered slug's spelling. Blocking
    (reads git config): async callers use `find_repo`.

    A repo whose slug cannot be read is skipped, unless its `github:` is the
    wanted slug (then its own problem is the refusal, `repo_guard`)."""
    if not refs:
        raise StackRefused("bad_url", "no pull request URLs", URL_HELP)
    want_slug = refs[0].slug
    want = want_slug.casefold()
    add_fix = f"switchboard repo add {want_slug}, or the dashboard's Add repo"
    repos = _repos(config)
    if alias is not None:
        named = [r for r in repos if r.alias == alias]
        if not named:
            raise StackRefused(
                "not_registered",
                f"no registered repo is named {alias!r}",
                "name a registered repo alias (switchboard repo list), or leave it out",
            )
        repo = named[0]
        try:
            slug = intake.slug_for(repo)
        except intake.AdmissionRefused as exc:
            raise _guard(exc) from None
        if slug.casefold() != want:
            raise StackRefused(
                "not_registered",
                f"repo {alias!r} is {slug}, not {want_slug}",
                f"name the alias registered for {want_slug}, or leave it out",
            )
        return repo, slug
    matches: list[tuple[RepoConfig, str]] = []
    guarded: list[StackRefused] = []
    for repo in repos:
        try:
            slug = intake.slug_for(repo)
        except intake.AdmissionRefused as exc:
            if repo.github and repo.github.casefold() == want:
                guarded.append(_guard(exc))
            continue  # a repo with no usable slug cannot be this one
        if slug.casefold() == want:
            matches.append((repo, slug))
    if not matches:
        if guarded:
            raise guarded[0]
        raise StackRefused(
            "not_registered", f"{want_slug} is not a registered repository", add_fix
        )
    if len(matches) > 1:
        raise StackRefused(
            "ambiguous_repo",
            f"{want_slug} is registered as " + ", ".join(m[0].alias for m in matches),
            "name the repo alias in the request",
        )
    return matches[0]


async def find_repo(
    config: Config | Sequence[RepoConfig],
    refs: Sequence[PrRef],
    *,
    alias: str | None = None,
) -> tuple[RepoConfig, str]:
    """`repo_for` off the event loop (it runs git)."""
    return await asyncio.to_thread(repo_for, config, refs, alias=alias)

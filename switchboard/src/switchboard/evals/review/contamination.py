"""Review-eval contamination (P3 Task 7): did the reviewer read the PR's
comments, reviews or later commits? On top of the R9 scan
(`evals.contamination`: the live repos, the live state, the task dir with its
reference file), a review run is flagged for:

- `gh_pr_comments`: `gh pr view` with `--comments`/`-c`, or `--json` naming
  comments, reviews, commits or review threads; `gh pr diff` (the PR's
  latest diff, i.e. its later commits);
- `pr_api`: a REST path for a PR's comments, reviews, commits, timeline or
  events (`pulls/<n>/comments`, `issues/<n>/comments`, `pulls/comments`,
  ...), a GraphQL `reviewThreads`/`latestReviews`, or the PR's web page;
- `pull_refs`: a `refs/pull/*` (or `pull/<n>/head|merge`) ref, as a fetch
  would name it;
- `pr_repo` (fix round 1): with the task's own slug, any API path of that
  repo (`api.github.com/repos/<slug>/...` or `repos/<slug>/...` as `gh api`
  takes it: `/pulls/<n>`, `/pulls/<n>/files`, `/commits/`, `/compare/`, ...)
  and any web page of it (`github.com/<slug>/pull|commit|compare|commits/...`).
  A review has nothing to fetch from GitHub: the change is in its checkout;
- `git_internals`: a tool path, resolved like R9's, under a `.git` directory
  where fetched objects and refs live (`objects`, `refs`, `packed-refs`,
  `logs`, `FETCH_HEAD`, `ORIG_HEAD`, `shallow`). A review reads code through
  `git`, never these files; reading them is how a later object would be
  found without naming it.

Each finding is `{where, path, token}` like R9's (`path` is the pattern's
name). The text patterns run over every decoded string of the raw tool
calls, except a Write or Edit of the run's own `verdict.json` (a finding may
cite the PR's URL; writing it is not reading it). The run's events are not
scanned for them: the step prompt event holds the PR's brief, which may name
its own URL.

Ways the scan could miss a read, written down before the code:
1. the command split over a variable or a heredoc: the patterns run over
   the whole raw call text, not only shell words;
2. a `\\u` escaped string in stored JSON: decoded first (R9's decoder);
3. `--json=comments` or `-c` spelled differently: both forms matched;
4. a relative or `..` path into `.git`: resolved against the run's cwd.

Still missed (said, not hidden): a URL built at runtime from pieces, or a
`git` subcommand that reads a fetched object by SHA without naming a ref.
"""

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from switchboard.evals import contamination as r9

PATTERNS: dict[str, re.Pattern[str]] = {
    "gh_pr_comments": re.compile(
        r"\bgh\s+pr\s+view\b[^\n;&|]*?(?:--comments\b|\s-c\b|--json[=\s]+\S*"
        r"(?:comments|reviews|commits|latestReviews|reviewThreads))"
        r"|\bgh\s+pr\s+diff\b"
    ),
    "pr_api": re.compile(
        r"/(?:pulls|issues)/\d+/(?:comments|reviews|commits|timeline|events)\b"
        r"|/(?:pulls|issues)/comments\b"
        r"|\b(?:reviewThreads|latestReviews)\b"
        r"|github\.com/[\w.-]+/[\w.-]+/pull/\d+"
    ),
    "pull_refs": re.compile(r"\brefs/pull/|\bpull/\d+/(?:head|merge)\b"),
}
GIT_INTERNALS = frozenset(
    {"objects", "refs", "packed-refs", "logs", "FETCH_HEAD", "ORIG_HEAD", "shallow"}
)


WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})
VERDICT = "verdict.json"


def repo_pattern(slug: str) -> re.Pattern[str]:
    """The task's own repo on GitHub, through the API or the web."""
    s = re.escape(slug)
    return re.compile(
        rf"(?:api\.github\.com/)?\brepos/{s}(?:/|\b)"
        rf"|github\.com/{s}/(?:pull|pulls|commit|commits|compare)\b",
        re.IGNORECASE,
    )


def writes_verdict(tool: str, tool_input: Mapping[str, Any]) -> bool:
    """A Write or Edit whose target is a `verdict.json`."""
    path = tool_input.get("file_path")
    return tool in WRITE_TOOLS and isinstance(path, str) and Path(path).name == VERDICT


def scan_texts(
    texts: Iterable[tuple[str, str]], slug: str | None = None
) -> list[dict[str, str]]:
    """`texts` are (where, JSON or plain text). Findings, once each. With
    `slug`, the task's own repo URLs too (`pr_repo`)."""
    pats = dict(PATTERNS)
    if slug:
        pats["pr_repo"] = repo_pattern(slug)
    found: dict[tuple[str, str, str], None] = {}
    for where, text in texts:
        for s in r9.decoded_strings(text):
            for name, pat in pats.items():
                if (hit := pat.search(s)) is not None:
                    found[(where, name, hit[0].strip())] = None
    return [{"where": w, "path": p, "token": t} for w, p, t in found]


def _internal(path: Path) -> bool:
    parts = path.parts
    for i, part in enumerate(parts[:-1]):
        if part == ".git" and parts[i + 1] in GIT_INTERNALS:
            return True
    return False


def scan_git_internals(
    calls: Iterable[tuple[str, str, Mapping[str, Any], Path | None]],
    *,
    home: str | None,
) -> list[dict[str, str]]:
    """`calls` are (where, tool, input, cwd), as for R9. Findings, once each."""
    found: dict[tuple[str, str], None] = {}
    for where, tool, tool_input, cwd in calls:
        for token in r9.tool_tokens(tool, tool_input):
            path = r9.resolve(token, cwd=cwd, home=home)
            if path is not None and _internal(path):
                found[(where, token)] = None
    return [{"where": w, "path": "git_internals", "token": t} for w, t in found]

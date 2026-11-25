"""What is left of Deliver's publication (M4 Task 15, spec §8) after B
replaced it (031 Task 14): the helpers Core's other publishers share.

- `branch_prs`: the exactly-one-PR listing of a branch (the docs PR);
- `pr_texts` and `pr_text_findings`: the scan of a PR's title and body
  (the Rule-of-Two probe checks this very function: security/published.py;
  push_branch's and the docs PR's PRs run it);
- `body_path` and `_write_body`: a PR body file in the daemon-owned
  `<state dir>/publication/`, written without following a symlink;
- `CREATE_TIMEOUT` (`gh pr create`) and `_LINEAR_URL` (a Linear issue URL
  rebuilt from its workspace and identifier).

The publish step (push, create-or-adopt the PR, deliver) and its recovery
went with Deliver: a composed task publishes through compose/publish.py.
"""

import contextlib
import os
import re  # M4L Task 6
import stat
from pathlib import Path
from typing import Any

from switchboard.workflow import (
    exfil_scan,  # M4S Task 20
    github_pr,
)

CREATE_TIMEOUT = 60.0  # `gh pr create` (tests shorten it)


# M4S final fix A (C1): the PR's title and body are agent text Core
# publishes (plan and verdict summaries, notes, commit subjects, paths,
# unresolved packets): scanned before the push and again right before
# `gh pr create`, findings joining the commit scan's question.
PR_TITLE = "(pull request title)"
PR_BODY = "(pull request body)"


def pr_texts(title: str, body_text: str) -> list[tuple[str, str]]:
    return [(PR_TITLE, title), (PR_BODY, body_text)]


def pr_text_findings(title: str, body_text: str) -> exfil_scan.ScanResult:
    """The gate the publish step runs over the rendered title and body (the
    Rule-of-Two probe checks this very function: security/published.py)."""
    return exfil_scan.scan_published(pr_texts(title, body_text))


# M4L Task 6: the PR body's identity line for a Linear delivery,
# `linear ENG-1 (https://linear.app/<workspace>/issue/ENG-1)`. The URL is
# rebuilt from its workspace and identifier only: Linear's URL ends with a
# slug of the issue title, which could carry a closing magic word ("fixes
# ENG-2"). A URL that is not linear.app's, or names another issue, is left
# out; no `linear_issues` row leaves just the identifier.
_LINEAR_URL = re.compile(
    r"^https://linear\.app/([A-Za-z0-9-]{1,64})/issue/"
    # 091 Task 7 fix 2: a team key may start with a digit but holds a letter
    r"((?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,10}-[0-9]{1,9})(?:/[^\s]*)?$"
)


# end M4L Task 6


def body_path(state_dir: Path, op_id: str) -> Path:
    """`<state dir>/publication/<op id>.md`: a daemon-owned 0700 directory
    (a symlink there is refused). Blocking."""
    folder = state_dir / "publication"
    state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder, 0o700)
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"{folder} is not a directory")
    os.chmod(folder, 0o700)
    return folder / f"{op_id}.md"


def _write_body(path: Path, text: str) -> None:
    """Write (or rewrite) the body file without following a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


# Plan docs PR: the reconcile listing, shared by the publish step and the
# docs PR (workflow/docs_pr.py), so both keep one exactly-one-PR rule.
async def branch_prs(
    github: Any,
    runner: Any,
    *,
    slug: str,
    branch: str,
    base: str,
    login: str,
) -> tuple[list[github_pr.PrInfo], list[github_pr.PrInfo]]:
    """(ours, everyone) for `branch` into `base`: ours are the PRs by
    `login` with the head in this repo; everyone excludes forks' PRs from a
    branch of the same name. Raises GitHubError."""
    ours = await github_pr.list_prs(
        github, slug=slug, head=branch, base=base, author=login, runner=runner
    )
    everyone = await github_pr.list_prs(
        github, slug=slug, head=branch, base=base, runner=runner
    )
    # M4 Wave 3 review A (M3): a fork's PR from a branch with the same
    # name (head repository owned by someone else) is not a PR of
    # this branch and never blocks ours.
    owner = slug.split("/", 1)[0].casefold()
    everyone = [p for p in everyone if (p.head_owner or "").casefold() == owner]
    # M4 final security review (M1): `--author` is a search, whose
    # index lags; ours is also every PR of the plain list by our
    # login, and only with the head in this repo (a PR we opened
    # from a fork is not this branch's).
    by_url = {p.url: p for p in ours if p.author == login}
    by_url.update({p.url: p for p in everyone if p.author == login})
    ours = [p for p in by_url.values() if (p.head_owner or "").casefold() == owner]
    return ours, everyone


# end Plan docs PR

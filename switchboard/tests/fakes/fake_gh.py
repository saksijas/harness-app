#!/usr/bin/env python3
"""A fake `gh` for M4 tests (Task 6; reused by Tasks 15, 18, 20-24).

Copy or symlink onto PATH as `gh` (chmod +x). State lives in
$GH_CONFIG_DIR/fake_state.json, the only variable that survives
GitHubAuth.env:

    {"login": "sb-bot",
     "prs": [{"number", "url", "repo", "state", "isDraft", "headRefOid",
              "author": {"login"}, "headRepositoryOwner": {"login"} (optional:
              defaults to the repo's owner), "head", "base", "title", "body"}],
     "next": 1,
     "fail": {"create": null | "error" | "timeout_after_create"
                        | "timeout_before_create" | "foreign_url",
              "list": null | "error", "view": null | "error",
              "user": null | "error"},
     "branch_heads": {"<head>": "<sha>"},
     "author_search_stale": false (M4 final security review M1: true makes
         `pr list --author` find nothing, like GitHub's lagging search index),
     "FAKE_GH_REMOTES": "<dir holding <slug>.git bare repos>" (optional),
     "calls": [[argv...]]}

Answers `api user`, `pr list`, `pr create`, `pr view`, `auth git-credential`
and `auth status`; every argv is appended to `calls`. Flags may be given as
`--flag value` or `--flag=value`, like real gh.

Like real gh (M4 security review): `pr create` exits 1 when the head branch
does not exist (neither in FAKE_GH_REMOTES nor in branch_heads), when head ==
base, or when head has no commits that base lacks; an open PR's headRefOid
is read live from FAKE_GH_REMOTES by `pr list` and `pr view` (a closed or
merged PR keeps the head it had); `pr list --author` filters by login. "error" prints a
token-looking line on stderr and exits 1. `timeout_after_create` records the
PR, then sleeps 120 s; `timeout_before_create` sleeps without recording.
State is written with os.replace under an flock, so a killed process leaves a
whole file.

M4b Task 4 (read-only stack reviews):
- `pr view <n> --repo <slug>` honours --repo (a row of another repo is not
  found) and also answers `headRefName` / `baseRefName` (from the row's
  `head` / `base`) and `isCrossRepository` (the row's value, else whether
  headRepositoryOwner differs from the repo's owner).
- An open PR's headRefOid is the bare remote's `refs/pull/<n>/head` when it
  exists (what GitHub serves for a PR, forks included), else the branch.
- `fail.view`: "garbage" prints `{}`, "timeout" sleeps 120 s, "error" as M4.
- Forbidden commands: `pr comment|review|merge|edit|close|reopen|ready|lock|
  unlock|delete`, `api` with a non-GET method (-X/--method, or -f/-F/--field/
  --raw-field/--input without -X GET), and `repo edit|delete|archive|rename`
  append their argv to `state["forbidden"]` and exit 1. With
  `"read_only": true` (every M4b world) `pr create` is forbidden too, and so
  is anything but `api user`, `auth status|git-credential`, `pr view|list`.
- stacked PRs Task 4: with `"pr_edit": true`, `pr edit <n> --repo=<slug>
  --base=<b>` (that shape only) moves the PR's `base` (and its pr_reads
  row's baseRefName); `fail.edit` "error" exits 1 and changes nothing.
  `view_faults: {"<n>": k}` makes the next k `pr view <n>` calls fail as
  `fail.view` "error" does (an HTTP 500).

P2 Task 1 (PR watcher reads; the module is prwatch/gh_reads.py):
- State key `pr_reads["<slug>#<n>"]` (the old `prs` list is unchanged):
  {state, headRefOid, baseRefName, headRefName, author, isDraft, mergedAt,
   number, url, files: [{"path"}], issue_comments / review_comments /
   reviews: [item dicts in the NDJSON shape the module's jq emits, minus
   "kind"], checks: "none" | {"required": [..], "all": [..], "pending": bool}}
  and `compare["<base>...<head>"]` = [{sha, message, parents, files:
  [{path, patch}]}]. `pr view` uses a pr_reads row when one exists, else the
  old `prs` rows. `pr checks` exits 8 when pending, 1 when a check failed
  (JSON still printed, like gh), 1 with "no checks reported" when none.
- `api [--paginate] repos/...` prints NDJSON, `page_size` items per page
  (state key, default 2); the jq text is ignored.
- Faults: fail = {"endpoint": pr_view|files|checks|issue_comments|
  review_comments|reviews|compare|commit, "page": <n, default 1>, "mode":
  error|timeout|junk|rate_limit|auth}. Earlier pages are printed first, like
  gh. rate_limit prints GitHub's real text plus an x-ratelimit-reset epoch
  (state "rate_limit_reset", default now + 300).

081 (the CI watcher, prwatch/ci_watch.py): a check row may carry `state`,
`link`, `description`, `startedAt`, `completedAt` (printed as given);
`run view <id> --repo <slug> --log-failed` prints `ci_runs["<id>"]` (unknown:
HTTP 404).

P2b Task 2 (GitHub issues; the module is github_issues/api.py):
- State key `issues["<slug>#<n>"]` = {"issue": {raw REST issue: number,
  node_id, html_url, title, body, state, state_reason, user, labels:
  [{name}], assignees: [{login}], updated_at, "pull_request" (optional)},
  "comments": [raw REST comments], "events": [raw REST events]}. Top-level:
  `repo_meta["<slug>"]` = {default_branch, has_issues, can_push} (default
  main/true/true), `issues_write` (bool: the one comment POST is allowed only
  when true; each POST appends the comment, authored by `viewer`, else
  `login`, and answers like GitHub), `users` (optional list: when set only
  these logins exist for `api users/<login>`), `now` (timestamp for posted
  comments). The jq text is ignored: the fake prints the shapes the module's
  filters emit. `api repos/<slug>/issues?...` filters by labels, assignee and
  since, sorted by updated_at.
- Faults, same shape as P2: fail = {"endpoint": issues_list|issue|comments|
  events|post|repo, "page", "mode": error|timeout|junk|rate_limit|auth|
  timeout_after_post}. timeout_after_post appends the comment, then times out.
- Still forbidden (recorded in `forbidden`): `issue close|edit`, label writes,
  PATCH/DELETE, any POST that is not the comment POST with issues_write on.
agents gh (core/agent_gh.verify_write and agents' own writes), opt-in with
`"agent_writes": true` (every older world is unchanged):
- `api graphql ... -f id=<thread>` answers the node lookup from
  `threads["<id>"]` = {"slug", "number"} (an unknown id: `node: null`);
- `api repos/<slug>/actions/runs/<id>` answers from `runs["<id>"]` =
  {"head_branch", "full_name"} (unknown: 404);
- `pr comment|edit`, `run rerun` and the replies / issue-comment POSTs are
  recorded in `agent_calls` and answer `{}`;
- `agent_fail`: "error" (exit 1, a token-looking line on stderr) or
  "timeout" (sleeps 120 s) for the two lookups.
055 Task 3 (Core's review writes; the module is review_gh/gh.py), opt-in
with `"review_writes": true`, on the P2 `pr_reads["<slug>#<n>"]` rows:
- `api -X POST repos/<slug>/pulls/<n>/reviews --input <file>` adds a review
  (`review_state` COMMENTED) and one review comment per `comments[]` entry
  (fresh ids from `next_gh_id`, default 9001), each the root of a thread in
  `review_threads["<slug>#<n>"]` = [{id, isResolved, root}]; prints {id}.
- `api -X POST repos/<slug>/pulls/<n>/comments/<id>/replies -f body=..`
  adds a review comment with `in_reply_to`; `api -X POST
  repos/<slug>/issues/<n>/comments -f body=..` an issue comment (a PR row).
- `api graphql` with `reviewThreads` lists the threads (first comment's
  databaseId); with `resolveReviewThread` (`-f id=<thread>`) resolves one.
- `fail.review_post`: "timeout_after_post" (adds it, then sleeps 120 s),
  "422_inline" (exit 1 when the review has inline comments), "error".
Every write is also appended to `review_calls`. A `pr_reads` row with
`live_head: <branch>` answers `pr view` with that branch's tip on the bare
remote (FAKE_GH_REMOTES), as GitHub follows a PR's pushes.
P3 Task 2 (eval harvest; the module is evals/gh_allow.py):
- State key `merged_prs["<slug>"]` = [{number, title, body, author, mergeCommit:
  {"oid"}, baseRefName, files: [{"path"}], mergedAt}]. `pr list --repo
  <slug> --state merged` answers from it (newest mergedAt first, `--json`
  projected, `--limit` applied) whenever the key exists. Review comments
  come from the P2 `pr_reads` rows (`api repos/.../comments|reviews`).
- `fail.merged_list`: "error" as M4.
071 (the merge lane; the module is prwatch/merge_lane.py), opt-in with
`"merge_writes": true`, on the P2 `pr_reads["<slug>#<n>"]` rows:
- `api -X PUT repos/<slug>/pulls/<n>/merge -f sha=<h> -f merge_method=<m>`:
  a head other than the row's `headRefOid` answers HTTP 409; else the row
  becomes MERGED (`mergeCommit.oid` a fresh sha, `merged_head`, `merge_method`).
- `api -X PUT repos/<slug>/pulls/<n>/update-branch -f expected_head_sha=<h>`:
  the row's head becomes a fresh merge commit whose parents
  (`commit_parents[<sha>]`) are [<h>, "b" * 40], and `mergeStateStatus`
  becomes `update_to` (default CLEAN); 422 when the row is not BEHIND.
- the queue's enqueue (`pr` `merge <n> --repo <slug> --match-head-commit
  <h>`): the row's `queued` becomes <h>.
- reads: `api repos/<slug>/commits/<sha> --jq <parents jq>` answers
  `commit_parents[<sha>]`; `api repos/<slug> --jq <merge settings jq>`
  answers `repo_merge` (default every method allowed).
- `merge_faults`: a list, one entry used per merge or update-branch call:
  "timeout_after" (merges, then sleeps 120 s), "timeout_before" (sleeps),
  "http_<status>" or "http_<status>:<message>" (exit 1, nothing changes),
  null (normal). Every write is appended to `merge_calls`.
- `after_merge_view_faults`: k, used by the next merge or update-branch
  call: the PR's next k `pr view` reads fail (as `view_faults`).
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote

STATE = Path(os.environ.get("GH_CONFIG_DIR", ".")) / "fake_state.json"
LOCK = STATE.with_name("fake_state.lock")
FIELDS_ALL = (
    "number",
    "url",
    "state",
    "isDraft",
    "headRefOid",
    "author",
    "headRepositoryOwner",
)
_LOCK_FD: list = []


def unlock() -> None:
    """Release the state lock before a long sleep, so other calls proceed."""
    for fd in _LOCK_FD:
        fcntl.flock(fd, fcntl.LOCK_UN)


def load() -> dict:
    return json.loads(STATE.read_text())


def save(state: dict) -> None:
    tmp = STATE.with_name(f"fake_state.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, STATE)


def flag(argv: list[str], name: str) -> str | None:
    for i, arg in enumerate(argv):
        if arg == name:
            return argv[i + 1] if i + 1 < len(argv) else None
        if arg.startswith(name + "="):
            return arg[len(name) + 1 :]
    return None


def fail(state: dict, kind: str) -> str | None:
    return (state.get("fail") or {}).get(kind)


def error(code: int = 1) -> int:
    print("HTTP 500: something broke (token ghp_FAKEFAKEFAKE1234)", file=sys.stderr)
    return code


def project(pr: dict, fields: str | None) -> dict:
    names = fields.split(",") if fields else list(FIELDS_ALL)
    # headRepositoryOwner: the PR's own value, else the repo's owner (a PR
    # from a branch of the repo itself, as `pr create` makes).
    owner = {"login": (pr.get("repo") or "/").split("/")[0]}
    full = {"headRepositoryOwner": owner, **pr}
    # M4b Task 4
    full = {**stack_fields(full), **full}
    # end M4b Task 4
    return {n: full.get(n) for n in names}


def _git(state: dict, slug: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "--git-dir",
            str(Path(state["FAKE_GH_REMOTES"]) / f"{slug}.git"),
            *args,
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    )


def branch_sha(state: dict, slug: str, branch: str) -> str | None:
    """The branch's SHA (FAKE_GH_REMOTES first, then branch_heads), or None."""
    if state.get("FAKE_GH_REMOTES"):
        res = _git(state, slug, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
        if res.returncode == 0:
            return res.stdout.strip()
    return (state.get("branch_heads") or {}).get(branch)


def head_sha(state: dict, slug: str, head: str) -> str:
    return branch_sha(state, slug, head) or "0" * 40


def no_commits(state: dict, slug: str, head_oid: str, base: str) -> bool:
    """True when head adds nothing to base (head is base or an ancestor)."""
    base_oid = branch_sha(state, slug, base)
    if base_oid is None:
        return False
    if head_oid == base_oid:
        return True
    if state.get("FAKE_GH_REMOTES"):
        res = _git(state, slug, "merge-base", "--is-ancestor", head_oid, base_oid)
        return res.returncode == 0
    return False


def live(state: dict, pr: dict) -> dict:
    """An open PR follows its branch; a closed or merged one keeps its head."""
    # M4b Task 4: GitHub's refs/pull/<n>/head first, when the remote has it.
    if pr.get("state") == "OPEN" and (sha := pull_head(state, pr)):
        return {**pr, "headRefOid": sha}
    # end M4b Task 4
    if pr.get("state") == "OPEN" and state.get("FAKE_GH_REMOTES"):
        sha = branch_sha(state, pr.get("repo", ""), pr["head"])
        if sha:
            return {**pr, "headRefOid": sha}
    return pr


def same(a: str | None, b: str | None) -> bool:
    return (a or "").lower() == (b or "").lower()


def pr_create(state: dict, argv: list[str]) -> int:
    mode = fail(state, "create")
    if mode == "error":
        return error()
    if mode == "timeout_before_create":
        unlock()
        time.sleep(120)
        return 1
    slug = flag(argv, "--repo") or ""
    head, base = flag(argv, "--head") or "", flag(argv, "--base") or ""
    for pr in state["prs"]:
        owner = (pr.get("headRepositoryOwner") or {}).get("login")
        if (
            same(pr.get("repo"), slug)
            and (owner is None or same(owner, slug.split("/")[0]))  # not a fork's
            and pr["head"] == head
            and pr["base"] == base
            and pr["state"] == "OPEN"
        ):
            print(
                f'a pull request for branch "{head}" into branch "{base}" already '
                f"exists:\n{pr['url']}",
                file=sys.stderr,
            )
            return 1
    oid = branch_sha(state, slug, head)
    if oid is None:
        print(
            f"pull request create failed: Head ref {head!r} not found", file=sys.stderr
        )
        return 1
    if head == base or no_commits(state, slug, oid, base):
        print(
            f"pull request create failed: No commits between {base} and {head}",
            file=sys.stderr,
        )
        return 1
    body_path = flag(argv, "--body-file")
    body = Path(body_path).read_text() if body_path else ""
    number = state.get("next", 1)
    url = f"https://github.com/{slug}/pull/{number}"
    state["prs"].append(
        {
            "number": number,
            "url": url,
            "repo": slug,
            "state": "OPEN",
            "isDraft": "--draft" in argv,
            "headRefOid": oid,
            "author": {"login": state.get("login", "sb-bot")},
            "head": head,
            "base": base,
            "title": flag(argv, "--title") or "",
            "body": body,
        }
    )
    state["next"] = number + 1
    save(state)
    if mode == "timeout_after_create":
        unlock()
        time.sleep(120)
        return 1
    if mode == "foreign_url":
        print(f"https://github.com/someone-else/fork/pull/{number}")
        return 0
    print("Creating pull request for", head, "into", base, file=sys.stderr)
    print(url)
    return 0


def pr_list(state: dict, argv: list[str]) -> int:
    if fail(state, "list") == "error":
        return error()
    slug, head, base = flag(argv, "--repo"), flag(argv, "--head"), flag(argv, "--base")
    want = (flag(argv, "--state") or "open").upper()
    limit = int(flag(argv, "--limit") or 30)
    out = []
    for pr in sorted(state["prs"], key=lambda p: p["number"], reverse=True):
        if slug and not same(pr.get("repo", slug), slug):
            continue
        if (head and pr["head"] != head) or (base and pr["base"] != base):
            continue
        if want != "ALL" and pr["state"] != want:
            continue
        author = flag(argv, "--author")
        if author and state.get("author_search_stale"):
            continue
        if author and (pr.get("author") or {}).get("login") != author:
            continue
        out.append(project(live(state, pr), flag(argv, "--json")))
    print(json.dumps(out[:limit]))
    return 0


def pr_view(state: dict, argv: list[str]) -> int:
    if fail(state, "view") == "error":
        return error()
    # M4b Task 4
    if fail(state, "view") == "garbage":
        print("{}")
        return 0
    if fail(state, "view") == "timeout":
        unlock()
        time.sleep(120)
        return 1
    repo = flag(argv, "--repo")
    # end M4b Task 4
    target = argv[2] if len(argv) > 2 else ""
    # stacked PRs review M1: a read of one PR fails k times
    faults = state.get("view_faults") or {}
    if faults.get(target, 0) > 0:
        faults[target] -= 1
        save(state)
        return error()
    # P2 Task 1
    row = p2_row(state, repo, target)
    if row is not None or fail_p2(state, "pr_view") or "pr_reads" in state:
        return p2_view(state, argv, row)
    # end P2 Task 1
    for pr in state["prs"]:
        if repo and not same(pr.get("repo", repo), repo):  # M4b Task 4
            continue
        if same(pr["url"], target) or str(pr["number"]) == target:
            print(json.dumps(project(live(state, pr), flag(argv, "--json"))))
            return 0
    print("no pull requests found", file=sys.stderr)
    return 1


# M4b Task 4
PR_WRITES = frozenset(
    {"comment", "review", "merge", "edit", "close", "reopen", "ready", "lock",
     "unlock", "delete"}
)  # fmt: skip
REPO_WRITES = frozenset({"edit", "delete", "archive", "rename"})
READ_ONLY_OK = (
    ["api", "user"], ["auth", "status"], ["auth", "git-credential"],
    ["pr", "view"], ["pr", "list"],
)  # fmt: skip


def stack_fields(pr: dict) -> dict:
    """headRefName / baseRefName / isCrossRepository for a PR row."""
    owner = (pr.get("headRepositoryOwner") or {}).get("login")
    repo_owner = (pr.get("repo") or "/").split("/")[0]
    return {
        "headRefName": pr.get("head"),
        "baseRefName": pr.get("base"),
        "isCrossRepository": not same(owner, repo_owner) if owner else False,
    }


def pull_head(state: dict, pr: dict) -> str | None:
    if not state.get("FAKE_GH_REMOTES") or not isinstance(pr.get("number"), int):
        return None
    res = _git(
        state,
        pr.get("repo", ""),
        "rev-parse",
        "--verify",
        "-q",
        f"refs/pull/{pr['number']}/head",
    )
    return res.stdout.strip() if res.returncode == 0 else None


def api_method(argv: list[str]) -> str:
    method = flag(argv, "-X") or flag(argv, "--method")
    if method:
        return method.upper()
    writes = ("-f", "-F", "--field", "--raw-field", "--input")
    if any(a in writes or a.startswith(tuple(w + "=" for w in writes)) for a in argv):
        return "POST"
    return "GET"


def base_edit(state: dict, argv: list[str]) -> bool:
    """stacked PRs Task 4: Core's one allowed PR write (see the docstring)."""
    return (
        bool(state.get("pr_edit"))
        and argv[:2] == ["pr", "edit"]
        and len(argv) == 5
        and argv[2].isdigit()
        and argv[3].startswith("--repo=")
        and argv[4].startswith("--base=")
    )


# 050 Task 8: Core's close of a started-over task's PR, allowed only when
# the world sets `pr_close` (like `pr_edit`); the PR's state is CLOSED and
# the comment kept in `closed_comments`.
def pr_close_allowed(state: dict, argv: list[str]) -> bool:
    return (
        bool(state.get("pr_close"))
        and argv[:2] == ["pr", "close"]
        and len(argv) == 5
        and argv[2].isdigit()
        and argv[3].startswith("--repo=")
        and argv[4].startswith("--comment=")
    )


def pr_close(state: dict, argv: list[str]) -> int:
    if fail(state, "close") == "error":
        return error()
    slug, number = flag(argv, "--repo"), int(argv[2])
    for pr in state["prs"]:
        if pr["number"] == number and same(pr.get("repo", slug), slug):
            pr["state"] = "CLOSED"
            state.setdefault("closed_comments", []).append(
                {"number": number, "comment": flag(argv, "--comment")}
            )
            save(state)
            return 0
    print("no pull requests found", file=sys.stderr)
    return 1


# end 050 Task 8


def pr_edit(state: dict, argv: list[str]) -> int:
    if fail(state, "edit") == "error":
        return error()
    slug, base, number = flag(argv, "--repo"), flag(argv, "--base"), int(argv[2])
    for pr in state["prs"]:
        if pr["number"] == number and same(pr.get("repo", slug), slug):
            pr["base"] = base
            row = (state.get("pr_reads") or {}).get(f"{slug}#{number}")
            if row is not None:
                row["baseRefName"] = base
            save(state)
            print(pr["url"])
            return 0
    print("no pull requests found", file=sys.stderr)
    return 1


def forbidden(state: dict, argv: list[str]) -> bool:
    cmd = argv[:2]
    if base_edit(state, argv):  # stacked PRs Task 4
        return False
    if pr_close_allowed(state, argv):  # 050 Task 8
        return False
    # P2b Task 2
    if p2b_post(argv) is not None:
        return not state.get("issues_write")
    if cmd[:1] == ["issue"] and cmd[1:] and cmd[1] in ISSUE_WRITES:
        return True
    if state.get("read_only") and p2b_api_read(argv):
        return False
    # end P2b Task 2
    if cmd[:1] == ["pr"] and cmd[1:] and cmd[1] in PR_WRITES:
        return True
    if cmd[:1] == ["api"] and api_method(argv) != "GET":
        return True
    if cmd[:1] == ["repo"] and cmd[1:] and cmd[1] in REPO_WRITES:
        return True
    # P2 Task 1: the watcher's reads are allowed in read-only worlds
    if state.get("read_only") and (cmd == ["pr", "checks"] or p2_api_read(argv)):
        return False
    # end P2 Task 1
    return bool(state.get("read_only")) and cmd not in READ_ONLY_OK


# end M4b Task 4


# P2 Task 1
def fail_p2(state: dict, endpoint: str) -> bool:
    f = state.get("fail") or {}
    return f.get("endpoint") == endpoint and bool(f.get("mode"))


def p2_row(state: dict, repo: str | None, target: str) -> dict | None:
    rows = state.get("pr_reads") or {}
    if repo and target.isdigit():
        return rows.get(f"{repo}#{target}")
    # 031 Task 14: a PR's URL too (a target read: the fix task adopts the PR)
    m = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", target)
    if repo and m and m.group(1).casefold() == repo.casefold():
        return rows.get(f"{repo}#{m.group(2)}")
    # end 031 Task 14
    return None


def p2_fault(state: dict, endpoint: str, page: int) -> int | None:
    """The configured fault for this endpoint and page, as an exit code, or None."""
    f = state.get("fail") or {}
    if f.get("endpoint") != endpoint or int(f.get("page") or 1) != page:
        return None
    mode = f.get("mode")
    if mode == "error":
        return error()
    if mode == "timeout":
        unlock()
        time.sleep(120)
        return 1
    if mode == "junk":
        print("<html>not json at all</html>")
        return 0
    if mode == "auth":
        print("HTTP 401: Bad credentials (https://api.github.com/)", file=sys.stderr)
        return 1
    # P2b Task 7: `http_<status>` answers a bare HTTP error (403, 404, 500 ...)
    if isinstance(mode, str) and mode.startswith("http_"):
        print(f"HTTP {mode[5:]}: scripted failure", file=sys.stderr)
        return 1
    # end P2b Task 7
    # P2b Task 11: GitHub's secondary limit: no reset header, a wait text.
    # No retry-after on purpose: real `gh` prints none, so the product
    # deliberately uses its 15-minute default (to be verified in the live run).
    if mode == "secondary_rate_limit":
        print(
            "HTTP 403: You have exceeded a secondary rate limit. Please wait "
            "a few minutes before you try again. (https://api.github.com/)",
            file=sys.stderr,
        )
        return 1
    # end P2b Task 11
    if mode == "rate_limit":
        reset = state.get("rate_limit_reset") or int(time.time()) + 300
        print(
            "gh: API rate limit exceeded for user ID 1. (HTTP 403)\n"
            f"x-ratelimit-reset: {reset}",
            file=sys.stderr,
        )
        return 1
    return None


def p2_view(state: dict, argv: list[str], row: dict | None) -> int:
    if (code := p2_fault(state, "pr_view", 1)) is not None:
        return code
    if row is None:
        print("Could not resolve to a PullRequest with that number", file=sys.stderr)
        return 1
    fields = flag(argv, "--json") or ""
    if fields == "files":
        if (code := p2_fault(state, "files", 1)) is not None:
            return code
        print(json.dumps({"files": row.get("files", [])}))
        return 0
    # 055 Task 3: a row with `live_head` (a branch) follows the bare remote
    if row.get("live_head") and state.get("FAKE_GH_REMOTES"):
        sha = branch_sha(state, flag(argv, "--repo") or "", row["live_head"])
        row = {**row, "headRefOid": sha or row.get("headRefOid")}
    # end 055 Task 3
    print(json.dumps({n: row.get(n) for n in fields.split(",")}))
    return 0


def p2_checks(state: dict, argv: list[str]) -> int:
    if (code := p2_fault(state, "checks", 1)) is not None:
        return code
    row = p2_row(state, flag(argv, "--repo"), argv[2] if len(argv) > 2 else "")
    if row is None:
        print("Could not resolve to a PullRequest with that number", file=sys.stderr)
        return 1
    checks = row.get("checks")
    if not isinstance(checks, dict):
        branch = row.get("headRefName")
        print(f"no checks reported on the '{branch}' branch", file=sys.stderr)
        return 1
    want = "required" if "--required" in argv else "all"
    rows = checks.get(want, [])
    if want == "required" and not rows:
        branch = row.get("headRefName")
        print(f"no checks reported on the '{branch}' branch", file=sys.stderr)
        return 1
    print(json.dumps(rows))
    buckets = {c["bucket"] for c in rows}
    if checks.get("pending") or "pending" in buckets:
        return 8
    return 1 if buckets & {"fail", "cancel"} else 0


def p2_api_read(argv: list[str]) -> bool:
    return argv[:1] == ["api"] and any(a.startswith("repos/") for a in argv[1:])


def p2_api(state: dict, argv: list[str]) -> int:
    path = next(a for a in argv[1:] if a.startswith("repos/"))
    parts = path.split("/")  # repos, owner, repo, ...
    slug = "/".join(parts[1:3])
    rest = parts[3:]
    if rest[:1] == ["compare"]:
        return p2_compare(state, "...".join(rest[1:]) if len(rest) > 2 else rest[1])
    if rest[:1] == ["commits"] and len(rest) == 2:
        return p2_commit(state, rest[1])
    if len(rest) == 3 and rest[0] in ("issues", "pulls"):
        row = (state.get("pr_reads") or {}).get(f"{slug}#{rest[1]}")
        name = {"comments": "issue_comments", "reviews": "reviews"}[rest[2]]
        kind = (
            "issue_comment"
            if rest[0] == "issues"
            else ("review" if rest[2] == "reviews" else "review_comment")
        )
        if rest[0] == "pulls" and rest[2] == "comments":
            name = "review_comments"
        if row is None:
            print("HTTP 404: Not Found", file=sys.stderr)
            return 1
        items = [{"kind": kind, **i} for i in row.get(name, [])]
        size = max(1, int(state.get("page_size") or 2))
        pages = [items[i : i + size] for i in range(0, len(items), size)] or [[]]
        for n, page in enumerate(pages, 1):
            if fail_p2(state, name) and int(state["fail"].get("page") or 1) == n:
                return p2_fault(state, name, n) or 0
            for item in page:
                print(json.dumps(item))
        return 0
    print("HTTP 404: Not Found", file=sys.stderr)
    return 1


def p2_compare(state: dict, spec: str) -> int:
    if (code := p2_fault(state, "compare", 1)) is not None:
        return code
    commits = (state.get("compare") or {}).get(spec)
    if commits is None:
        print("HTTP 404: Not Found", file=sys.stderr)
        return 1
    print(json.dumps([c["sha"] for c in commits]))
    return 0


def p2_commit(state: dict, sha: str) -> int:
    if (code := p2_fault(state, "commit", 1)) is not None:
        return code
    for commits in (state.get("compare") or {}).values():
        for c in commits:
            if c["sha"] == sha:
                print(json.dumps({**c, "files": c.get("files", [])}))
                return 0
    print("HTTP 404: Not Found", file=sys.stderr)
    return 1


# end P2 Task 1


# P2b Task 2
ISSUE_WRITES = frozenset(
    {"close", "edit", "reopen", "comment", "create", "delete", "lock", "unlock",
     "pin", "unpin", "transfer", "develop"}
)  # fmt: skip
_P2B_POST = re.compile(r"^repos/([^/]+/[^/]+)/issues/([0-9]+)/comments$")


def p2b_post(argv: list[str]) -> tuple[str, int] | None:
    """(slug, number) when argv is `api --method POST repos/../issues/N/comments
    --input FILE` (and nothing else: `-f` and friends stay forbidden)."""
    if argv[:1] != ["api"] or api_method(argv) != "POST":
        return None
    if any(a in ("-f", "-F", "--field", "--raw-field") for a in argv):
        return None
    if flag(argv, "--input") is None:
        return None
    m = next((_P2B_POST.match(a) for a in argv[1:] if a.startswith("repos/")), None)
    return (m.group(1), int(m.group(2))) if m else None


def p2b_api_read(argv: list[str]) -> bool:
    return argv[:1] == ["api"] and any(a.startswith("users/") for a in argv[1:])


def names(items: list, key: str) -> list[str]:
    return [x[key] if isinstance(x, dict) else x for x in items or []]


def p2b_issue_json(slug: str, row: dict) -> dict:
    i = row["issue"]
    return {
        "node_id": i.get("node_id"),
        "number": i.get("number"),
        "url": i.get("html_url"),
        "repository_url": i.get("repository_url")
        or f"https://api.github.com/repos/{slug}",
        "title": i.get("title"),
        "body": i.get("body") or "",
        "state": i.get("state"),
        "state_reason": i.get("state_reason"),
        "labels": names(i.get("labels"), "name"),
        "assignees": names(i.get("assignees"), "login"),
        "updated_at": i.get("updated_at"),
        "is_pr": "pull_request" in i,
    }


def p2b_comment_json(slug: str, number: int, c: dict) -> dict:
    return {
        "id": c.get("id"),
        "author": (c.get("user") or {}).get("login") or "ghost",
        "association": c.get("author_association"),
        "body": c.get("body") or "",
        "created_at": c.get("created_at"),
        "url": c.get("html_url")
        or f"https://github.com/{slug}/issues/{number}#issuecomment-{c.get('id')}",
    }


def p2b_print_pages(state: dict, endpoint: str, items: list[dict]) -> int:
    """Print NDJSON, `page_size` per page; a fault on page n prints earlier
    pages first, like gh."""
    size = max(1, int(state.get("page_size") or 2))
    pages = [items[i : i + size] for i in range(0, len(items), size)] or [[]]
    for n, page in enumerate(pages, 1):
        if fail_p2(state, endpoint) and int(state["fail"].get("page") or 1) == n:
            return p2_fault(state, endpoint, n) or 0
        for item in page:
            print(json.dumps(item))
    return 0


def p2b_post_comment(state: dict, argv: list[str], slug: str, number: int) -> int:
    f = state.get("fail") or {}
    after = f.get("endpoint") == "post" and f.get("mode") == "timeout_after_post"
    if not after and (code := p2_fault(state, "post", 1)) is not None:
        return code
    row = (state.get("issues") or {}).get(f"{slug}#{number}")
    if row is None:
        print("HTTP 404: Not Found", file=sys.stderr)
        return 1
    try:
        body = json.loads(Path(flag(argv, "--input") or "").read_text())["body"]
    except (OSError, ValueError, KeyError, TypeError):
        print("HTTP 422: Validation Failed", file=sys.stderr)
        return 1
    comments = row.setdefault("comments", [])
    login = state.get("viewer") or state.get("login", "sb-bot")
    comment = {
        "id": 1000 + len(comments) + 1,
        "user": {"login": login},
        "author_association": "MEMBER",
        "body": body,
        "created_at": state.get("now") or "2026-10-14T12:00:00Z",
    }
    comments.append(comment)
    save(state)
    if after:
        unlock()
        time.sleep(120)
        return 1
    print(json.dumps(p2b_comment_json(slug, number, comment)))
    return 0


def p2b_list(state: dict, slug: str, q: dict) -> int:
    found = []
    for key, row in (state.get("issues") or {}).items():
        i = row["issue"]
        if not key.startswith(f"{slug}#") or i.get("state") != "open":
            continue
        if q.get("labels") and not set(q["labels"][0].split(",")) <= set(
            names(i.get("labels"), "name")
        ):
            continue
        # P2b Task 6: GitHub matches logins case-insensitively
        if q.get("assignee") and q["assignee"][0].casefold() not in {
            a.casefold() for a in names(i.get("assignees"), "login")
        }:
            continue
        if q.get("since") and (i.get("updated_at") or "") < q["since"][0]:
            continue
        found.append(row)
    found.sort(key=lambda r: (r["issue"].get("updated_at") or "", r["issue"]["number"]))
    items = [p2b_issue_json(slug, r) for r in found]
    return p2b_print_pages(state, "issues_list", items)


def p2b_api(state: dict, argv: list[str]) -> int | None:
    """Answer the issues calls; None leaves everything else to P2's `api`."""
    post = p2b_post(argv)
    if post is not None:
        return p2b_post_comment(state, argv, *post)
    path = next((a for a in argv[1:] if a.startswith(("repos/", "users/"))), None)
    if path is None:
        return None
    path, _, query = path.partition("?")
    q = parse_qs(query)
    parts = path.split("/")
    if parts[0] == "users" and len(parts) == 2:
        users = state.get("users")
        if users is not None and parts[1] not in users:
            print("HTTP 404: Not Found", file=sys.stderr)
            return 1
        print(json.dumps({"login": parts[1]}))
        return 0
    if parts[0] != "repos" or len(parts) < 3:
        return None
    slug = "/".join(parts[1:3])
    rest = parts[3:]
    if rest == []:
        if (code := p2_fault(state, "repo", 1)) is not None:
            return code
        meta = {"default_branch": "main", "has_issues": True, "can_push": True}
        meta.update((state.get("repo_meta") or {}).get(slug) or {})
        print(json.dumps(meta))
        return 0
    # P2b Task 8: a repo's labels; `labels[slug]` lists the names it has
    # (absent: every label exists)
    if len(rest) == 2 and rest[0] == "labels":
        have = (state.get("labels") or {}).get(slug)
        name = unquote(rest[1])
        if have is not None and name not in have:
            print("HTTP 404: Not Found", file=sys.stderr)
            return 1
        print(json.dumps({"name": name}))
        return 0
    # end P2b Task 8
    if rest == ["issues"]:
        return p2b_list(state, slug, q)
    if rest[:1] != ["issues"] or len(rest) not in (2, 3) or not rest[1].isdigit():
        return None
    number = int(rest[1])
    endpoint = rest[2] if len(rest) == 3 else "issue"
    row = (state.get("issues") or {}).get(f"{slug}#{number}")
    if endpoint not in ("issue", "comments", "events"):
        return None
    if endpoint == "comments" and row is None:
        return None  # a PR's comments: P2's reader
    if endpoint == "issue" and (code := p2_fault(state, "issue", 1)) is not None:
        return code
    if row is None:
        print("HTTP 404: Not Found", file=sys.stderr)
        return 1
    if endpoint == "issue":
        print(json.dumps(p2b_issue_json(slug, row)))
        return 0
    if endpoint == "comments":
        since = (q.get("since") or [""])[0]
        items = [
            p2b_comment_json(slug, number, c)
            for c in row.get("comments", [])
            if (c.get("created_at") or "") >= since
        ]
        return p2b_print_pages(state, "comments", items)
    events = [
        {
            "id": e.get("id"),
            "event": e.get("event"),
            "actor": (e.get("actor") or {}).get("login") or "ghost",
            "label": (e.get("label") or {}).get("name"),
            "created_at": e.get("created_at"),
        }
        for e in row.get("events", [])
    ]
    return p2b_print_pages(state, "events", events)


# end P2b Task 2


# P3 Task 2
def p3_merged_list(state: dict, argv: list[str]) -> int:
    if fail(state, "merged_list") == "error":
        return error()
    rows = (state.get("merged_prs") or {}).get(flag(argv, "--repo") or "", [])
    rows = sorted(rows, key=lambda r: r.get("mergedAt") or "", reverse=True)
    names = (flag(argv, "--json") or "number").split(",")
    limit = int(flag(argv, "--limit") or 30)
    print(json.dumps([{n: r.get(n) for n in names} for r in rows[:limit]]))
    return 0


# end P3 Task 2


# Orchestrator push_branch
# rulesets plan fix
FREE_PLAN_403 = {
    "message": "Upgrade to GitHub Pro or make this repository public to enable "
    "this feature.",
    "documentation_url": "https://docs.github.com/rest/repos/rules"
    "#get-rules-for-a-branch",
    "status": "403",
}
# end rulesets plan fix
_BRANCH_API = re.compile(r"^repos/([^/]+/[^/]+)/(rules/branches|branches)/(.+)$")


def push_branch_api(state: dict, argv: list[str]) -> int | None:
    """`api repos/<slug>/rules/branches/<b>` (the rulesets that apply:
    `branch_rules["<b>"]`, default none; `free_plan`: GitHub's plan 403)
    and `api repos/<slug>/branches/<b>`
    (`protected`: whether `<b>` is in `protected_branches`); GET only.
    Faults: fail = {"endpoint": "branch_rules"|"branch", "mode": ...}."""
    if argv[:1] != ["api"] or api_method(argv) != "GET":
        return None
    path = next((a for a in argv[1:] if a.startswith("repos/")), "")
    m = _BRANCH_API.match(path)
    if m is None:
        return None
    branch = unquote(m[3])
    if m[2] == "rules/branches":
        if (code := p2_fault(state, "branch_rules", 1)) is not None:
            return code
        # rulesets plan fix: a private repo on the free plan has no rulesets;
        # GitHub's recorded answer (body on stdout, gh's line on stderr)
        if state.get("free_plan"):
            print(json.dumps(FREE_PLAN_403, separators=(",", ":")))
            print(f"gh: {FREE_PLAN_403['message']} (HTTP 403)", file=sys.stderr)
            return 1
        # end rulesets plan fix
        print(json.dumps((state.get("branch_rules") or {}).get(branch, [])))
        return 0
    if (code := p2_fault(state, "branch", 1)) is not None:
        return code
    protected = branch in (state.get("protected_branches") or [])
    print(json.dumps({"name": branch, "protected": protected}))
    return 0


# end Orchestrator push_branch


# agents gh
def agent_writes(state: dict, argv: list[str]) -> int | None:
    cmd = argv[:2]
    lookup = cmd == ["api", "graphql"] or (
        cmd[:1] == ["api"]
        and len(argv) > 1
        and re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs/\d+", argv[1]) is not None
    )
    if lookup and state.get("agent_fail") == "error":
        return error()
    if lookup and state.get("agent_fail") == "timeout":
        time.sleep(120)
        return 1
    if cmd == ["api", "graphql"]:
        fields = [argv[i + 1] for i, a in enumerate(argv) if a in ("-f", "-F")]
        ident = next((f[3:] for f in fields if f.startswith("id=")), None)
        row = (state.get("threads") or {}).get(ident or "")
        node = None
        if row is not None:
            node = {
                "__typename": "PullRequestReviewThread",
                "pullRequest": {
                    "number": row["number"],
                    "repository": {"nameWithOwner": row["slug"]},
                },
            }
        print(json.dumps({"data": {"node": node}}))
        return 0
    if lookup:
        run_id = argv[1].rsplit("/", 1)[1]
        row = (state.get("runs") or {}).get(run_id)
        if row is None:
            print("HTTP 404: Not Found", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {"id": int(run_id), "head_branch": row["head_branch"],
                 "repository": {"full_name": row["full_name"]}}
            )
        )  # fmt: skip
        return 0
    writes = cmd in (["pr", "comment"], ["pr", "edit"], ["run", "rerun"]) or (
        cmd[:1] == ["api"]
        and api_method(argv) == "POST"
        and any(re.search(r"/(?:replies|comments)$", a) for a in argv[1:])
    )
    if writes:
        state.setdefault("agent_calls", []).append(argv)
        save(state)
        print("{}")
        return 0
    return None


# end agents gh


# 055 Task 3
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _gh_id(state: dict) -> int:
    n = int(state.get("next_gh_id") or 9001)
    state["next_gh_id"] = n + 1
    return n


def _field(argv: list[str], name: str) -> str | None:
    for i, a in enumerate(argv):
        if a in ("-f", "-F", "--field", "--raw-field") and i + 1 < len(argv):
            key, _, value = argv[i + 1].partition("=")
            if key == name:
                return value
    return None


def review_writes(state: dict, argv: list[str]) -> int | None:
    login = state.get("login", "sb-bot")
    if argv[:2] == ["api", "graphql"]:
        query = _field(argv, "query") or ""
        if "resolveReviewThread" in query:
            ident = _field(argv, "id")
            for threads in (state.get("review_threads") or {}).values():
                for t in threads:
                    if t["id"] == ident:
                        t["isResolved"] = True
            state.setdefault("review_calls", []).append(["resolve", ident])
            save(state)
            print(json.dumps({"data": {"resolveReviewThread": {
                "thread": {"isResolved": True}}}}))  # fmt: skip
            return 0
        if "reviewThreads" in query:
            owner, name = _field(argv, "owner"), _field(argv, "name")
            key = f"{owner}/{name}#{_field(argv, 'number')}"
            nodes = [
                {"id": t["id"], "isResolved": t["isResolved"],
                 "comments": {"nodes": [{"databaseId": t["root"]}]}}
                for t in (state.get("review_threads") or {}).get(key, [])
            ]  # fmt: skip
            print(json.dumps({"data": {"repository": {"pullRequest": {
                "reviewThreads": {"nodes": nodes}}}}}))  # fmt: skip
            return 0
        return None
    if argv[:1] != ["api"] or api_method(argv) != "POST":
        return None
    path = next((a for a in argv[1:] if a.startswith("repos/")), "")
    m = re.fullmatch(r"repos/([^/]+/[^/]+)/(pulls|issues)/(\d+)/(.+)", path)
    if m is None:
        return None
    key = f"{m[1]}#{m[3]}"
    row = (state.get("pr_reads") or {}).get(key)
    if row is None:
        return None
    rest = m[4]
    if m[2] == "pulls" and rest == "reviews":
        payload = json.loads(Path(flag(argv, "--input") or "").read_text())
        mode = fail(state, "review_post")
        if mode == "error":
            return error()
        if mode == "422_inline" and payload.get("comments"):
            print("HTTP 422: Unprocessable Entity (line must be part of the diff)",
                  file=sys.stderr)  # fmt: skip
            return 1
        rid = _gh_id(state)
        row.setdefault("reviews", []).append({
            "gh_id": rid, "author": login, "association": "OWNER",
            "body": payload.get("body", ""), "created_at": _now(),
            "commit_id": payload.get("commit_id"), "review_state": "COMMENTED",
        })  # fmt: skip
        for c in payload.get("comments") or []:
            cid = _gh_id(state)
            row.setdefault("review_comments", []).append({
                "gh_id": cid, "author": login, "association": "OWNER",
                "body": c["body"], "created_at": _now(), "path": c["path"],
                "line": c["line"], "commit_id": payload.get("commit_id"),
                "in_reply_to": None,
            })  # fmt: skip
            state.setdefault("review_threads", {}).setdefault(key, []).append(
                {"id": f"PRRT_{cid}", "isResolved": False, "root": cid}
            )
        state.setdefault("review_calls", []).append(["review", key, payload])
        save(state)
        if mode == "timeout_after_post":
            unlock()
            time.sleep(120)
            return 1
        print(json.dumps({"id": rid}))
        return 0
    body = _field(argv, "body") or ""
    reply = re.fullmatch(r"comments/(\d+)/replies", rest)
    if m[2] == "pulls" and reply:
        cid = _gh_id(state)
        row.setdefault("review_comments", []).append({
            "gh_id": cid, "author": login, "association": "OWNER", "body": body,
            "created_at": _now(), "path": None, "line": None, "commit_id": None,
            "in_reply_to": int(reply[1]),
        })  # fmt: skip
        state.setdefault("review_calls", []).append(["reply", key, int(reply[1]), body])
        save(state)
        print(json.dumps({"id": cid}))
        return 0
    if m[2] == "issues" and rest == "comments":
        cid = _gh_id(state)
        row.setdefault("issue_comments", []).append({
            "gh_id": cid, "author": login, "association": "OWNER", "body": body,
            "created_at": _now(),
        })  # fmt: skip
        state.setdefault("review_calls", []).append(["comment", key, body])
        save(state)
        print(json.dumps({"id": cid}))
        return 0
    return None


# end 055 Task 3


# 071
_PULL_WRITE = re.compile(r"^repos/([^/]+/[^/]+)/pulls/([0-9]+)/(merge|update-branch)$")
_COMMIT_READ = re.compile(r"^repos/([^/]+/[^/]+)/commits/([0-9a-f]{40})$")
_REPO_READ = re.compile(r"^repos/([^/]+/[^/]+)$")
_SENT_THEN_TIMEOUT = -1


def _merge_fault(state: dict) -> int | None:
    faults = state.get("merge_faults") or []
    fault = faults.pop(0) if faults else None
    state["merge_faults"] = faults
    save(state)
    if fault == "timeout_before":
        unlock()
        time.sleep(120)
        return 1
    if isinstance(fault, str) and fault.startswith("http_"):
        status, _, message = fault[5:].partition(":")
        print(f"gh: {message or 'scripted failure'} (HTTP {status})", file=sys.stderr)
        return 1
    return _SENT_THEN_TIMEOUT if fault == "timeout_after" else None


def _fresh_sha(state: dict) -> str:
    n = int(state.get("next_sha") or 1)
    state["next_sha"] = n + 1
    return "c" + f"{n:039x}"


def _enqueue(state: dict, argv: list[str]) -> int:
    slug, head = flag(argv, "--repo"), flag(argv, "--match-head-commit")
    row = (state.get("pr_reads") or {}).get(f"{slug}#{argv[2]}")
    state.setdefault("merge_calls", []).append(argv)
    if row is None or row.get("headRefOid") != head:
        save(state)
        print("gh: head moved (HTTP 409)", file=sys.stderr)
        return 1
    row["queued"] = head
    save(state)
    return 0


def merge_writes(state: dict, argv: list[str]) -> int | None:
    path = next((a for a in argv[1:] if a.startswith("repos/")), "")
    if argv[:1] == ["api"] and api_method(argv) == "GET":
        jq = flag(argv, "--jq") or ""
        if m := _COMMIT_READ.match(path):
            parents = (state.get("commit_parents") or {}).get(m[2])
            if "parents[]" not in jq or parents is None:
                return None
            print(json.dumps(parents))
            return 0
        if _REPO_READ.match(path) and "allow_" in jq:
            allowed = {"squash": True, "merge": True, "rebase": True}
            print(json.dumps({**allowed, **(state.get("repo_merge") or {})}))
            return 0
        return None
    if argv[:2] == ["pr", "merge"]:
        return _enqueue(state, argv)
    m = _PULL_WRITE.match(path)
    if argv[:1] != ["api"] or api_method(argv) != "PUT" or m is None:
        return None
    state.setdefault("merge_calls", []).append(argv)
    if k := state.pop("after_merge_view_faults", 0):
        state.setdefault("view_faults", {})[m[2]] = k
    save(state)
    row = (state.get("pr_reads") or {}).get(f"{m[1]}#{m[2]}")
    if row is None:
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        return 1
    fault = _merge_fault(state)
    if fault is not None and fault != _SENT_THEN_TIMEOUT:
        return fault
    if m[3] == "update-branch":
        if row.get("mergeStateStatus") != "BEHIND":
            print(
                "gh: merge conflict between base and head (HTTP 422)", file=sys.stderr
            )
            return 1
        if _field(argv, "expected_head_sha") != row.get("headRefOid"):
            print("gh: expected head sha didn't match (HTTP 422)", file=sys.stderr)
            return 1
        new = _fresh_sha(state)
        state.setdefault("commit_parents", {})[new] = [row["headRefOid"], "b" * 40]
        row["headRefOid"] = new
        row["mergeStateStatus"] = row.get("update_to") or "CLEAN"
        save(state)
        print(json.dumps({"message": "Updating pull request branch."}))
    else:
        if _field(argv, "sha") != row.get("headRefOid"):
            print("gh: Head branch was modified. (HTTP 409)", file=sys.stderr)
            return 1
        row.update(
            state="MERGED", mergedAt=_now(), mergeCommit={"oid": _fresh_sha(state)},
            merged_head=row["headRefOid"], merge_method=_field(argv, "merge_method"),
        )  # fmt: skip
        save(state)
        print(json.dumps({"merged": True, "sha": row["mergeCommit"]["oid"]}))
    if fault == _SENT_THEN_TIMEOUT:
        unlock()
        time.sleep(120)
        return 1
    return 0


# end 071


# 090 Task 1
def my_prs_search(state: dict, argv: list[str]) -> int | None:
    """`api graphql` with a PR search: answers `state["my_prs"]` (the search
    nodes, as GitHub shapes them); every call is kept in `my_prs_calls` as
    {"q": <search string>, "paged": <has `first: 100`>}. `my_prs_fail` makes it
    exit 1 with a message."""
    if argv[:2] != ["api", "graphql"] or "my_prs" not in state:
        return None
    query = _field(argv, "query") or ""
    if "search(" not in query:
        return None
    state.setdefault("my_prs_calls", []).append(
        {"q": _field(argv, "q"), "paged": "first: 100" in query}
    )
    save(state)
    if state.get("my_prs_fail"):
        print(state["my_prs_fail"], file=sys.stderr)
        return 1
    print(json.dumps({"data": {"search": {"nodes": state["my_prs"]}}}))
    return 0


# end 090 Task 1


# 090 Task 4
def my_prs_email(state: dict, argv: list[str]) -> int | None:
    """`api users/<login> --jq .email`: answers `state["my_prs_emails"][login]`
    (empty when none); each call is kept in `my_prs_email_calls`;
    `my_prs_email_fail` (a list of logins) makes those exit 1."""
    if argv[:1] != ["api"] or "my_prs_emails" not in state or ".email" not in argv:
        return None
    path = next((a for a in argv[1:] if a.startswith("users/")), None)
    if path is None:
        return None
    login = path.split("/", 1)[1]
    state.setdefault("my_prs_email_calls", []).append(login)
    save(state)
    if login in (state.get("my_prs_email_fail") or []):
        print("HTTP 500", file=sys.stderr)
        return 1
    print(state["my_prs_emails"].get(login) or "")
    return 0


# end 090 Task 4


# 090 Task 3
def my_prs_pulls(state: dict, argv: list[str]) -> int | None:
    """Inert unless `state["my_prs_pulls"]` is set ({"<slug>#<n>": {"state":
    "open", "head": sha}}). `api repos/<slug>/pulls/<n>` answers the row's
    `{state, head}` (what the `--jq` asks for); `-X POST .../requested_reviewers`
    is kept in `my_prs_posts` as {"path", "reviewers"} and answers 422 when
    `my_prs_post_fail` is set (for
    PR `my_prs_post_fail_pr` only, when that is set)."""
    pulls = state.get("my_prs_pulls")
    if pulls is None or argv[:1] != ["api"]:
        return None
    path = next((a for a in argv[1:] if a.startswith("repos/")), "")
    m = re.fullmatch(r"repos/([^/]+/[^/]+)/pulls/(\d+)(/requested_reviewers)?", path)
    if m is None:
        return None
    row = pulls.get(f"{m[1]}#{m[2]}")
    if m[3] is None and api_method(argv) == "GET":
        if row is None:
            print("gh: Not Found (HTTP 404)", file=sys.stderr)
            return 1
        print(json.dumps({"state": row["state"], "head": row["head"]}))
        return 0
    if m[3] and api_method(argv) == "POST":
        reviewers = [
            a.partition("=")[2]
            for i, a in enumerate(argv)
            if i and argv[i - 1] == "-f" and a.startswith("reviewers[]=")
        ]
        state.setdefault("my_prs_posts", []).append(
            {"path": path, "reviewers": reviewers}
        )
        save(state)
        only = state.get("my_prs_post_fail_pr")  # fail just this PR's call
        if state.get("my_prs_post_fail") and only in (None, int(m[2])):
            print(state["my_prs_post_fail"], file=sys.stderr)
            return 1
        print(json.dumps({"number": int(m[2])}))
        return 0
    return None


# end 090 Task 3


def main(argv: list[str]) -> int:
    with open(LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _LOCK_FD.append(lock)
        state = load()
        state.setdefault("calls", []).append(argv)
        state.setdefault("prs", [])
        save(state)
        cmd = argv[:2]
        # 055 Task 3
        code = review_writes(state, argv) if state.get("review_writes") else None
        if code is not None:
            return code
        # end 055 Task 3
        # 071
        code = merge_writes(state, argv) if state.get("merge_writes") else None
        if code is not None:
            return code
        # end 071
        # agents gh
        code = agent_writes(state, argv) if state.get("agent_writes") else None
        if code is not None:
            return code
        # end agents gh
        # 090 Task 1
        if (code := my_prs_search(state, argv)) is not None:
            return code
        # end 090 Task 1
        # 090 Task 4
        if (code := my_prs_email(state, argv)) is not None:
            return code
        # end 090 Task 4
        # 090 Task 3
        if (code := my_prs_pulls(state, argv)) is not None:
            return code
        # end 090 Task 3
        # M4b Task 4
        if forbidden(state, argv):
            state.setdefault("forbidden", []).append(argv)
            save(state)
            print(f"fake gh: forbidden in this world: {argv[:2]}", file=sys.stderr)
            # P2b Task 2: a denied comment POST answers like GitHub's 403
            if p2b_post(argv) is not None:
                msg = "HTTP 403: Resource not accessible by integration"
                print(msg, file=sys.stderr)
            # end P2b Task 2
            return 1
        # end M4b Task 4
        if cmd == ["api", "user"]:
            # P2b Task 6: fail = {"endpoint": "user", "mode": ...} (a 401 on
            # every call is a rejected login)
            if (code := p2_fault(state, "user", 1)) is not None:
                return code
            # end P2b Task 6
            if fail(state, "user") == "error":
                return error()
            print(json.dumps({"login": state.get("login", "sb-bot")}))
            return 0
        if cmd == ["auth", "status"]:
            print(f"Logged in to github.com account {state.get('login', 'sb-bot')}")
            return 0
        if cmd == ["auth", "git-credential"]:
            if argv[2:3] == ["get"]:
                sys.stdin.read()
                print(
                    "protocol=https\nhost=github.com\nusername=x-access-token\n"
                    "password=gho_fake_switchboard_token"
                )
            return 0
        if cmd == ["pr", "create"]:
            return pr_create(state, argv)
        if base_edit(state, argv):  # stacked PRs Task 4
            return pr_edit(state, argv)
        if pr_close_allowed(state, argv):  # 050 Task 8
            return pr_close(state, argv)
        # P3 Task 2
        if (
            cmd == ["pr", "list"]
            and "merged_prs" in state
            and (flag(argv, "--state") or "").lower() == "merged"
        ):
            return p3_merged_list(state, argv)
        # end P3 Task 2
        if cmd == ["pr", "list"]:
            return pr_list(state, argv)
        if cmd == ["pr", "view"]:
            return pr_view(state, argv)
        # P2 Task 1
        if cmd == ["pr", "checks"]:
            return p2_checks(state, argv)
        # 081: a GitHub Action's failed log (`ci_runs["<run id>"]` = text)
        if cmd == ["run", "view"] and "--log-failed" in argv:
            text = (state.get("ci_runs") or {}).get(argv[2])
            if text is None:
                print("HTTP 404: Not Found", file=sys.stderr)
                return 1
            sys.stdout.write(text)
            return 0
        # end 081
        # Orchestrator push_branch
        if (code := push_branch_api(state, argv)) is not None:
            return code
        # end Orchestrator push_branch
        # P2b Task 2
        if (code := p2b_api(state, argv)) is not None:
            return code
        # end P2b Task 2
        if p2_api_read(argv):
            return p2_api(state, argv)
        # end P2 Task 1
    print(f"fake gh: unsupported command {argv[:2]}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

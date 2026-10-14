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

P3 Task 2 (eval harvest; the module is evals/gh_allow.py):
- State key `merged_prs["<slug>"]` = [{number, title, body, author, mergeCommit:
  {"oid"}, baseRefName, files: [{"path"}], mergedAt}]. `pr list --repo
  <slug> --state merged` answers from it (newest mergedAt first, `--json`
  projected, `--limit` applied) whenever the key exists. Review comments
  come from the P2 `pr_reads` rows (`api repos/.../comments|reviews`).
- `fail.merged_list`: "error" as M4.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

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


def forbidden(state: dict, argv: list[str]) -> bool:
    cmd = argv[:2]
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
        kind = "issue_comment" if rest[0] == "issues" else (
            "review" if rest[2] == "reviews" else "review_comment"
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


def main(argv: list[str]) -> int:
    with open(LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _LOCK_FD.append(lock)
        state = load()
        state.setdefault("calls", []).append(argv)
        state.setdefault("prs", [])
        save(state)
        cmd = argv[:2]
        # M4b Task 4
        if forbidden(state, argv):
            state.setdefault("forbidden", []).append(argv)
            save(state)
            print(f"fake gh: forbidden in this world: {argv[:2]}", file=sys.stderr)
            return 1
        # end M4b Task 4
        if cmd == ["api", "user"]:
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
        if p2_api_read(argv):
            return p2_api(state, argv)
        # end P2 Task 1
    print(f"fake gh: unsupported command {argv[:2]}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

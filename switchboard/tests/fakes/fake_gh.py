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
    return bool(state.get("read_only")) and cmd not in READ_ONLY_OK


# end M4b Task 4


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
        if cmd == ["pr", "list"]:
            return pr_list(state, argv)
        if cmd == ["pr", "view"]:
            return pr_view(state, argv)
    print(f"fake gh: unsupported command {argv[:2]}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""A fake `gh` for M4 tests (Task 6; reused by Tasks 15, 18, 20-24).

Copy or symlink onto PATH as `gh` (chmod +x). State lives in
$GH_CONFIG_DIR/fake_state.json, the only variable that survives
GitHubAuth.env:

    {"login": "sb-bot",
     "prs": [{"number", "url", "repo", "state", "isDraft", "headRefOid",
              "author": {"login"}, "head", "base", "title", "body"}],
     "next": 1,
     "fail": {"create": null | "error" | "timeout_after_create"
                        | "timeout_before_create" | "foreign_url",
              "list": null | "error", "view": null | "error",
              "user": null | "error"},
     "branch_heads": {"<head>": "<sha>"},
     "FAKE_GH_REMOTES": "<dir holding <slug>.git bare repos>" (optional),
     "calls": [[argv...]]}

Answers `api user`, `pr list`, `pr create`, `pr view`, `auth git-credential`
and `auth status`; every argv is appended to `calls`. "error" prints a
token-looking line on stderr and exits 1. `timeout_after_create` records the
PR, then sleeps 120 s; `timeout_before_create` sleeps without recording.
State is written with os.replace under an flock, so a killed process leaves a
whole file.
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
FIELDS_ALL = ("number", "url", "state", "isDraft", "headRefOid", "author")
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
    if name in argv:
        i = argv.index(name)
        return argv[i + 1] if i + 1 < len(argv) else None
    return None


def fail(state: dict, kind: str) -> str | None:
    return (state.get("fail") or {}).get(kind)


def error(code: int = 1) -> int:
    print("HTTP 500: something broke (token ghp_FAKEFAKEFAKE1234)", file=sys.stderr)
    return code


def project(pr: dict, fields: str | None) -> dict:
    names = fields.split(",") if fields else list(FIELDS_ALL)
    return {n: pr.get(n) for n in names}


def head_sha(state: dict, slug: str, head: str) -> str:
    remotes = state.get("FAKE_GH_REMOTES")
    if remotes:
        res = subprocess.run(
            [
                "git",
                "--git-dir",
                str(Path(remotes) / f"{slug}.git"),
                "rev-parse",
                "--verify",
                "-q",
                f"refs/heads/{head}",
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
        )
        if res.returncode == 0:
            return res.stdout.strip()
    return (state.get("branch_heads") or {}).get(head, "0" * 40)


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
        if (
            same(pr.get("repo"), slug)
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
            "headRefOid": head_sha(state, slug, head),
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
        out.append(project(pr, flag(argv, "--json")))
    print(json.dumps(out[:limit]))
    return 0


def pr_view(state: dict, argv: list[str]) -> int:
    if fail(state, "view") == "error":
        return error()
    target = argv[2] if len(argv) > 2 else ""
    for pr in state["prs"]:
        if same(pr["url"], target) or str(pr["number"]) == target:
            print(json.dumps(project(pr, flag(argv, "--json"))))
            return 0
    print("no pull requests found", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    with open(LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _LOCK_FD.append(lock)
        state = load()
        state.setdefault("calls", []).append(argv)
        state.setdefault("prs", [])
        save(state)
        cmd = argv[:2]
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

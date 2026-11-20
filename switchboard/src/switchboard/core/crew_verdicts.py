"""088 T9: approving a platform PR's verdict from the Crew desk (spec §6).

- `verdict_classes(repo_path)`: `.github/verdict-classes.json` as
  `git show origin/staging:...` reads it (the table `check-verdict` uses, never
  the PR's own copy): class key -> the GitHub logins who may give it.
- `refresh_access(core, config, runner, platform)`: the refresh job stores
  the classes, your gh login (`gh api user`) and (088 R2) your name as crew
  spells it (the bridge's `whoami`: Slack auth.test through HANDLES) when
  your slice has a verdict ask, so the inbox read decides the button from
  stored state; a failed read keeps the last good one.
- `approve(...)`: re-reads the PR's head; if it moved since you looked it
  refuses, else `gh pr review N --approve --body "verdict: <class> (<Name>,
  in writing)"`, the name the refresh stored, never config.

gh runs with `gh_env`: `GH_CONFIG_DIR=crew_platform.gh_config_dir`, or none
(the daemon user's own login), never the agents' `settings.gh_config_dir`.
088 T10: `refresh_prs` stores, per verdict ask in your slice, the PR's title,
head sha and diff stat (`gh pr view --json`), for the desk's confirm dialog,
and (ask cards) its description, link, author and files, for the card;
`pr_details(core)` reads them back. A failed view keeps the last good one.

A verdict is approved only from the web, one PR at a time: there is no bulk
route and Telegram's card for one is a link."""

import json
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from switchboard.core.crew_platform import NeedItem
from switchboard.core.github import Runner, run_cmd

log = logging.getLogger(__name__)

CLASSES_REF = "origin/staging:.github/verdict-classes.json"
ACCESS_KV = "crew_platform.verdict_access"
MOVED = "The PR changed since you looked."
TIMEOUT_S = 30.0
# crew.py's `verdict_subject`: `[NEW-1 ]#7 at abc1234 money-path`
_SUBJECT = re.compile(r"#(?P<pr>\d+) at (?P<sha>[0-9a-f]{4,40}) (?P<cls>\S+)$")


class ApproveResult(BaseModel):
    ok: bool
    reason: str | None = None
    title: str | None = None
    head: str | None = None


def _key(cls: str) -> str:
    return cls.strip().replace(" ", "-").casefold()


def parse_classes(text: str) -> dict[str, list[str]]:
    """The file's `classes` as {key: people}. Raises ValueError on any other shape."""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("classes"), list):
        raise ValueError("verdict-classes.json has no `classes` list")
    out: dict[str, list[str]] = {}
    for c in data["classes"]:
        key, people = c.get("key"), c.get("people")
        if not isinstance(key, str) or not isinstance(people, list):
            raise ValueError(f"verdict-classes.json: a class without key/people: {c}")
        out[key] = [str(p) for p in people]
    return out


async def verdict_classes(
    repo_path: Path, *, runner: Runner = run_cmd
) -> dict[str, list[str]]:
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    res = await runner(
        ["git", "-C", str(repo_path), "show", CLASSES_REF], env, TIMEOUT_S
    )
    if res.code != 0:
        raise ValueError(f"git show {CLASSES_REF}: {res.err.strip()[:200]}")
    return parse_classes(res.out)


def can_approve(classes: Mapping[str, list[str]], cls: str, login: str | None) -> bool:
    if not login:
        return False
    people = next((p for k, p in classes.items() if _key(k) == _key(cls)), [])
    return login.casefold() in {p.casefold() for p in people}


def verdict_of(item: NeedItem) -> tuple[int, str, str] | None:
    """(pr, sha, class) of a verdict ask (a T2 item with a `pr`), else None."""
    if item.kind != "T2" or item.pr is None or not item.subject:
        return None
    m = _SUBJECT.search(" ".join(item.subject.split()))
    return (int(m["pr"]), m["sha"], m["cls"]) if m else None


def gh_env(cp: Any) -> dict[str, str]:
    """PATH and HOME, plus `crew_platform.gh_config_dir` when set; no token
    variable, and never the agents' `gh_config_dir`."""
    env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
    env.setdefault("PATH", os.defpath)
    env["GH_PROMPT_DISABLED"] = "1"
    if cp.gh_config_dir is not None:
        env["GH_CONFIG_DIR"] = str(cp.gh_config_dir)
    return env


def _gh(config: Any) -> str:
    return str(config.settings.gh_cli or "gh")


async def gh_login(gh: str, env: Mapping[str, str], runner: Runner) -> str:
    res = await runner([gh, "api", "user", "--jq", ".login"], env, TIMEOUT_S)
    login = res.out.strip()
    if res.code != 0 or not login:
        raise ValueError(f"gh api user: {res.err.strip()[:200] or 'no login'}")
    return login


def save_access(
    core: Any, classes: dict[str, list[str]], login: str, person: str | None = None
) -> None:
    doc = {"classes": classes, "login": login, "person": person}  # 088 R2
    with core.tx():
        core.set_kv_tx(ACCESS_KV, json.dumps(doc))


def access(core: Any) -> tuple[dict[str, list[str]], str | None]:
    """The stored (classes, login); ({}, None) before the first good read."""
    raw = core.get_kv(ACCESS_KV)
    if not raw:
        return {}, None
    data = json.loads(raw)
    return data.get("classes") or {}, data.get("login")


# 088 R2
def name(core: Any) -> str | None:
    """Your name as crew spells it (whoami), stored by the refresh; None
    before the first good read."""
    raw = core.get_kv(ACCESS_KV)
    return (json.loads(raw).get("person") or None) if raw else None


async def _whoami(platform: Any) -> str | None:
    if platform is None or not hasattr(platform, "whoami"):
        return None
    try:
        me = await platform.whoami()
    except Exception as exc:  # crew down, no token: the last good name stays
        log.warning("whoami not read: %s", getattr(exc, "reason", exc))
        return None
    return me.person


# end 088 R2


def wants_access(items: list[NeedItem], person: str) -> bool:
    return any(
        i.person.casefold() == person.casefold() and verdict_of(i) for i in items
    )


async def refresh_access(
    core: Any, config: Any, runner: Runner, platform: Any = None
) -> bool:
    """Read and store the classes, your login and your name; False (last
    kept) on failure. A failed whoami keeps the last good name."""
    cp = config.settings.crew_platform
    repo = next((r for r in config.repos if r.alias == cp.repo), None)
    if repo is None:
        return False
    try:
        classes = await verdict_classes(Path(repo.path), runner=runner)
        login = await gh_login(_gh(config), gh_env(cp), runner)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("verdict access not read: %s", exc)
        return False
    person = await _whoami(platform) or name(core)  # 088 R2
    save_access(core, classes, login, person)
    return True


async def approve(
    repo: str,
    pr: int,
    cls: str,
    seen_sha: str,
    *,
    gh_env: Mapping[str, str],
    runner: Runner = run_cmd,
    gh: str = "gh",
    person: str,  # 088 R2: whoami's name, as `name(core)` stores it
) -> ApproveResult:
    view = await runner(
        [gh, "pr", "view", str(pr), "--repo", repo, "--json", "headRefOid,title"],
        gh_env, TIMEOUT_S,
    )  # fmt: skip
    if view.code != 0:
        return ApproveResult(ok=False, reason=f"gh pr view: {view.err.strip()[:200]}")
    try:
        data = json.loads(view.out)
        head, title = str(data["headRefOid"]), data.get("title")
    except (ValueError, KeyError, TypeError):
        return ApproveResult(ok=False, reason="gh pr view: unreadable answer")
    if not head.lower().startswith(seen_sha.lower()):
        return ApproveResult(ok=False, reason=MOVED, title=title, head=head)
    body = f"verdict: {cls} ({person}, in writing)"  # 088 R2
    review = await runner(
        [gh, "pr", "review", str(pr), "--repo", repo, "--approve", "--body", body],
        gh_env, TIMEOUT_S,
    )  # fmt: skip
    if review.code != 0:
        return ApproveResult(
            ok=False, reason=f"gh pr review: {review.err.strip()[:200]}",
            title=title, head=head,
        )  # fmt: skip
    return ApproveResult(ok=True, title=title, head=head)


# 088 T10: the PR details the confirm dialog shows, stored by the refresh job
PRS_KV = "crew_platform.verdict_prs"
# ask cards: body, url, author and files are what the card shows of the PR
PR_FIELDS = "title,headRefOid,additions,deletions,changedFiles,body,url,author,files"
BODY_MAX = 6000  # the description's characters kept
FILES_MAX = 30  # the files kept (`changed_files` is the true count)


class VerdictFile(BaseModel):
    path: str
    additions: int | None = None
    deletions: int | None = None


class VerdictPr(BaseModel):
    title: str | None = None
    head_sha: str | None = None
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    # ask cards
    body: str | None = None
    url: str | None = None
    author: str | None = None
    files: list[VerdictFile] = []


def _files(raw: Any) -> list[VerdictFile]:
    """gh's `files`, the first FILES_MAX with a path; any other entry is left out."""
    out: list[VerdictFile] = []
    for f in raw if isinstance(raw, list) else []:
        if isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"]:
            out.append(
                VerdictFile(
                    path=f["path"],
                    additions=f.get("additions")
                    if isinstance(f.get("additions"), int)
                    else None,
                    deletions=f.get("deletions")
                    if isinstance(f.get("deletions"), int)
                    else None,
                )
            )
        if len(out) == FILES_MAX:
            break
    return out


# end ask cards


def pr_details(core: Any) -> dict[int, VerdictPr]:
    """The stored details by PR number; {} before the first good read."""
    raw = core.get_kv(PRS_KV)
    if not raw:
        return {}
    return {int(k): VerdictPr.model_validate(v) for k, v in json.loads(raw).items()}


async def refresh_prs(
    core: Any, config: Any, items: list[NeedItem], runner: Runner
) -> None:
    """`gh pr view` each verdict ask's PR in your slice and store the details;
    PRs no longer asked are dropped, a failed view keeps the last good one."""
    cp = config.settings.crew_platform
    repo = next((r for r in config.repos if r.alias == cp.repo), None)
    if repo is None or not repo.github:
        return
    person = (cp.person or "").casefold()
    wanted = sorted(
        {v[0] for i in items if i.person.casefold() == person and (v := verdict_of(i))}
    )
    old = pr_details(core)
    out: dict[int, VerdictPr] = {}
    for pr in wanted:
        res = await runner(
            [_gh(config), "pr", "view", str(pr), "--repo", repo.github,
             "--json", PR_FIELDS],
            gh_env(cp), TIMEOUT_S,
        )  # fmt: skip
        try:
            if res.code != 0:
                raise ValueError(res.err.strip()[:200])
            data = json.loads(res.out)
            # ask cards: a null body, a deleted author or no files read as none
            body, author = data.get("body"), data.get("author")
            url, has_body = data.get("url"), isinstance(body, str) and body.strip()
            out[pr] = VerdictPr(
                title=data.get("title"), head_sha=data.get("headRefOid"),
                additions=data.get("additions"), deletions=data.get("deletions"),
                changed_files=data.get("changedFiles"),
                body=body[:BODY_MAX] if has_body else None,
                url=url if isinstance(url, str) else None,
                author=author.get("login") if isinstance(author, dict) else None,
                files=_files(data.get("files")),
            )  # fmt: skip
        except (ValueError, TypeError, AttributeError) as exc:
            log.warning("verdict PR #%s not read: %s", pr, exc)
            if pr in old:
                out[pr] = old[pr]
    with core.tx():
        core.set_kv_tx(
            PRS_KV, json.dumps({str(k): v.model_dump() for k, v in out.items()})
        )


# end 088 T10

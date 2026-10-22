"""Harvest eval tasks from a repo's merged PRs (P3 Task 2, Decisions E8, E9).

`harvest` lists merged PRs through the evals gh allowlist (`gh_allow`) and
makes candidates under `<set>/candidates/<id>/`, plus `harvest-report.md`
(and `.json`). Nothing enters `<set>/tasks/` until the operator runs
`switchboard eval accept <id>...` (`accept`).

A delivery candidate:
- `start_sha` is the merge commit's first parent;
- the hidden tests are the test files the PR added or changed (a `tests/`
  directory anywhere in the path, `*_test.*`, `*.test.*`, `test_*.py`), at
  their merge-commit content, stored under `accept/<repo path>`: the overlay
  is written over the checkout at those same paths before scoring;
- `accept.commands` is the repo's `eval_harvest.setup` (if any) and its
  `test_runner` over exactly the runnable hidden files (`test_*.py`,
  `*_test.*`, `*.test.*`; conftest and fixtures ride in the overlay only).
P3 Task 4 (R12): `merge_sha` is recorded, and the merge commit's root
dependency files (lockfiles, `requirements*.txt`, and the `pyproject.toml`
a lockfile needs) are stored under `reference_deps/`, outside `accept/`,
for the scorer's warm step; with them a `pyproject.toml` or `setup.cfg` whose
declared dependencies the PR changed. A PR whose dependency set the warm
cannot install (no `eval_harvest.setup`, and not a uv.lock set) is rejected
with `unsupported_deps` (R17).
It is kept only when, in the offline validation sandbox, the tests fail at
`start_sha` + overlay and pass at the merge commit, three runs each.
Otherwise it is rejected with `no_tests`, `passes_at_start`,
`fails_at_merge`, `offline_install_failed`, `flaky` (runs disagree) or
`unsupported_deps`.

A review candidate (a PR with at least one human review comment):
`pr.head_sha` is the commit of the first human review; the reference is the
human comments up to the moment the head moved (thread roots only; bots,
empty bodies and the PR author's own comments dropped, ruling R7).

Each comment's outcome comes from `git diff -U0 head..final -- <path>`,
`final` being the merge's second parent (the PR's last head): `fixed` when
that diff touches lines within 3 of the comment, `dismissed` when it does
not, `unknown` without a path and line. Limits of the method:
- outcomes are all `unknown` when that diff would count main's changes as
  review fixes: a merge with one parent (squash or rebase merge, so no PR
  head to diff against), a head that is not an ancestor of `final`, or a
  merge of main into the branch after the review (`rev-list --merges
  head..final` non-empty);
- a fix made in another file than the comment's reads as `dismissed`;
- a comment on the old (LEFT) side is diffed as if its line were a head line;
- thread resolution is not readable over the REST read layer, so unused.

The brief (title and body) is untrusted PR text: HTML comments are removed,
closing words are broken (`Fixes #3` -> `Fixes ref #3`), it is cut to 4,000
characters and stored inside a `brief_untrusted` data fence.

`--limit` caps how many merged PRs gh lists (newest first); `--since` is
applied after that, to the listed ones.

Reads only: `git` reads of the repo (`archive`, `diff`, `cat-file`,
`rev-parse`, `merge-base`; the checkout and its index are never touched),
gh reads, and sandboxed test runs in scratch dirs under the eval dir.
"""

import asyncio
import configparser
import io
import json
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from switchboard.config import Config, RepoConfig
from switchboard.core.github import Runner, github_auth, run_cmd
from switchboard.evals import gh_allow, taskset
from switchboard.evals.taskset import (  # P3 Task 4
    PY_MANIFESTS,
    REFERENCE_DEPS,
    reference_dep_names,
)
from switchboard.prwatch.gh_reads import GhItem, RateLimited, ReadError
from switchboard.workflow import validation
from switchboard.workflow.prompting import fence

Kind = Literal["delivery", "review"]
KINDS: tuple[Kind, ...] = ("delivery", "review")
BRIEF_MAX = 4000
BRIEF_LABEL = "brief_untrusted"
RUNS = 3  # runs per commit; any disagreement is `flaky`
REGION = 3  # lines around a review comment that count as "touched"
REFERENCE_FILE = "reference.json"
REPORT_MD = "harvest-report.md"
REPORT_JSON = "harvest-report.json"

_CLOSING = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(:?)(\s+)"
    r"(?=#\d|[\w.-]+/[\w.-]+#\d|https?://)",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")
_SINCE = re.compile(r"^([1-9][0-9]{0,4})d$")
_RUNNABLE = (
    re.compile(r"^test_.+\.py$"),
    re.compile(r"^.+_test\.[^.]+$"),
    re.compile(r"^.+\.test\.[^.]+$"),
)


class HarvestError(Exception):
    """The harvest cannot run at all (config, gh, sandbox); one line."""


class AcceptError(Exception):
    """A candidate cannot be accepted into the set."""


@dataclass(frozen=True)
class Row:
    pr: int
    kind: Kind
    result: str  # "kept" | "rejected: <reason>"
    title: str
    id: str | None = None


@dataclass
class HarvestReport:
    repo: str
    candidates_dir: Path
    rows: list[Row] = field(default_factory=list)

    @property
    def kept(self) -> list[Row]:
        return [r for r in self.rows if r.result == "kept"]


# --- pure helpers ------------------------------------------------------------


def parse_since(text: str) -> timedelta:
    """`180d` -> 180 days."""
    m = _SINCE.match(text.strip())
    if not m:
        raise ValueError("--since must be a number of days, like 180d")
    return timedelta(days=int(m.group(1)))


def clean_brief(title: str, body: str) -> str:
    """The PR title and body as eval brief text: HTML comments removed,
    closing words broken, at most BRIEF_MAX characters (unfenced)."""
    text = f"{title.strip()}\n\n{body.strip()}".strip()
    text = _COMMENT.sub("", text.replace("\r\n", "\n"))
    text = _CLOSING.sub(r"\1\2\3ref ", text)
    return text[:BRIEF_MAX]


def fenced_brief(title: str, body: str) -> str:
    return fence(BRIEF_LABEL, clean_brief(title, body))


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    return "tests" in p.parts[:-1] or is_runnable_test(path)


def is_runnable_test(path: str) -> bool:
    return any(r.match(PurePosixPath(path).name) for r in _RUNNABLE)


def task_id(alias: str, number: int, kind: Kind) -> str:
    base = re.sub(r"[^a-z0-9._-]+", "-", alias.lower()).strip("-._") or "repo"
    return f"{base}-pr{number}" + ("-review" if kind == "review" else "")


def _touched(diff: str, line: int) -> bool:
    lo, hi = line - REGION, line + REGION
    for text in diff.splitlines():
        m = _HUNK.match(text)
        if not m:
            continue
        start, count = int(m.group(1)), int(m.group(2) or "1")
        end = start + max(count, 1) - 1
        if start <= hi and end >= lo:
            return True
    return False


# --- git reads ---------------------------------------------------------------


class _Git:
    """Read-only git calls against the repo checkout."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def _run(self, *args: str, text: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True,
            text=text,
            check=False,
            timeout=120,
        )

    def out(self, *args: str) -> str:
        res = self._run(*args)
        if res.returncode != 0:
            raise HarvestError(f"git {args[0]} failed in {self.repo}")
        return res.stdout

    def has_commit(self, sha: str) -> bool:
        return self._run("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def parents(self, sha: str) -> list[str]:
        return self.out("rev-list", "--parents", "-n", "1", sha).split()[1:]

    def changed_files(self, a: str, b: str) -> list[tuple[str, str, str]]:
        """(status, new mode, path) for each file a..b added or modified."""
        raw = self.out("diff", "--raw", "--no-renames", "-z", a, b)
        parts = raw.split("\0")
        out = []
        for meta, path in zip(parts[0::2], parts[1::2], strict=False):
            if not meta.startswith(":"):
                continue
            fields = meta[1:].split()
            out.append((fields[4], fields[1], path))
        return out

    def blob(self, sha: str, path: str) -> bytes:
        res = self._run("cat-file", "blob", f"{sha}:{path}", text=False)
        if res.returncode != 0:
            raise HarvestError(f"git cannot read {path} at {sha[:12]}")
        return res.stdout

    def extract(self, sha: str, dest: Path) -> None:
        res = self._run("archive", "--format=tar", sha, text=False)
        if res.returncode != 0:
            raise HarvestError(f"git archive {sha[:12]} failed")
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(res.stdout)) as tar:
            tar.extractall(dest, filter="data")

    # P3 Task 4
    def root_files(self, sha: str) -> list[str]:
        """The names of the regular files at the root of `sha`'s tree."""
        out = []
        for entry in self.out("ls-tree", "-z", sha).split("\0"):
            meta, _, name = entry.partition("\t")
            if name and meta.split()[:2] in (["100644", "blob"], ["100755", "blob"]):
                out.append(name)
        return out

    def text_at(self, sha: str, path: str) -> str | None:
        res = self._run("cat-file", "blob", f"{sha}:{path}")
        return res.stdout if res.returncode == 0 else None

    # end P3 Task 4

    def is_ancestor(self, a: str, b: str) -> bool:
        return self._run("merge-base", "--is-ancestor", a, b).returncode == 0

    def merge_base(self, a: str, b: str) -> str | None:
        res = self._run("merge-base", a, b)
        return res.stdout.strip() if res.returncode == 0 else None

    def diff_u0(self, a: str, b: str, path: str) -> str:
        return self.out("diff", "-U0", "--no-renames", a, b, "--", path)


# --- delivery ----------------------------------------------------------------


@dataclass(frozen=True)
class _Delivery:
    start_sha: str
    overlay: dict[str, bytes]
    commands: list[list[str]]  # setup..., then the test runner


def _spec(name: str, argv: list[str], timeout: int) -> validation.CommandSpec:
    return validation.CommandSpec(name, tuple(argv), ".", timeout, True, False)


async def _passes(
    runner: Any, checkout: Path, argv: list[str], timeout: int, log: Path
) -> bool:
    try:
        launch = runner.launch(checkout, _spec("hidden-tests", argv, timeout))
        ran = await validation.execute(launch, timeout, log)
    except validation.SandboxRefusal as exc:
        raise HarvestError(f"the validation sandbox refused: {exc}") from exc
    except OSError as exc:
        raise HarvestError(f"a sandboxed command could not start: {exc}") from exc
    return ran.exit_code == 0


async def _side(
    git: _Git,
    runner: Any,
    sha: str,
    d: _Delivery,
    scratch: Path,
    timeout: int,
    *,
    overlay: bool,
) -> str | bool:
    """Run setup and RUNS test runs at `sha` (+ the overlay): True (all pass),
    False (all fail), or a rejection reason."""
    checkout = scratch / ("start" if overlay else "merge")
    git.extract(sha, checkout)
    if overlay:
        for rel, data in d.overlay.items():
            target = checkout / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            target.write_bytes(data)
    logs = scratch / "logs"
    *setup, tests = d.commands
    for i, argv in enumerate(setup):
        if not await _passes(runner, checkout, argv, timeout, logs / f"setup-{i}.log"):
            return "offline_install_failed"
    results = {
        await _passes(runner, checkout, tests, timeout, logs / f"run-{n}.log")
        for n in range(RUNS)
    }
    return "flaky" if len(results) > 1 else results.pop()


async def _delivery(
    git: _Git, repo: RepoConfig, runner: Any, pr: gh_allow.MergedPr, scratch: Path
) -> _Delivery | str:
    parents = git.parents(pr.merge_sha)
    if not parents:
        return "no_parent"
    start = parents[0]
    overlay = {}
    for status, mode, path in git.changed_files(start, pr.merge_sha):
        if status in ("A", "M") and mode.startswith("100") and is_test_path(path):
            overlay[path] = git.blob(pr.merge_sha, path)
    runnable = sorted(p for p in overlay if is_runnable_test(p))
    if not runnable:
        return "no_tests"
    eh = repo.eval_harvest
    assert eh is not None
    d = _Delivery(start, overlay, [*eh.setup, [*eh.test_runner, *runnable]])
    at_start = await _side(
        git, runner, start, d, scratch, eh.timeout_seconds, overlay=True
    )
    if isinstance(at_start, str):
        return at_start
    if at_start:
        return "passes_at_start"
    at_merge = await _side(
        git, runner, pr.merge_sha, d, scratch, eh.timeout_seconds, overlay=False
    )
    if isinstance(at_merge, str):
        return at_merge
    return d if at_merge else "fails_at_merge"


# --- review ------------------------------------------------------------------


def _human(item: GhItem) -> bool:
    return (
        not item.author.endswith("[bot]")
        and bool(item.body.strip())
        and item.in_reply_to is None
    )


def _outcome_base(
    git: _Git, head: str, merge_sha: str, pr_head_oid: str = ""
) -> str | None:
    """The PR's last head when head..final shows only the PR's own later
    commits, else None (every outcome is then `unknown`). A merge commit's
    second parent is that head; a squash merge has one parent, so the PR's
    `headRefOid` is used when it is already in the local repo (R26: never
    fetched here)."""
    parents = git.parents(merge_sha)
    if len(parents) >= 2:
        final = parents[1]
    elif len(parents) == 1 and pr_head_oid and git.has_commit(pr_head_oid):
        final = pr_head_oid
    else:
        return None
    if not git.is_ancestor(head, final):
        return None
    if git.out("rev-list", "--merges", f"{head}..{final}").strip():
        return None
    return final


def review_reference(
    items: list[GhItem],
    git: _Git,
    merge_sha: str,
    pr_author: str = "",
    pr_head_oid: str = "",
) -> tuple[str, list[dict[str, Any]]] | str:
    """(head at the first human review, the normalized reference comments),
    or a rejection reason."""
    ordered = sorted(items, key=lambda i: (i.created_at, i.gh_id))
    first = next(
        (
            i
            for i in ordered
            if i.kind in ("review", "review_comment") and i.commit_id and _human(i)
        ),
        None,
    )
    if first is None or first.commit_id is None:
        return "no_review_comments"
    head = first.commit_id
    moved = next(
        (
            i.created_at
            for i in ordered
            if i.kind in ("review", "review_comment")
            and i.commit_id
            and i.commit_id != head
        ),
        None,
    )
    if not git.has_commit(head):
        return "head_not_local"
    final = _outcome_base(git, head, merge_sha, pr_head_oid)
    comments = []
    for i in ordered:
        if not _human(i) or (moved is not None and i.created_at >= moved):
            continue
        if pr_author and i.author == pr_author:
            continue
        if i.kind != "issue_comment" and i.commit_id != head:
            continue
        outcome = "unknown"
        if final is not None and i.kind == "review_comment" and i.path and i.line:
            touched = _touched(git.diff_u0(head, final, i.path), i.line)
            outcome = "fixed" if touched else "dismissed"
        comments.append(
            {
                "id": f"{i.kind}-{i.gh_id}",
                "path": i.path,
                "line": i.line,
                "body": i.body,
                "author": i.author,
                "outcome": outcome,
            }
        )
    if not comments:
        return "no_review_comments"
    return head, comments


# --- writing -----------------------------------------------------------------


# P3 Task 4 (R12, R17)
UV_SET = frozenset({"uv.lock", "pyproject.toml"})


def _declared_py_deps(text: str | None, name: str) -> Any:
    """The dependencies a pyproject.toml or setup.cfg declares (None when
    absent or unreadable), comparable between two commits."""
    if text is None:
        return None
    try:
        if name == "pyproject.toml":
            data = tomllib.loads(text)
            project = data.get("project", {})
            return {
                "dependencies": project.get("dependencies"),
                "optional": project.get("optional-dependencies"),
                "groups": data.get("dependency-groups"),
                "poetry": data.get("tool", {}).get("poetry", {}).get("dependencies"),
            }
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_string(text)
        return {
            "install_requires": cfg.get("options", "install_requires", fallback=None),
            "extras": dict(cfg["options.extras_require"])
            if cfg.has_section("options.extras_require")
            else None,
        }
    except (tomllib.TOMLDecodeError, configparser.Error, AttributeError):
        return text  # unreadable: any change counts


def _reference_deps(
    git: _Git, repo: RepoConfig, merge_sha: str
) -> dict[str, bytes] | str:
    """The merge commit's dependency files for `reference_deps/` (its
    lockfiles and requirements files, the manifests those lockfiles need,
    and a pyproject.toml or setup.cfg whose declared dependencies the PR
    changed), or `unsupported_deps` when the warm cannot install them: with
    no `eval_harvest.setup`, the warm is `uv sync --frozen`, so only a
    uv.lock (and its pyproject.toml) is installable."""
    names = git.root_files(merge_sha)
    keep = set(reference_dep_names(names))
    parents = git.parents(merge_sha)
    for m in PY_MANIFESTS:
        if m in names and m not in keep and parents:
            before = _declared_py_deps(git.text_at(parents[0], m), m)
            after = _declared_py_deps(git.text_at(merge_sha, m), m)
            if before != after:
                keep.add(m)
    eh = repo.eval_harvest
    uv_only = keep <= UV_SET and "uv.lock" in keep
    if keep and not (eh and eh.setup) and not uv_only:
        return "unsupported_deps"
    return {n: git.blob(merge_sha, n) for n in sorted(keep)}


# end P3 Task 4


def _visible_validation(repo: RepoConfig) -> list[str]:
    if repo.validation and repo.validation.commands:
        return [shlex.join(c.run) for c in repo.validation.commands]
    assert repo.eval_harvest is not None
    return [shlex.join(repo.eval_harvest.test_runner)]


def _difficulty(pr: gh_allow.MergedPr) -> str:
    n = sum(1 for f in pr.files if not is_test_path(f))
    return "S" if n <= 2 else "M" if n <= 6 else "L"


def _base_task(
    tid: str, kind: Kind, alias: str, repo: RepoConfig, pr: gh_allow.MergedPr
) -> dict[str, Any]:
    return {
        "id": tid,
        "kind": kind,
        "repo": alias,
        "start_sha": "",
        "split": "dev",
        "difficulty": _difficulty(pr),
        "source": f"github:{repo.github}#{pr.number} (harvested)",
        "brief": fenced_brief(pr.title, pr.body),
        "validation": {"commands": _visible_validation(repo)},
    }


def _write(d: Path, task: dict[str, Any], files: dict[str, bytes]) -> None:
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for rel, data in files.items():
        target = d / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (d / "task.yaml").write_text(yaml.safe_dump(task, sort_keys=False))


def _write_report(report: HarvestReport) -> None:
    lines = [
        f"# Harvest report: {report.repo}",
        "",
        "Candidates wait under `candidates/` until `switchboard eval accept "
        "<id>...`. Read each brief for leaks before accepting.",
        "",
        "- The PR body is taken as it is now, not as it was at the first "
        "review: read each review candidate's brief for edits made after "
        'review ("Addressed review: ...") and cut them before accepting.',
        "- Review outcomes come from the PR's own later commits near each "
        "comment: a fix in another file reads as `dismissed`, a comment on "
        "the old (LEFT) side is diffed as a head line, and every outcome is "
        "`unknown` for a squash or rebase merge or when main was merged into "
        "the branch.",
        "- `--limit` caps the PRs listed (newest first); `--since` is applied "
        "after it.",
        "",
        "| PR | kind | result | candidate | title |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in report.rows:
        title = " ".join(r.title.split()).replace("|", "\\|")[:80]
        lines.append(f"| #{r.pr} | {r.kind} | {r.result} | {r.id or ''} | {title} |")
    d = report.candidates_dir
    (d / REPORT_MD).write_text("\n".join(lines) + "\n")
    rows = [
        {"pr": r.pr, "kind": r.kind, "result": r.result, "id": r.id}
        for r in report.rows
    ]
    (d / REPORT_JSON).write_text(
        json.dumps({"repo": report.repo, "rows": rows}, indent=2) + "\n"
    )


# --- harvest -----------------------------------------------------------------


def _since(merged_at: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(merged_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def _candidate(
    task: dict[str, Any],
    kind: Kind,
    pr: gh_allow.MergedPr,
    git: _Git,
    repo: RepoConfig,
    runner: Any,
    auth: Any,
    gh_runner: Runner,
    scratch_root: Path,
) -> tuple[dict[str, Any], dict[str, bytes]] | str:
    """(task.yaml, files) of one candidate, or a rejection reason."""
    if kind == "delivery":
        # P3 Task 4 (R12, R17): the reference dependency set, checked first
        deps = _reference_deps(git, repo, pr.merge_sha)
        if isinstance(deps, str):
            return deps
        # end P3 Task 4
        with tempfile.TemporaryDirectory(dir=scratch_root) as tmp:
            got = await _delivery(git, repo, runner, pr, Path(tmp))
        if isinstance(got, str):
            return got
        hidden = sorted(p for p in got.overlay if is_runnable_test(p))
        task["start_sha"] = got.start_sha
        task["accept"] = {
            "commands": [shlex.join(c) for c in got.commands],
            "done": "the PR's own tests pass: " + ", ".join(hidden),
        }
        # P3 Task 4 (R12): the reference solution and its dependency files
        task["merge_sha"] = pr.merge_sha
        files = {f"accept/{p}": b for p, b in got.overlay.items()}
        files.update({f"{REFERENCE_DEPS}/{n}": b for n, b in deps.items()})
        return task, files
        # end P3 Task 4
    try:
        items = await gh_allow.pr_items(auth, repo.github, pr.number, runner=gh_runner)
    except ReadError as exc:
        return f"gh_{exc.kind}"
    ref = review_reference(items, git, pr.merge_sha, pr.author, pr.head_oid)
    if isinstance(ref, str):
        return ref
    head, comments = ref
    first_parent = git.parents(pr.merge_sha)[0]
    task["start_sha"] = git.merge_base(head, first_parent) or first_parent
    task["pr"] = {
        "slug": repo.github,
        "number": pr.number,
        "head_sha": head,
        "reference_file": REFERENCE_FILE,
    }
    body = json.dumps({"comments": comments}, indent=2) + "\n"
    return task, {REFERENCE_FILE: body.encode()}


async def harvest(
    config: Config,
    repo_alias: str,
    *,
    set_path: Path,
    eval_dir: Path,
    since: timedelta = timedelta(days=180),
    limit: int = 60,
    kinds: tuple[Kind, ...] = KINDS,
    now: datetime | None = None,
    gh_runner: Runner = run_cmd,
    check_runner: Any = None,
) -> HarvestReport:
    """Make candidates from `repo_alias`'s merged PRs (see the module doc)."""
    repo = next((r for r in config.repos if r.alias == repo_alias), None)
    if repo is None:
        raise HarvestError(f"repo {repo_alias!r} is not registered")
    if not repo.github:
        raise HarvestError(f"repo {repo_alias!r} has no `github: owner/name`")
    if repo.eval_harvest is None:
        raise HarvestError(
            f"repo {repo_alias!r} has no `eval_harvest` in repos.yaml (its "
            "test runner also gives a review task's visible validation)"
        )
    auth = github_auth(config)
    if auth is None:
        raise HarvestError("gh_config_dir is not set: GitHub reads are off")
    # fullaccess: no repo on purpose: harvested checks keep the sandbox
    runner = check_runner or validation.runner_for(config)
    git = _Git(repo.path)
    now = now or datetime.now(UTC)
    try:
        prs = await gh_allow.merged_prs(auth, repo.github, limit, runner=gh_runner)
    except ReadError as exc:
        raise HarvestError(f"gh could not list merged PRs: {exc}") from exc
    except RateLimited as exc:
        raise HarvestError(str(exc)) from exc
    cands = Path(set_path) / "candidates"
    cands.mkdir(parents=True, exist_ok=True)
    report = HarvestReport(repo_alias, cands)
    in_set = {p.name for p in (Path(set_path) / "tasks").glob("*")}
    scratch_root = eval_dir / "harvest-scratch"
    scratch_root.mkdir(parents=True, exist_ok=True)
    try:
        for pr in prs:
            at = _since(pr.merged_at)
            if at is None or at < now - since:
                continue
            for kind in kinds:
                tid = task_id(repo_alias, pr.number, kind)
                if tid in in_set:
                    got: tuple[dict[str, Any], dict[str, bytes]] | str = (
                        "already_in_set"
                    )
                elif not git.has_commit(pr.merge_sha):
                    got = "merge_not_local"
                else:
                    task = _base_task(tid, kind, repo_alias, repo, pr)
                    got = await _candidate(
                        task, kind, pr, git, repo, runner, auth, gh_runner, scratch_root
                    )
                if isinstance(got, str):
                    report.rows.append(
                        Row(pr.number, kind, f"rejected: {got}", pr.title)
                    )
                    continue
                _write(cands / tid, *got)
                report.rows.append(Row(pr.number, kind, "kept", pr.title, tid))
    finally:
        # a partial harvest still leaves its report and no scratch
        shutil.rmtree(scratch_root, ignore_errors=True)
        _write_report(report)
    return report


def run_harvest(config: Config, repo_alias: str, **kw: Any) -> HarvestReport:
    return asyncio.run(harvest(config, repo_alias, **kw))


# --- accept ------------------------------------------------------------------


def accept(set_path: Path, ids: list[str]) -> list[str]:
    """Move each candidate into `tasks/`. Every id is checked first (it
    exists, loads as a task, and is not already in the set); any problem
    refuses the whole call and moves nothing."""
    cands = Path(set_path) / "candidates"
    tasks = Path(set_path) / "tasks"
    problems = []
    for tid in ids:
        src = cands / tid
        if not taskset.TASK_ID.fullmatch(tid) or not src.is_dir():
            problems.append(f"{tid}: no such candidate")
            continue
        if (tasks / tid).exists():
            problems.append(f"{tid}: already in the set")
            continue
        try:
            raw = yaml.safe_load((src / "task.yaml").read_text())
            taskset.TaskSpec.model_validate(raw)
        except Exception as exc:  # one line per bad candidate
            problems.append(f"{tid}: task.yaml does not load: {exc}".splitlines()[0])
    if len(set(ids)) != len(ids):
        problems.append("an id is given twice")
    if problems:
        raise AcceptError("; ".join(problems))
    tasks.mkdir(parents=True, exist_ok=True)
    for tid in ids:
        (cands / tid).rename(tasks / tid)
    return list(ids)

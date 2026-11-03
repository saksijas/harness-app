"""054 Task 4: versioned operating rules, "protocol N" (spec 2026-11-03-054 §3).

`docs/protocol/protocol.yaml` (in a repo's checkout) holds the pack's
`version` and its rule files (persona prompt seeds, review checklists, Core
defaults), each with the 008 eval set that judges a change to it.

`review_proposals` is the `protocol_proposals` job's body. For each repo with
a `github:` slug and each open PR with crew's `crew:proposal` label (crew
v1.2 labels every rule proposal; the branch name is not used), once per PR
head:
1. label it `protocol`;
2. match its changed files to the manifest;
3. no rule file (or no manifest): one comment saying so, no eval;
4. else run each matched eval set through the eval runner and comment the
   result. A pending result (no account, no set configured) is commented
   once and tried again on later passes.
Switchboard never merges, approves or closes the PR; the operator merges.
Rows: `protocol_reviews` (migration 37).

`CliEvalRunner` is the daemon's runner: `switchboard eval run --split dev`
on the PR head, in a detached worktree with the head's package first on
`PYTHONPATH`, capped at `crew.protocol_eval_max_usd`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

import yaml

from switchboard.core.service import Core

log = logging.getLogger(__name__)

MANIFEST = "docs/protocol/protocol.yaml"
CLIENT = "switchboard"  # crew's client name for Switchboard's rule files
PROPOSAL_LABEL = "crew:proposal"  # crew v1.2: on every rule-proposal PR
LABEL = "protocol"
LABEL_COLOR = "5319e7"
LABEL_TEXT = "crew rule proposal: judged by Switchboard's evals"
LIST_LIMIT = 50
EVAL_TIMEOUT_S = 6 * 3600
FINISHED = re.compile(r"finished (\S+): (\d+)/(\d+) counted attempts passed")
NEVER_MERGES = "Switchboard never merges this PR: you decide."

State = Literal["passed", "failed", "pending", "error"]


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class RuleFile:
    path: str
    kind: str
    eval_set: str


@dataclass(frozen=True)
class Manifest:
    version: int
    rules: tuple[RuleFile, ...]

    def match(self, files: list[str]) -> list[RuleFile]:
        changed = set(files)
        return [r for r in self.rules if r.path in changed]


def parse(text: str) -> Manifest:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestError(f"not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError("the manifest must be a mapping")
    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ManifestError("version must be a whole number, 1 or more")
    rules: list[RuleFile] = []
    for item in raw.get("rules") or []:
        if not isinstance(item, dict):
            raise ManifestError("each rule must be a mapping")
        path, kind, eval_set = item.get("path"), item.get("kind"), item.get("eval_set")
        if not isinstance(eval_set, str) or not eval_set.strip():
            raise ManifestError(f"rule {path!r} has no eval_set")
        p = PurePosixPath(str(path or ""))
        if not path or p.is_absolute() or ".." in p.parts:
            raise ManifestError(f"rule path {path!r} must be relative, inside the repo")
        if any(r.path == str(p) for r in rules):
            raise ManifestError(f"rule {path!r} is listed twice")
        rules.append(RuleFile(str(p), str(kind or ""), eval_set.strip()))
    return Manifest(version, tuple(rules))


def load(path: Path) -> Manifest:
    return parse(path.read_text())


# --- the eval runner ------------------------------------------------------------


@dataclass(frozen=True)
class EvalOutcome:
    state: State
    summary: str


class EvalRunner(Protocol):
    async def run(self, *, eval_set: str, repo: Any, head_sha: str) -> EvalOutcome: ...


Run = Callable[[list[str], dict[str, str], str, float], Awaitable[tuple[int, str]]]


async def _subprocess(
    argv: list[str], env: dict[str, str], cwd: str, timeout: float
) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timed out"
    return proc.returncode or 0, out.decode(errors="replace")[-20_000:]


class CliEvalRunner:
    """`switchboard eval run` on the PR head (spec §3, D13)."""

    def __init__(
        self, config: Any, *, run: Run | None = None, config_dir: Path | None = None
    ) -> None:
        from switchboard.config import default_config_dir

        self.config = config
        self._run = run or _subprocess
        self.config_dir = config_dir or default_config_dir()

    def _pending(self, eval_set: str) -> str | None:
        c = self.config.settings.crew
        if not c.protocol_eval:
            return "eval pending: evals off (crew.protocol_eval: false)"
        if not any(a.provider == "claude" for a in self.config.accounts):
            return "eval pending: no account"
        if eval_set not in c.protocol_eval_sets:
            return (
                f"eval pending: no eval set {eval_set!r} configured "
                "(crew.protocol_eval_sets)"
            )
        if self.config_dir is None:
            return "eval pending: no config directory ($SWITCHBOARD_CONFIG)"
        return None

    async def run(self, *, eval_set: str, repo: Any, head_sha: str) -> EvalOutcome:
        why = self._pending(eval_set)
        if why is not None:
            return EvalOutcome("pending", why)
        c = self.config.settings.crew
        wt = Path(self.config.settings.worktree_root) / "protocol-evals" / head_sha[:12]
        git = ["git", "-C", str(repo.path)]
        env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        code, out = await self._run(
            [*git, "fetch", "-q", "origin", head_sha], env, "/", 300
        )
        if code != 0:
            return EvalOutcome(
                "error", f"could not fetch {head_sha[:12]}: {out[-200:]}"
            )
        code, out = await self._run(
            [*git, "worktree", "add", "--detach", str(wt), head_sha], env, "/", 300
        )
        if code != 0:
            return EvalOutcome(
                "error", f"could not check out the PR head: {out[-200:]}"
            )
        try:
            argv = [
                sys.executable, "-c",
                "import sys; from switchboard.cli import main; sys.exit(main())",
                "eval", "run", "--set", str(c.protocol_eval_sets[eval_set]),
                "--split", "dev", "--yes", "--max-usd", f"{c.protocol_eval_max_usd:g}",
                "--config", str(self.config_dir),
            ]  # fmt: skip
            run_env = env | {"PYTHONPATH": str(wt / "switchboard" / "src")}
            code, out = await self._run(argv, run_env, str(wt), EVAL_TIMEOUT_S)
        finally:
            await self._run(
                [*git, "worktree", "remove", "--force", str(wt)], env, "/", 300
            )
        m = FINISHED.search(out)
        if code != 0 or m is None:
            tail = out.strip().splitlines()[-1:] or [""]
            return EvalOutcome(
                "error", f"eval run failed (exit {code}): {tail[0][:200]}"
            )
        run_id, k, n = m.group(1), int(m.group(2)), int(m.group(3))
        state: State = "passed" if n > 0 and k == n else "failed"
        return EvalOutcome(
            state, f"{state}: {k}/{n} counted attempts passed (run {run_id})"
        )


# --- the proposal watcher -------------------------------------------------------


def is_proposal(pr: dict) -> bool:
    """crew's label on the PR (gh's `labels: [{name}]`), whatever its branch."""
    return any(
        isinstance(lab, dict) and lab.get("name") == PROPOSAL_LABEL
        for lab in pr.get("labels") or []
    )


def rules_repo(config: Any) -> tuple[str, str] | None:
    """(slug, manifest path) for `crew rules register`: the first configured
    repo with a `github:` slug whose checkout has the manifest. crew keeps
    one rule repo per client, so later ones are not registered."""
    for repo in config.repos:
        if repo.github and (Path(repo.path) / MANIFEST).is_file():
            return repo.github, MANIFEST
    return None


def _row(core: Core, slug: str, number: int, sha: str) -> Any:
    return core.conn.execute(
        "SELECT * FROM protocol_reviews WHERE repo = ? AND number = ? AND head_sha = ?",
        (slug, number, sha),
    ).fetchone()


def _save(
    core: Core, row_id: int, state: str, result: dict, commented: str | None
) -> None:
    with core.tx():
        core.conn.execute(
            "UPDATE protocol_reviews SET state = ?, result_json = ?, commented = ?,"
            " updated_at = ? WHERE id = ?",
            (state, json.dumps(result), commented, core.now(), row_id),
        )


def comment_text(
    manifest: Manifest | None,
    sha: str,
    matched: list[RuleFile],
    results: dict[str, EvalOutcome],
) -> str:
    head = f"head `{sha[:12]}`"
    if manifest is None:
        return (
            f"**Switchboard protocol check** ({head})\n\nThis repo has no protocol "
            f"manifest (`{MANIFEST}`), so no eval ran.\n\n{NEVER_MERGES}"
        )
    title = f"**Switchboard protocol check** (protocol v{manifest.version}, {head})"
    if not matched:
        return (
            f"{title}\n\nThis proposal touches no protocol file, so no eval ran. The "
            f"rule files are listed in `{MANIFEST}`.\n\n{NEVER_MERGES}"
        )
    files = "\n".join(
        f"- `{r.path}` ({r.kind}): eval set `{r.eval_set}`" for r in matched
    )
    rows = "\n".join(
        f"| `{name}` | {o.summary} |" for name, o in sorted(results.items())
    )
    return (
        f"{title}\n\nRule files changed:\n{files}\n\n| Eval set | Result |\n|---|---|\n"
        f"{rows}\n\nA rule change also bumps `version` in `{MANIFEST}`. {NEVER_MERGES}"
    )


async def _judge(
    core: Core, repo: Any, manifest: Manifest | None, pr: dict, evals: EvalRunner
) -> tuple[str, dict[str, EvalOutcome], list[RuleFile]]:
    files = [str(f.get("path")) for f in pr.get("files") or [] if isinstance(f, dict)]
    matched = manifest.match(files) if manifest else []
    if not matched:
        return "no_rule", {}, matched
    results: dict[str, EvalOutcome] = {}
    for name in sorted({r.eval_set for r in matched}):
        try:
            results[name] = await evals.run(
                eval_set=name, repo=repo, head_sha=pr["headRefOid"]
            )
        except Exception as exc:
            log.exception("protocol eval %s failed", name)
            results[name] = EvalOutcome("error", f"error: {type(exc).__name__}: {exc}")
    states = {o.state for o in results.values()}
    state = (
        "pending" if "pending" in states else "error" if "error" in states else "done"
    )
    return state, results, matched


async def review_proposals(
    core: Core, config: Any, *, auth: Any, runner: Any, evals: EvalRunner
) -> list[str]:
    """One pass over every repo's open crew proposals. Returns the problems
    (a gh failure for a repo); never raises for one PR."""
    from switchboard.workflow import github_pr

    problems: list[str] = []
    for repo in config.repos:
        slug = repo.github
        if not slug:
            continue
        path = Path(repo.path) / MANIFEST
        try:
            manifest = load(path) if path.is_file() else None
        except (OSError, ManifestError) as exc:
            problems.append(f"{slug}: {MANIFEST} is invalid: {exc}")
            manifest = None

        async def gh(*args: str) -> Any:
            return await github_pr.gh_text(auth, list(args), runner=runner)

        try:
            out = await gh(
                "pr", "list", f"--repo={slug}", "--state=open", f"--limit={LIST_LIMIT}",
                f"--label={PROPOSAL_LABEL}",
                "--json=number,url,headRefName,headRefOid,files,labels",
            )  # fmt: skip
            prs = [p for p in json.loads(out or "[]") if isinstance(p, dict)]
        except Exception as exc:
            problems.append(f"{slug}: listing PRs failed: {exc}")
            continue
        labelled = False
        for pr in prs:
            if not is_proposal(pr):
                continue
            try:
                number, sha = int(pr["number"]), str(pr["headRefOid"])
                row = _row(core, slug, number, sha)
                if row is not None and row["state"] in ("done", "no_rule", "error"):
                    continue
                if row is None:
                    if not labelled:
                        await gh("label", "create", LABEL, f"--repo={slug}",
                                 f"--color={LABEL_COLOR}",
                                 f"--description={LABEL_TEXT}", "--force")  # fmt: skip
                        labelled = True
                    await gh("pr", "edit", str(number), f"--repo={slug}",
                             f"--add-label={LABEL}")  # fmt: skip
                    with core.tx():
                        core.conn.execute(
                            "INSERT INTO protocol_reviews(repo, number, head_sha, url,"
                            " state, created_at, updated_at) VALUES"
                            " (?,?,?,?,'labelled',?,?)",
                            (slug, number, sha, str(pr.get("url", "")), core.now(),
                             core.now()),
                        )  # fmt: skip
                        core._event("protocol", f"{slug}#{number}", "protocol.labelled",
                                    head_sha=sha)  # fmt: skip
                    row = _row(core, slug, number, sha)
                state, results, matched = await _judge(core, repo, manifest, pr, evals)
                result = {
                    k: {"state": o.state, "summary": o.summary}
                    for k, o in results.items()
                }
                commented = row["commented"]
                if commented != state:
                    body = comment_text(manifest, sha, matched, results)
                    await gh(
                        "pr", "comment", str(number), f"--repo={slug}", f"--body={body}"
                    )
                    commented = state
                _save(core, int(row["id"]), state, result, commented)
                core.record_event("protocol", f"{slug}#{number}", "protocol.judged",
                                  head_sha=sha, state=state)  # fmt: skip
            except Exception as exc:
                log.exception("protocol review of %s#%s failed", slug, pr.get("number"))
                problems.append(f"{slug}#{pr.get('number')}: {exc}")
    return problems

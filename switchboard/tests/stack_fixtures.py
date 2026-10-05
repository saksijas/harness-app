"""M4b Task 5: a local git stack for unit tests (no network, no gh).

Three repositories under tmp_path:
- `src`: the PR author's clone, where the stack is built;
- `bare`: "GitHub", holding `refs/heads/*` and `refs/pull/<n>/head`;
- `repo`: the daemon's clone (`Stack.repo`, a RepoConfig), which only ever
  fetches into `refs/switchboard/stack/<snapshot>/...` (what Task 4's
  `fetch_stack` does, done here with plain git so Task 5 does not need it).

The stack: `main` (init, base) ← `stack-a` (#11) ← `stack-b` (#12) ←
`stack-c` (#13, which adds `.claude/settings.json`). Commit dates are fixed,
so SHAs are stable for a given git version. Reused by Tasks 6, 10 and 11.
"""

import os
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

from switchboard.config import RepoConfig
from switchboard.workflow.stack.types import PrMeta

SLUG = "octo/app"
SNAP_ID = "ss_test1"
PRS = {11: "stack-a", 12: "stack-b", 13: "stack-c"}
BASES = {11: "main", 12: "stack-a", 13: "stack-b"}

_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def git(*args: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env or _ENV,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def pull_ref(snap_id: str, number: int) -> str:
    # Task 4's github_read.pull_ref (duplicated here, not in the module).
    return f"refs/switchboard/stack/{snap_id}/pull/{number}"


def base_ref_name(snap_id: str, position: int) -> str:
    # Task 4's github_read.base_ref_name.
    return f"refs/switchboard/stack/{snap_id}/base/{position}"


@dataclass
class Stack:
    src: Path
    bare: Path
    repo: RepoConfig
    snap_id: str = SNAP_ID
    slug: str = SLUG
    branches: dict[int, str] = field(default_factory=lambda: dict(PRS))
    bases: dict[int, str] = field(default_factory=lambda: dict(BASES))
    _clock: int = 1_700_000_000

    # --- building -----------------------------------------------------------

    def _env(self) -> dict[str, str]:
        self._clock += 60
        date = f"@{self._clock} +0000"
        return {**_ENV, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}

    def commit(
        self,
        branch: str,
        files: dict[str, str],
        msg: str,
        *,
        links: dict[str, str] | None = None,
    ) -> str:
        """Commit `files` (path -> text) and `links` (path -> symlink target)
        on `branch` in src and return the new head."""
        if git("symbolic-ref", "--short", "HEAD", cwd=self.src) != branch:
            git("checkout", "-q", branch, cwd=self.src)
        for name, text in files.items():
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            (self.src / name).write_text(text)
        for name, target in (links or {}).items():
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, self.src / name)
        git("add", "-A", cwd=self.src)
        git("commit", "-q", "-m", msg, cwd=self.src, env=self._env())
        return self.sha(branch)

    def branch(self, name: str, start: str) -> None:
        """Point `name` at `start` (created or moved)."""
        if git("symbolic-ref", "--short", "HEAD", cwd=self.src) == name:
            git("reset", "-q", "--hard", start, cwd=self.src)
        else:
            git("branch", "-f", name, start, cwd=self.src)

    def amend(self, branch: str) -> str:
        """Rewrite `branch`'s tip (new SHA) without restacking anything."""
        if git("symbolic-ref", "--short", "HEAD", cwd=self.src) != branch:
            git("checkout", "-q", branch, cwd=self.src)
        git(
            "commit", "-q", "--amend", "--allow-empty", "-m", "amended",
            cwd=self.src, env=self._env(),
        )  # fmt: skip
        self.push()
        return self.sha(branch)

    def sha(self, rev: str) -> str:
        return git("rev-parse", "--verify", f"{rev}^{{commit}}", cwd=self.src)

    def push(self) -> None:
        """Mirror src to "GitHub": branches, and refs/pull/<n>/head."""
        specs = ["+refs/heads/*:refs/heads/*"]
        specs += [
            f"+refs/heads/{b}:refs/pull/{n}/head" for n, b in self.branches.items()
        ]
        git("push", "-q", str(self.bare), *specs, cwd=self.src)

    # --- what Core sees -----------------------------------------------------

    def metas(self, **over: dict) -> list[PrMeta]:
        """`gh pr view` for each PR, bottom first; `over={11: {...}}`-style
        overrides via keyword `pr11={...}`."""
        out = []
        for n, branch in self.branches.items():
            m = PrMeta(
                number=n,
                url=f"https://github.com/{self.slug}/pull/{n}",
                title=f"PR {n}",
                author="octocat",
                state="OPEN",
                is_draft=False,
                is_cross_repo=False,
                base_ref=self.bases[n],
                head_ref=branch,
                head_sha=self.sha(branch),
                body="",
            )
            out.append(replace(m, **over.get(f"pr{n}", {})))
        return out

    def fetch(
        self, metas: list[PrMeta] | None = None, snap_id: str | None = None
    ) -> tuple[dict[int, str], list[str]]:
        """Fetch every PR's pull head and base branch into the daemon repo's
        snapshot refs (as Task 4 does) and return (heads by PR number, base
        tips by position), read back from those refs."""
        metas = metas if metas is not None else self.metas()
        ss = snap_id or self.snap_id
        specs: list[str] = []
        for pos, m in enumerate(metas, 1):
            specs.append(f"+refs/pull/{m.number}/head:{pull_ref(ss, m.number)}")
            specs.append(f"+refs/heads/{m.base_ref}:{base_ref_name(ss, pos)}")
        git("fetch", "-q", "--no-tags", str(self.bare), *specs, cwd=self.repo.path)
        heads = {m.number: self._ref(pull_ref(ss, m.number)) for m in metas}
        tips = [self._ref(base_ref_name(ss, p)) for p in range(1, len(metas) + 1)]
        return heads, tips

    def trusted(self, snap_id: str | None = None, branch: str = "main") -> str:
        """M4b final fix C1: fetch the default branch into the snapshot's
        `trusted` ref (as Task 4's fetch_stack does) and return its tip."""
        ref = f"refs/switchboard/stack/{snap_id or self.snap_id}/trusted"
        spec = f"+refs/heads/{branch}:{ref}"
        git("fetch", "-q", "--no-tags", str(self.bare), spec, cwd=self.repo.path)
        return self._ref(ref)

    def _ref(self, ref: str) -> str:
        # The ref's value only: peeling (`^{commit}`) would parse the object,
        # which newer git hash-checks; the planted-object tests need the name.
        return git("rev-parse", "--verify", ref, cwd=self.repo.path)


def build_stack(tmp_path: Path, *, main_moves_after_a: bool = False) -> Stack:
    src, bare, daemon = tmp_path / "src", tmp_path / "github.git", tmp_path / "repo"
    src.mkdir()
    git("init", "-q", "-b", "main", cwd=src)
    git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    st = Stack(src=src, bare=bare, repo=RepoConfig(alias="app", path=daemon))
    st.commit("main", {"app.py": "print('app')\n"}, "main: base")
    st.branch("stack-a", "main")
    st.commit("stack-a", {"api.py": "def api():\n    return 1\n"}, "a: add api")
    if main_moves_after_a:
        st.commit("main", {"later.py": "x = 1\n"}, "main: later")
    st.branch("stack-b", "stack-a")
    st.commit("stack-b", {"lock.py": "LOCK = 1\n"}, "b: add lock")
    st.branch("stack-c", "stack-b")
    st.commit(
        "stack-c",
        {".claude/settings.json": "{}\n", "c.py": "c = 3"},  # no trailing newline
        "c: settings",
    )
    st.push()
    git("clone", "-q", str(bare), str(daemon), cwd=tmp_path)
    return st

"""The test suite never inherits its runner's git pin (t_20436f1534d6).

A build run's environment carries Switchboard's git pin
(`worktrees.build_git_env`: GIT_DIR, GIT_COMMON_DIR, GIT_WORK_TREE and the
GIT_CONFIG_COUNT/KEY_n/VALUE_n pairs). An agent that runs `uv run pytest`
without `testsel touched` (which scrubs them) handed the pin to every test:
a test's `git init`/`git config`/`git commit` in its `tmp_path` then wrote
the shared repository's `.git` (core.worktree, core.bare, remotes, branches,
commits on the agent's branch, a worktree registration). tests/conftest.py
now drops those variables when it is imported, as CI never sets them.

A throwaway "shared" repo with a `wt` worktree on `sb/t1` and the real pin
for it. The control runs the git sequence with that pin and no conftest (the
hazard: the shared copy changes); the guarded run is pytest in a subprocess
with the real tests/conftest.py loaded, whose inner test runs the same
sequence (the shared repo stays byte-identical).

Failure modes written down before the code:
1. a test's `git init`/`config`/`commit` in `tmp_path` still writes the
   runner's repo: config keys, refs, a worktree registration or objects;
2. the scrub misses a variable: GIT_INDEX_FILE, GIT_OBJECT_DIRECTORY,
   GIT_ALTERNATE_OBJECT_DIRECTORIES, GIT_NAMESPACE, GIT_CONFIG_PARAMETERS,
   or a GIT_CONFIG_KEY_n while COUNT goes (git would fail every call);
3. the scrub runs too late: after a test module is imported or after a
   session fixture ran git;
4. the scrub removes what a test sets on purpose with monkeypatch.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from switchboard.core import worktrees
from switchboard.devtools import testsel
from tests.e2e.m4_harness import ARTIFACTS, Clock, git

ARTIFACT = "git_env_leak"
MACOS_ONLY = re.compile(r"\s*(ignorecase|precomposeunicode) = ")
SWITCHBOARD = Path(__file__).resolve().parents[2]
# Every other variable a runner could name a repository or inject config
# with; the pin itself only sets some of them.
EXTRA = {
    "GIT_INDEX_FILE": "{admin}/index",
    "GIT_OBJECT_DIRECTORY": "{common}/objects",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES": "{common}/objects",
    "GIT_NAMESPACE": "leak",
    "GIT_CONFIG_PARAMETERS": "'user.name'='Leaked'",
}
IDENTITY = {
    "GIT_AUTHOR_NAME": "Inner",
    "GIT_AUTHOR_EMAIL": "inner@example.com",
    "GIT_COMMITTER_NAME": "Inner",
    "GIT_COMMITTER_EMAIL": "inner@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
SEQUENCE = (
    ("init", "-q"),
    ("config", "user.name", "x"),
    ("commit", "-q", "--allow-empty", "-m", "init"),
)
INNER = """
import os
import subprocess
from pathlib import Path

from switchboard.devtools import testsel

SEQUENCE = {sequence!r}


def test_git_in_tmp_path_stays_there(tmp_path):
    left = sorted(
        k for k in os.environ
        if k in testsel.INHERITED_GIT_VARS
        or k.startswith(testsel.INHERITED_GIT_PREFIXES)
    )
    assert left == [], left
    for args in SEQUENCE:
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    def out(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True,
            text=True,
        ).stdout.strip()
    assert Path(out("rev-parse", "--show-toplevel")).resolve() == tmp_path.resolve()
    assert out("rev-list", "--count", "HEAD") == "1"
    assert out("config", "user.name") == "x"
"""


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**env, **IDENTITY}


def make_shared(root: Path) -> tuple[Path, Path]:
    """A shared repo with one commit and a `wt` worktree on sb/t1."""
    shared, wt = root / "shared", root / "wt"
    shared.mkdir(parents=True)
    clock = Clock()
    git("init", "-q", "-b", "main", cwd=shared)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=shared, clock=clock)
    git("worktree", "add", "-q", "-b", "sb/t1", str(wt), cwd=shared)
    return shared, wt


def pin_for(shared: Path, wt: Path) -> dict[str, str]:
    """The real build-run pin, plus every other repository variable."""
    pin = worktrees.build_git_env(shared / ".git", wt)
    assert {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"} <= set(pin), pin
    where = {"admin": pin["GIT_DIR"], "common": pin["GIT_COMMON_DIR"]}
    return {**pin, **{k: v.format(**where) for k, v in EXTRA.items()}}


def snapshot(shared: Path, root: Path) -> dict:
    """The shared repo's config, refs, worktrees and sb/t1's length, every
    path written as `<tmp>` and the keys only macOS's `git init` writes
    left out (the artifact is the same on CI)."""

    def text(s: str) -> str:
        return s.replace(str(root.resolve()), "<tmp>").replace(str(root), "<tmp>")

    gd = shared / ".git"
    config = (gd / "config").read_text().splitlines(keepends=True)
    return {
        "config": text("".join(x for x in config if not MACOS_ONLY.match(x))),
        "refs": text(
            git("for-each-ref", "--format=%(refname) %(objectname)", cwd=shared)
        ),
        "worktrees": sorted(p.name for p in (gd / "worktrees").iterdir()),
        "sb/t1 commits": git("rev-list", "--count", "sb/t1", cwd=shared),
    }


def raw(shared: Path) -> dict[str, bytes | list[str]]:
    """The shared .git's config and refs as bytes, and every file under
    worktrees/ and refs/ by name."""
    gd = shared / ".git"
    packed = gd / "packed-refs"
    return {
        "config": (gd / "config").read_bytes(),
        "packed-refs": packed.read_bytes() if packed.exists() else b"",
        "files": sorted(
            str(p.relative_to(gd))
            for top in ("refs", "worktrees")
            for p in (gd / top).rglob("*")
        ),
        "loose refs": [
            p.read_bytes() for p in sorted((gd / "refs").rglob("*")) if p.is_file()
        ],
    }


def changed(before: dict, after: dict) -> list[str]:
    return sorted(k for k in before if before[k] != after[k])


def write_artifact(steps: list) -> None:
    path = ARTIFACTS / f"{ARTIFACT}.e2e.json"
    rendered = json.dumps(steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert rendered == path.read_text(), f"{ARTIFACT} differs from the artifact"


def test_git_env_leak(tmp_path) -> None:
    steps: list[dict] = []

    # 0. this suite itself runs scrubbed (the guard ran at conftest import)
    left = sorted(
        k for k in os.environ
        if k in testsel.INHERITED_GIT_VARS
        or k.startswith(testsel.INHERITED_GIT_PREFIXES)
    )  # fmt: skip
    assert left == [], left
    steps.append({
        "step": "0 the names the suite drops at import",
        "names": list(testsel.INHERITED_GIT_VARS),
        "prefixes": list(testsel.INHERITED_GIT_PREFIXES),
        "left in os.environ": left,
    })  # fmt: skip

    # 1. control: the pinned git sequence, no conftest, writes the shared copy
    root = tmp_path / "control"
    shared, wt = make_shared(root)
    before = snapshot(shared, root)
    fresh = root / "fresh"
    fresh.mkdir()
    env = {**clean_env(), **pin_for(shared, wt)}
    for args in SEQUENCE:
        subprocess.run(["git", *args], cwd=fresh, env=env, check=False,
                       capture_output=True)  # fmt: skip
    hit = changed(before, snapshot(shared, root))
    assert hit, "the pinned git sequence left the shared copy alone"
    assert "config" in hit, hit
    steps.append({
        "step": "1 control: the pinned git sequence without the conftest "
        "writes the shared repo",
        "before": before,
        "changed": bool(hit),
        "what": hit,
    })  # fmt: skip

    # 2. guarded: pytest with the real tests/conftest.py and the same pin
    root = tmp_path / "guarded"
    shared, wt = make_shared(root)
    before, raw_before = snapshot(shared, root), raw(shared)
    inner = root / "inner"
    inner.mkdir()
    (inner / "test_inner_leak.py").write_text(INNER.format(sequence=SEQUENCE))
    env = {**clean_env(), **pin_for(shared, wt)}
    env.pop("SWITCHBOARD_UPDATE_ARTIFACTS", None)
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            # the real conftest, loaded before anything is collected
            "-p", "tests.conftest",
            "-c", str(SWITCHBOARD / "pyproject.toml"),
            "--rootdir", str(SWITCHBOARD),
            "--basetemp", str(root / "basetemp"),
            str(inner / "test_inner_leak.py"),
        ],
        cwd=SWITCHBOARD,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )  # fmt: skip
    after = snapshot(shared, root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout, proc.stdout
    assert after == before, changed(before, after)
    assert raw(shared) == raw_before
    steps.append({
        "step": "2 guarded: pytest with tests/conftest.py and the pin; the "
        "inner test's git stays in its tmp_path",
        "before": before,
        "inner exit": proc.returncode,
        "changed": after != before,
    })  # fmt: skip

    # 3. what this runner's own env had, the conftest dropped (one list)
    from tests import conftest

    for name in conftest.SCRUBBED_AT_START:
        assert name in testsel.INHERITED_GIT_VARS or name.startswith(
            testsel.INHERITED_GIT_PREFIXES
        ), name
    write_artifact(steps)

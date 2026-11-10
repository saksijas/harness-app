"""The touched tier's selection (`switchboard.devtools.testsel`), end to end.

`test_selection_on_a_frozen_tree` builds a throwaway git tree in `tmp_path` (a
mini `switchboard/` project: src, tests, two helpers, a web-ui stub), then runs
`touched --dry-run` in-process for each named change set and writes what it
printed to tests/e2e/artifacts/touched_select.e2e.json (no times, no tmp
paths); set SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it after an intended
change.

The ways the selection can fail, one change set each, and the expected
selection (every src `.py` change also selects the smoke set, here
`tests/e2e/test_m4b_harness_smoke.py`, reason `smoke`):

1. `changed-test`: a changed test file is missed. `tests/test_clock.py`
   selects itself (`changed`) and `tests/test_core_pkg.py`, which imports it
   (`helper:tests/test_clock.py`).
2. `from-pkg-import-mod`: `from switchboard.core import store` is not seen as
   importing `switchboard.core.store`. `core/store.py` selects
   `tests/test_store.py` (`imports:switchboard.core.store`) and smoke.
3. `package-init`: a changed `__init__.py` selects only `import pkg` users.
   `core/__init__.py` selects `test_clock`, `test_store` and `test_core_pkg`
   (`imports:switchboard.core`) and smoke.
4. `helper-through-helper`: a changed helper misses the tests that import it
   through another helper. `tests/e2e/a_harness.py` selects
   `test_m4b_harness_smoke.py` (direct) and `test_b_world.py` (through
   `b_harness`), both `helper:tests/e2e/a_harness.py`, and the Playwright
   config `playwright.n1.config.ts` (its server imports `b_harness`).
5. `prompt-md` / `orphan-md`: a changed prompt `.md` selects nothing.
   `flow/prompts/plan-v1.md` selects `test_prompting.py` (it mentions
   `plan-v1`) and `test_engine.py` (`flow/engine.py` names `plan-v1`), both
   `package-data:plan-v1.md`. `flow/prompts/orphan-v1.md`, named nowhere,
   selects the importers of the containing package `switchboard.flow`:
   `test_b_world`, `test_engine`, `test_legacy`, `test_new_name`, `test_old`,
   `test_steps` and the smoke file (through `a_harness`).
6. `docs-only` / `docs-unmentioned`: a docs change selects more than its
   mentions. `README.md` selects only `tests/test_docs.py`
   (`mentions:README.md`); `docs/notes.md` selects no tests.
7. `escalation` / `nested-conftest`: an escalation file runs the touched
   tier anyway. `tests/conftest.py` (with a src change beside it) exits 3,
   prints `escalated: switchboard/tests/conftest.py: run `uv run sb-test
   full`` and selects nothing; so does a conftest in a subdirectory
   (`tests/fakes/conftest.py`).
8. `deleted`: a deleted source file crashes the map, or a deleted test file
   is selected. On a branch deleting `flow/legacy.py` and
   `tests/test_gone.py` (real git lookup), `test_legacy.py` is selected
   (`imports:switchboard.flow.legacy`) with smoke; `test_gone.py` is not.
9. `untracked`: an untracked new test file is missed. `tests/test_new.py`
   (never added) selects itself.
10. `rename`: a rename shows only one path. Committing `flow/old_name.py` ->
    `flow/new_name.py` selects `test_old.py`
    (`imports:switchboard.flow.old_name`), `test_new_name.py`
    (`imports:switchboard.flow.new_name`) and smoke.
11. `origin-main-fallback` / `no-base`: a detached HEAD without `main` fails.
    With only `origin/main` it selects the same as `rename`; with neither it
    exits 2 with `base not found: main, origin/main`.
12. `web-component` / `web-spec` / `web-server`: `web-ui/src/X.tsx` gives tsc
    and vitest and no Playwright; `web-ui/e2e/n1.spec.ts` and
    `tests/e2e/n1_server.py` give `playwright.n1.config.ts` (after one build)
    and no tsc/vitest.
13. `workflow-file`: `.github/workflows/ci.yml` selects `tests/test_ci.py`
    (`mentions:ci.yml`) and nothing else.

Found in review, beyond the plan's thirteen:

14. `fake-by-path`: a fake that tests start by path, never import, selects
    nothing. `tests/fakes/fake_tool.py`, named by `b_harness`, selects
    `test_b_world.py` (`mentions:fake_tool.py`) and, through the server's
    import of `b_harness`, `playwright.n1.config.ts`.
15. `dynamic-edge`: a module loaded by `importlib` misses its loader's
    importers. `workflow/intake.py`, which nothing imports, selects
    `test_runner.py` (`dynamic:switchboard.workflow.engine`) and smoke.
16. `cwd-relative`: `--changed tests/test_clock.py` typed in `switchboard/`
    selects the same as `changed-test`.

`test_a_real_run_on_the_frozen_tree` runs the tier for real on the same tree:
pytest gets only the selected files (and an environment without an inherited
GIT_DIR, which would point the tests' own git calls at another repository, or
a runner's injected GIT_CONFIG_* settings),
then ruff, then one summary line; a failing test gives pytest's exit code; a
web-ui change without node_modules exits 2 before anything runs; an
escalation exits 3 and runs nothing.

The other tests run on the real checkout: the CI shards cover every
collectable test file exactly once, real change sets reach the right tests,
and every dynamic import site in `src/` is named in `DYNAMIC_EDGES`.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from switchboard.devtools import testsel

PROJECT = Path(__file__).resolve().parents[2]  # switchboard/
ROOT = PROJECT.parent  # the git root
ARTIFACT = PROJECT / "tests" / "e2e" / "artifacts" / "touched_select.e2e.json"
SB = "switchboard"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

TREE: dict[str, str] = {
    "README.md": "# mini\n",
    "docs/notes.md": "notes\n",
    ".github/workflows/ci.yml": "name: ci\n",
    f"{SB}/pyproject.toml": "[project]\nname = 'mini'\n",
    f"{SB}/src/switchboard/__init__.py": "",
    f"{SB}/src/switchboard/core/__init__.py": (
        "from switchboard.core.clock import now\n\n__all__ = ['now']\n"
    ),
    f"{SB}/src/switchboard/core/clock.py": "def now():\n    return 0\n",
    f"{SB}/src/switchboard/core/store.py": "ROWS = []\n",
    f"{SB}/src/switchboard/core/beat.py": "def tick():\n    return 1\n",
    f"{SB}/src/switchboard/flow/__init__.py": "",
    f"{SB}/src/switchboard/flow/engine.py": 'FIRST_PROMPT = "plan-v1"\n',
    f"{SB}/src/switchboard/flow/steps.py": "STEPS = ()\n",
    f"{SB}/src/switchboard/flow/legacy.py": "OLD = 1\n",
    f"{SB}/src/switchboard/flow/old_name.py": "NAME = 'old'\n",
    f"{SB}/src/switchboard/flow/prompts/plan-v1.md": "Plan the task.\n",
    f"{SB}/src/switchboard/flow/prompts/orphan-v1.md": "Nobody names me.\n",
    # The real names of a DYNAMIC_EDGES entry: engine loads intake by name
    # (031 Task 14: its one dynamic load left).
    f"{SB}/src/switchboard/workflow/__init__.py": "",
    f"{SB}/src/switchboard/workflow/engine.py": (
        'RUNNER = "switchboard.workflow.intake:Run"\n'
    ),
    f"{SB}/src/switchboard/workflow/intake.py": "class Run:\n    pass\n",
    f"{SB}/tests/__init__.py": "",
    f"{SB}/tests/conftest.py": "",
    f"{SB}/tests/e2e/__init__.py": "",
    f"{SB}/tests/test_clock.py": (
        "import switchboard.core.clock\n\nFIXED = 0\n\n\n"
        "def test_now():\n    assert switchboard.core.clock.now() == FIXED\n"
    ),
    f"{SB}/tests/test_store.py": (
        "from switchboard.core import store\n\n\n"
        "def test_rows():\n    assert store.ROWS == []\n"
    ),
    f"{SB}/tests/test_core_pkg.py": (
        "from switchboard.core.beat import tick\nfrom tests.test_clock import FIXED\n"
        "\n\ndef test_tick():\n    assert tick() != FIXED\n"
    ),
    f"{SB}/tests/test_engine.py": (
        "from switchboard.flow.engine import FIRST_PROMPT\n\n\n"
        "def test_first():\n    assert FIRST_PROMPT\n"
    ),
    f"{SB}/tests/test_steps.py": (
        "from switchboard.flow import steps\n\n\n"
        "def test_steps():\n    assert steps.STEPS == ()\n"
    ),
    f"{SB}/tests/test_prompting.py": (
        'NAME = "plan-v1"\n\n\ndef test_name():\n    assert NAME\n'
    ),
    f"{SB}/tests/test_legacy.py": (
        "from switchboard.flow.legacy import OLD\n\n\ndef test_old():\n    assert OLD\n"
    ),
    f"{SB}/tests/test_gone.py": "def test_gone():\n    pass\n",
    f"{SB}/tests/test_new_name.py": (
        "from switchboard.flow.new_name import NAME\n\n\n"
        "def test_name():\n    assert NAME\n"
    ),
    f"{SB}/tests/test_runner.py": (
        "from switchboard.workflow.engine import RUNNER\n\n\n"
        "def test_runner():\n    assert RUNNER\n"
    ),
    f"{SB}/tests/fakes/conftest.py": "",
    f"{SB}/tests/fakes/fake_tool.py": "print('fake')\n",
    f"{SB}/tests/test_old.py": (
        "from switchboard.flow.old_name import NAME\n\n\n"
        "def test_name():\n    assert NAME\n"
    ),
    f"{SB}/tests/test_docs.py": (
        'DOC = "README.md"\n\n\ndef test_doc():\n    assert DOC\n'
    ),
    f"{SB}/tests/test_ci.py": (
        'WORKFLOW = ".github/workflows/ci.yml"\n\n\n'
        "def test_ci():\n    assert WORKFLOW\n"
    ),
    f"{SB}/tests/e2e/a_harness.py": (
        "from switchboard.flow import steps\n\nSTEPS = steps.STEPS\n"
    ),
    f"{SB}/tests/e2e/b_harness.py": (
        "from tests.e2e import a_harness\n\nA = a_harness\n"
        'FAKE = "tests/fakes/fake_tool.py"  # started by path\n'
    ),
    f"{SB}/tests/e2e/n1_server.py": (
        "from tests.e2e.b_harness import a_harness\n\nA = a_harness\n"
    ),
    f"{SB}/tests/e2e/test_b_world.py": (
        "from tests.e2e.b_harness import a_harness\n\n\n"
        "def test_world():\n    assert a_harness\n"
    ),
    f"{SB}/tests/e2e/test_m4b_harness_smoke.py": (
        "from tests.e2e import a_harness\n\n\ndef test_smoke():\n    assert a_harness\n"
    ),
    f"{SB}/web-ui/src/X.tsx": "export const X = 1;\n",
    f"{SB}/web-ui/e2e/n1.spec.ts": "// n1\n",
    f"{SB}/web-ui/playwright.n1.config.ts": (
        'export default { testDir: "e2e", testMatch: "n1.spec.ts",\n'
        "  webServer: { command: `uv run python -m tests.e2e.n1_server` } };\n"
    ),
}

# The change sets given with `--changed` on a clean `main` checkout.
CHANGED: dict[str, list[str]] = {
    "changed-test": [f"{SB}/tests/test_clock.py"],
    "from-pkg-import-mod": [f"{SB}/src/switchboard/core/store.py"],
    "package-init": [f"{SB}/src/switchboard/core/__init__.py"],
    "helper-through-helper": [f"{SB}/tests/e2e/a_harness.py"],
    "prompt-md": [f"{SB}/src/switchboard/flow/prompts/plan-v1.md"],
    "orphan-md": [f"{SB}/src/switchboard/flow/prompts/orphan-v1.md"],
    "docs-only": ["README.md"],
    "docs-unmentioned": ["docs/notes.md"],
    "escalation": [
        f"{SB}/tests/conftest.py",
        f"{SB}/src/switchboard/core/clock.py",
    ],
    "web-component": [f"{SB}/web-ui/src/X.tsx"],
    "web-spec": [f"{SB}/web-ui/e2e/n1.spec.ts"],
    "web-server": [f"{SB}/tests/e2e/n1_server.py"],
    "workflow-file": [".github/workflows/ci.yml"],
    "nested-conftest": [f"{SB}/tests/fakes/conftest.py"],
    "fake-by-path": [f"{SB}/tests/fakes/fake_tool.py"],
    "dynamic-edge": [f"{SB}/src/switchboard/workflow/intake.py"],
}


def git(cwd: Path, *args: str) -> str:
    # Never the checkout's repository: a worktree runner exports GIT_DIR and
    # GIT_WORK_TREE, which would beat `cwd`.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    out = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**env, **GIT_ENV},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, (args, out.stderr)
    return out.stdout.strip()


def build_tree(tree: Path) -> None:
    for rel, text in TREE.items():
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(tree, "init", "-q", "-b", "main")
    assert Path(git(tree, "rev-parse", "--show-toplevel")).resolve() == tree.resolve()
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "main")


def dry_run(tree: Path, *args: str) -> dict:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = testsel.main(["touched", "--dry-run", "--root", str(tree), *args])
    text = out.getvalue()
    assert str(tree) not in text, text
    return {"exit": code, "lines": text.splitlines()}


def selected(result: dict) -> set[str]:
    """The test files a dry run listed (`tests/x.py: reason, reason`)."""
    return {
        line.split(": ", 1)[0]
        for line in result["lines"]
        if line.startswith("tests/") and ": " in line
    }


def module_entry_works(root: Path, *changed: str) -> str:
    """The `python -m switchboard.devtools.testsel` entry, once, as a process."""
    out = subprocess.run(
        [
            *(sys.executable, "-m", "switchboard.devtools.testsel", "touched"),
            *("--dry-run", "--root", str(root), "--changed", *changed),
        ],
        cwd=PROJECT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout


def test_selection_on_a_frozen_tree(tmp_path: Path, monkeypatch) -> None:
    tree = tmp_path / "tree"
    build_tree(tree)
    results: dict[str, dict] = {}
    for name, changed in CHANGED.items():
        results[name] = dry_run(tree, "--changed", *changed)
    with monkeypatch.context() as m:
        m.chdir(tree / SB)
        results["cwd-relative"] = dry_run(tree, "--changed", "tests/test_clock.py")

    # 8: deletes on a branch, through the real git lookup.
    git(tree, "checkout", "-q", "-b", "deleted")
    git(tree, "rm", "-q", f"{SB}/src/switchboard/flow/legacy.py")
    git(tree, "rm", "-q", f"{SB}/tests/test_gone.py")
    git(tree, "commit", "-q", "-m", "delete")
    results["deleted"] = dry_run(tree)

    # 9: an untracked test file, never added.
    git(tree, "checkout", "-q", "main")
    git(tree, "checkout", "-q", "-b", "untracked")
    (tree / SB / "tests" / "test_new.py").write_text("def test_new():\n    pass\n")
    results["untracked"] = dry_run(tree)
    (tree / SB / "tests" / "test_new.py").unlink()

    # 10: a committed rename.
    git(tree, "checkout", "-q", "main")
    git(tree, "checkout", "-q", "-b", "rename")
    git(
        tree,
        "mv",
        f"{SB}/src/switchboard/flow/old_name.py",
        f"{SB}/src/switchboard/flow/new_name.py",
    )
    git(tree, "commit", "-q", "-m", "rename")
    results["rename"] = dry_run(tree)

    # 11: detached, no `main`: origin/main, then nothing.
    git(tree, "update-ref", "refs/remotes/origin/main", git(tree, "rev-parse", "main"))
    git(tree, "checkout", "-q", "--detach", "rename")
    git(tree, "branch", "-q", "-D", "main")
    results["origin-main-fallback"] = dry_run(tree)
    git(tree, "update-ref", "-d", "refs/remotes/origin/main")
    results["no-base"] = dry_run(tree)

    rendered = json.dumps(results, indent=2, sort_keys=True) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1" or not ARTIFACT.exists():
        ARTIFACT.write_text(rendered)

    # The docstring's expectations, checked directly as well as by the artifact.
    smoke = "tests/e2e/test_m4b_harness_smoke.py"
    assert selected(results["changed-test"]) == {
        "tests/test_clock.py",
        "tests/test_core_pkg.py",
    }
    assert selected(results["from-pkg-import-mod"]) == {"tests/test_store.py", smoke}
    assert selected(results["package-init"]) == {
        "tests/test_clock.py",
        "tests/test_store.py",
        "tests/test_core_pkg.py",
        smoke,
    }
    helper = results["helper-through-helper"]
    assert selected(helper) == {"tests/e2e/test_b_world.py", smoke}
    assert any("playwright.n1.config.ts" in line for line in helper["lines"])
    assert selected(results["prompt-md"]) == {
        "tests/test_prompting.py",
        "tests/test_engine.py",
    }
    assert selected(results["orphan-md"]) == {
        "tests/e2e/test_b_world.py",
        "tests/test_engine.py",
        "tests/test_legacy.py",
        "tests/test_new_name.py",
        "tests/test_old.py",
        "tests/test_steps.py",
        smoke,
    }
    assert selected(results["docs-only"]) == {"tests/test_docs.py"}
    assert selected(results["docs-unmentioned"]) == set()
    esc = results["escalation"]
    assert esc["exit"] == 3
    assert selected(esc) == set()
    assert (
        "escalated: switchboard/tests/conftest.py: run `uv run sb-test full`"
        in esc["lines"]
    )
    assert selected(results["deleted"]) == {"tests/test_legacy.py", smoke}
    assert selected(results["untracked"]) == {"tests/test_new.py"}
    assert selected(results["rename"]) == {
        "tests/test_old.py",
        "tests/test_new_name.py",
        smoke,
    }
    assert results["origin-main-fallback"] == results["rename"]
    assert results["no-base"]["exit"] == 2
    assert "base not found: main, origin/main" in results["no-base"]["lines"]
    assert "web: tsc, vitest" in results["web-component"]["lines"]
    for name in ("web-spec", "web-server"):
        assert "web: build, playwright.n1.config.ts" in results[name]["lines"], results[
            name
        ]
    assert selected(results["workflow-file"]) == {"tests/test_ci.py"}
    nested = results["nested-conftest"]
    assert nested["exit"] == 3 and selected(nested) == set()
    fake = results["fake-by-path"]
    assert selected(fake) == {"tests/e2e/test_b_world.py"}
    assert "web: build, playwright.n1.config.ts" in fake["lines"]
    assert selected(results["dynamic-edge"]) == {"tests/test_runner.py", smoke}
    assert any(
        "dynamic:switchboard.workflow.engine" in line
        for line in results["dynamic-edge"]["lines"]
    )
    assert results["cwd-relative"] == results["changed-test"]
    for name, result in results.items():
        if name not in ("escalation", "nested-conftest", "no-base"):
            assert result["exit"] == 0, (name, result)

    assert json.loads(ARTIFACT.read_text()) == json.loads(rendered), (
        "artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    )
    # Untracked/rename sets used the real git lookup; this one is by process.
    git(tree, "checkout", "-q", "-b", "main")
    out = module_entry_works(tree, f"{SB}/tests/test_clock.py")
    assert "tests/test_clock.py: changed" in out


def test_a_real_run_on_the_frozen_tree(tmp_path: Path, capfd, monkeypatch) -> None:
    tree = tmp_path / "tree"
    build_tree(tree)
    tests = tree / SB / "tests"
    (tests / "test_env.py").write_text(
        "import os\n\n\ndef test_no_inherited_repo():\n"
        '    assert "GIT_DIR" not in os.environ\n'
        '    assert "GIT_CONFIG_COUNT" not in os.environ\n'
        '    assert "GIT_CONFIG_KEY_0" not in os.environ\n'
    )
    (tests / "test_red.py").write_text("def test_red():\n    assert False\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere" / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "elsewhere"))
    # A runner's injected config (core.fsmonitor=false) defeats the tests that
    # plant a repository config on purpose.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")

    def run(*args: str) -> tuple[int, str]:
        code = testsel.main(["touched", "--root", str(tree), *args])
        out = capfd.readouterr()
        return code, out.out + out.err

    code, out = run("--changed", f"{SB}/tests/test_env.py", "--no-web")
    assert code == 0, out
    assert "1 passed" in out  # only the selected file ran
    assert "-m ruff check ." in out
    assert re.search(
        r"^touched: 1 files, pytest 0, ruff 0, web skipped, \d+s$", out, re.M
    ), out

    code, out = run("--changed", f"{SB}/tests/test_red.py", "--no-web")
    assert code == 1, out
    assert re.search(r"^touched: 1 files, pytest 1, ruff 0, web skipped, ", out, re.M)

    code, out = run("--changed", f"{SB}/web-ui/src/X.tsx")
    assert code == 2, out
    assert (
        "web-ui changed but node_modules is missing: run pnpm install or pass --no-web"
    ) in out
    assert "$ " not in out  # nothing ran

    code, out = run("--changed", f"{SB}/pyproject.toml", f"{SB}/tests/test_env.py")
    assert code == 3, out
    assert out.strip() == (f"escalated: {SB}/pyproject.toml: run `uv run sb-test full`")


def test_selection_on_the_checkout_is_sane() -> None:
    def files(*changed: str) -> set[str]:
        result = dry_run(ROOT, "--changed", *changed)
        assert result["exit"] == 0, result
        return selected(result)

    smoke = {
        f"tests/e2e/test_{name}_harness_smoke.py"
        for name in ("m4b", "m4r", "m4s", "m5")  # 031 Task 14: m4, m4l went
    }
    beat = files(
        f"{SB}/src/switchboard/core/heartbeat.py", f"{SB}/tests/test_heartbeat.py"
    )
    assert {"tests/test_heartbeat.py", *smoke} <= beat

    world = files(f"{SB}/tests/e2e/m4r_harness.py")
    assert "tests/e2e/test_m4r_harness_smoke.py" in world
    # These import m4r_harness only through another helper (compose_harness,
    # p2c_harness, p3_harness), never by name.
    through = {
        "tests/e2e/test_compose_admit.py",
        "tests/e2e/test_p2c_budget.py",
        "tests/e2e/test_p3_score.py",
    }
    for rel in through:
        assert "m4r_harness" not in (PROJECT / rel).read_text(), rel
    assert through <= world, through - world

    docs = files("README.md")
    assert {"tests/test_docs_m4r.py", "tests/test_docs_m5.py"} <= docs

    # 031 Task 14: build-v1.md went to docs/reference with Deliver
    prompt = files(f"{SB}/src/switchboard/workflow/prompts/followup-v1.md")
    assert "tests/test_prompting.py" in prompt

    out = module_entry_works(ROOT, f"{SB}/tests/test_heartbeat.py")
    assert "tests/test_heartbeat.py: changed" in out


def test_shards_cover_every_file_once() -> None:
    def shard(i: int) -> list[str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = testsel.main(
                ["shard", "--index", str(i), "--total", "8", "--root", str(ROOT)]
            )
        assert code == 0
        return out.getvalue().split()

    shards = [shard(i) for i in range(1, 9)]
    assert shards == [shard(i) for i in range(1, 9)]  # deterministic
    every = Counter(f for s in shards for f in s)
    assert all(n == 1 for n in every.values()), [f for f, n in every.items() if n > 1]
    on_disk = {
        p.relative_to(PROJECT).as_posix()
        for pattern in ("test_*.py", "*_test.py")
        for p in (PROJECT / "tests").rglob(pattern)
        if "__pycache__" not in p.parts
    }
    assert set(every) == on_disk
    assert all(shards), "an empty shard"

    bad = io.StringIO()
    with contextlib.redirect_stdout(bad), contextlib.redirect_stderr(bad):
        assert testsel.main(["shard", "--index", "9", "--total", "8"]) == 2

    out = subprocess.run(
        [
            *(sys.executable, "-m", "switchboard.devtools.testsel", "shard"),
            *("--index", "1", "--total", "8"),
        ],
        cwd=PROJECT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == shards[0]


def test_dynamic_import_sites_are_mapped() -> None:
    """Every `importlib.import_module` / `__import__` call in `src/`, and every
    `"switchboard.x.y:attr"` string (what such a call is given), sits in a file
    a DYNAMIC_EDGES entry names, with its modules among that entry's targets."""
    src = PROJECT / "src"
    calls: Counter[str] = Counter()
    named: dict[str, set[str]] = {}
    for path in sorted(src.rglob("*.py")):
        text = path.read_text()
        site = path.relative_to(src).as_posix()
        n = len(re.findall(r"importlib\.import_module\(|\b__import__\(", text))
        if n:
            calls[site] = n
        targets = {
            m.group(1) for m in re.finditer(r'"(switchboard(?:\.\w+)+):\w+"', text)
        }
        if targets:
            named[site] = targets
    edges = {edge.site: edge for edge in testsel.DYNAMIC_EDGES}
    assert len(edges) == len(testsel.DYNAMIC_EDGES), "one entry per site"
    assert calls == Counter(
        {e.site: e.calls for e in testsel.DYNAMIC_EDGES if e.calls}
    ), "an import_module call is missing from DYNAMIC_EDGES"
    assert set(named) <= set(edges), set(named) - set(edges)
    for site, targets in named.items():
        edge = edges[site]
        assert targets <= set(edge.targets) | {edge.source}, (site, targets)
    assert set(edges) <= set(calls) | set(named), "a stale DYNAMIC_EDGES entry"


# --- 035: the fan-out cap, `full` and the duration order --------------------------


def test_high_fanout_modules_select_their_key_suites(tmp_path: Path, monkeypatch):
    """A change to a shared module selected 270-340 files (every importer,
    through the world harnesses). A module named in KEY_SUITES selects its key
    suites (and smoke) instead; any other module with more than FANOUT_CAP
    importing tests selects only the tests importing it directly; both print
    a `capped:` note. Package data named in KEY_SUITES (the persona seed)
    selects its key suites too. Below the cap nothing changes."""
    tree = tmp_path / "tree"
    build_tree(tree)
    monkeypatch.setattr(testsel, "FANOUT_CAP", 2)
    monkeypatch.setattr(
        testsel,
        "KEY_SUITES",
        {
            "switchboard/core/clock.py": ("tests/test_clock.py",),
            "switchboard/flow/prompts/plan-v1.md": ("tests/test_prompt*.py",),
        },
    )
    smoke = "tests/e2e/test_m4b_harness_smoke.py"
    named = dry_run(tree, "--changed", f"{SB}/src/switchboard/core/clock.py")
    assert selected(named) == {"tests/test_clock.py", smoke}
    assert "tests/test_clock.py: key-suite:switchboard.core.clock" in named["lines"]
    assert any(
        line.startswith("capped: switchboard.core.clock (2 importing test files)")
        for line in named["lines"]
    ), named
    # flow/steps.py: test_steps directly, test_b_world and smoke through the
    # harnesses (3 > 2): only the direct importer, and smoke
    wide = dry_run(tree, "--changed", f"{SB}/src/switchboard/flow/steps.py")
    assert selected(wide) == {"tests/test_steps.py", smoke}
    assert "tests/test_steps.py: direct:switchboard.flow.steps" in wide["lines"]
    assert any(
        line.startswith("capped: switchboard.flow.steps") for line in wide["lines"]
    )
    data = dry_run(tree, "--changed", f"{SB}/src/switchboard/flow/prompts/plan-v1.md")
    assert selected(data) == {"tests/test_prompting.py"}
    narrow = dry_run(tree, "--changed", f"{SB}/src/switchboard/core/store.py")
    assert selected(narrow) == {"tests/test_store.py", smoke}
    assert not any(line.startswith("capped:") for line in narrow["lines"])


def test_key_suites_on_the_checkout() -> None:
    """Every KEY_SUITES entry names a real src file and globs that match real
    test files; a change to core/runs.py, core/service.py, config.py or the
    persona seed now selects at most 80 files (it was 270-340)."""
    for key, globs in testsel.KEY_SUITES.items():
        assert (PROJECT / "src" / key).exists(), key
        for pattern in globs:
            assert list(PROJECT.glob(pattern)), (key, pattern)
    for key in (
        "switchboard/core/runs.py",
        "switchboard/core/service.py",
        "switchboard/config.py",
        "switchboard/core/persona_seed.py",
        "switchboard/personas_seed.yaml",
    ):
        assert key in testsel.KEY_SUITES, key
        result = dry_run(ROOT, "--changed", f"{SB}/src/{key}")
        assert result["exit"] == 0, result
        assert 0 < len(selected(result)) <= 80, (key, len(selected(result)))
    runs = selected(dry_run(ROOT, "--changed", f"{SB}/src/switchboard/core/runs.py"))
    assert {"tests/test_runs.py", "tests/test_heartbeat.py"} <= runs


def test_durations_order_the_collection(tmp_path: Path) -> None:
    """`-p switchboard.devtools.testorder` runs the files with the longest
    recorded time first (tests/durations.json), keeping each file's own test
    order; a file with no record counts as the median."""
    tree = tmp_path / "tree"
    build_tree(tree)
    tests = tree / SB / "tests"
    (tests / "test_two.py").write_text(
        "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
    )
    (tests / "durations.json").write_text(
        json.dumps({"tests/test_two.py": 50.0, "tests/test_docs.py": 9.0,
                    "tests/test_ci.py": 0.1, "tests/test_prompting.py": 1.0})
    )  # fmt: skip

    def order(*plugin: str) -> list[str]:
        out = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q",
             "-p", "no:cacheprovider", *plugin,
             "tests/test_ci.py", "tests/test_two.py", "tests/test_docs.py",
             "tests/test_prompting.py", "tests/test_gone.py"],
            cwd=tree / SB, capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert out.returncode == 0, out.stdout + out.stderr
        return [line for line in out.stdout.splitlines() if "::" in line]

    assert order()[0].startswith("tests/test_ci.py")
    assert order("-p", "switchboard.devtools.testorder") == [
        "tests/test_two.py::test_a",
        "tests/test_two.py::test_b",
        "tests/test_docs.py::test_doc",
        "tests/test_gone.py::test_gone",  # no record: the median, 5.0
        "tests/test_prompting.py::test_name",
        "tests/test_ci.py::test_ci",
    ]


def test_full_runs_everything_in_parallel(tmp_path: Path, capfd) -> None:
    """`sb-test full` runs every test with xdist (`-n`, `--dist load`, two
    tests per hand-out, longest files first, a hang net), then ruff, and
    prints one summary line; `--record-durations` writes tests/durations.json
    from the run's junit (per-file seconds)."""
    tree = tmp_path / "tree"
    build_tree(tree)
    for rel in TREE:  # the tests importing the mini package (not importable)
        if rel.startswith(f"{SB}/tests/") and "switchboard." in TREE[rel]:
            (tree / rel).unlink()
    for rel in ("tests/e2e/test_b_world.py", "tests/e2e/test_m4b_harness_smoke.py"):
        (tree / SB / rel).unlink()
    code = testsel.main(
        ["full", "--root", str(tree), "--workers", "2", "--record-durations"]
    )
    out = capfd.readouterr()
    text = out.out + out.err
    assert code == 0, text
    assert re.search(
        r"-m pytest -q -p no:cacheprovider -n 2 --dist load --maxschedchunk 2 "
        r"-p switchboard\.devtools\.testorder --timeout \d+ --junitxml ",
        text,
    ), text
    assert "-m ruff check ." in text
    assert re.search(r"^full: pytest 0, ruff 0, workers 2, \d+s$", text, re.M), text
    recorded = json.loads((tree / SB / "tests" / "durations.json").read_text())
    assert {"tests/test_docs.py", "tests/test_ci.py"} <= set(recorded)
    assert all(isinstance(v, float) for v in recorded.values())

    (tree / SB / "tests" / "test_red.py").write_text("def test_red():\n    assert 0\n")
    code = testsel.main(["full", "--root", str(tree), "--workers", "2"])
    text = capfd.readouterr().out
    assert code == 1, text
    assert re.search(r"^full: pytest 1, ruff 0, workers 2, ", text, re.M), text

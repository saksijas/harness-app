"""The local test tiers (`uv run sb-test`), and the CI shard split.

`uv run sb-test touched` (also `python -m switchboard.devtools.testsel
touched`) picks the tests a branch affects, runs them, then ruff, then the web
checks the change needs. `uv run sb-test full` runs the whole suite in
parallel (035): pytest-xdist with one worker per core (`-n auto`), each worker
in its own world (tests/conftest.py: HOME, TMPDIR and the XDG dirs), the
longest files first (`switchboard.devtools.testorder`, tests/durations.json),
then ruff. CI (.github/workflows/ci.yml) is off; the full tier is the gate.
`full` runs under the repository's full-suite permit and reuses a pass of
the same clean tree (016 salvage: `full_permit`, `record_evidence`).

The changed set is the union of the branch's commits since its merge-base with
`--base` (default `main`, else `origin/main`; renames give both paths), the
unstaged and staged changes, and the untracked files. `--changed F...` replaces
it (paths from the git root, else from the current directory). The Python
project is `switchboard/`.

Rules, for a changed path (each selected test carries its reasons):

1. A test file (`tests/**/test_*.py`) selects itself (`changed`) unless it was
   deleted, and, like any module under `tests/`, the tests importing it.
2. Any other module under `tests/` (a helper) selects every test that imports
   it, directly or through other `tests/` modules (`helper:<path>`), and the
   tests naming its file, directly or through a helper naming it (a fake
   started by path, `mentions:<name>`).
3. A module under `src/switchboard/` selects the tests that import it (an
   import records every parent package too, so a package `__init__` reaches
   the importers of anything under it), the importers of the modules that load
   it dynamically (`DYNAMIC_EDGES`), and the world smoke set. A deleted module
   still selects its importers. The fan-out cap (035) applies first.
3a. The fan-out cap (035). A shared module reaches most of the suite through
   the world harnesses (core/runs.py 306 files, config.py 364), so its
   importers are not the touched tier. A module named in `KEY_SUITES` selects
   its key suites (`key-suite:<module>`) and the smoke set instead. Any other
   module with more than `FANOUT_CAP` importing tests selects only the tests
   importing it directly (`direct:<module>`) and the smoke set. Both print a
   `capped:` note; `sb-test full` runs the rest, at the gate. Name a module in
   `KEY_SUITES` when its direct importers are still too many (config.py: 136).
4. Package data under `src/switchboard/` (prompts, templates, JSON) selects the
   tests naming its basename or stem, and the importers of the src modules
   naming them (a one-word stem such as `base` only counts as the basename);
   when both find nothing, the importers of the containing package. Package
   data named in `KEY_SUITES` (the persona seed) selects its key suites.
5. Any other file (docs, workflows, golden files) selects the tests that name
   its basename (`mentions:<name>`), and nothing else; under `tests/`, also
   the users of a helper that names it.
6. `web-ui/` changes make the web plan: `src/`, `vite.config.ts`,
   `tsconfig.json` and other app files give tsc and vitest; a spec, its
   helpers, a Playwright config, or a `tests/` module its server imports give
   that config's Playwright run after one build. `web-ui/src/` alone never
   selects Playwright: CI (started by hand) runs it.
7. `ESCALATE` files (and any `tests/**/conftest.py`) run nothing: exit 3, run
   `uv run sb-test full`.

The touched tier runs pytest in parallel too once it has `PARALLEL_MIN` files
(fewer start faster in one process).

Exit codes: 0 passed, the first failing step's code, 2 for a usage or base
error, 3 when escalated.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

SB = "switchboard"  # the Python project, relative to the git root
SRC = f"{SB}/src/switchboard/"
TESTS = f"{SB}/tests/"
WEB = f"{SB}/web-ui/"

ESCALATE = frozenset(
    {
        f"{SB}/pyproject.toml",
        f"{SB}/uv.lock",
        f"{SB}/tests/conftest.py",
        f"{SB}/tests/e2e/conftest.py",
        f"{SB}/tests/__init__.py",
        f"{SB}/tests/e2e/__init__.py",
        f"{SB}/tests/e2e/m4_harness.py",
        f"{WEB}package.json",
        f"{WEB}pnpm-lock.yaml",
    }
)

SMOKE = tuple(
    f"tests/e2e/test_{name}_harness_smoke.py"
    # 031 Task 14: M4's and M4L's smokes drove Deliver and went with it
    for name in ("m4b", "m4r", "m4s", "m5")
    # end 031 Task 14
)

# 035: the fan-out cap (rule 3a). Keys are paths under src/ (as in
# DYNAMIC_EDGES); values are globs under switchboard/. Each module's own
# tests, its neighbours, and the tests that pin what it decides.
FANOUT_CAP = 60
KEY_SUITES: dict[str, tuple[str, ...]] = {
    "switchboard/core/runs.py": (
        "tests/test_runs*.py",
        "tests/test_run_*.py",
        "tests/test_recovery*.py",
        "tests/test_resume_stopped.py",
        "tests/test_restart_idle.py",
        "tests/test_retry_other_account.py",
        "tests/test_start_*.py",
        "tests/test_stop_by.py",
        "tests/test_heartbeat.py",
        "tests/test_manual_stall.py",
        "tests/test_stall_policy.py",
        "tests/test_queue_fairness.py",
        "tests/test_capacity.py",
        "tests/test_question_routing.py",
        "tests/test_approvals.py",
        "tests/test_interrupts.py",
        "tests/test_budget_caps.py",
        "tests/test_crew_runs.py",
    ),
    "switchboard/core/service.py": (
        "tests/test_service_*.py",
        "tests/test_store.py",
        "tests/test_migrations.py",
        "tests/test_api.py",
        "tests/test_question_routing.py",
        "tests/test_approvals.py",
        "tests/test_attention_store.py",
        "tests/test_workflow_records.py",
    ),
    "switchboard/core/store.py": (
        "tests/test_store.py",
        "tests/test_migration*.py",
    ),
    "switchboard/config.py": (
        "tests/test_config.py",
        "tests/test_*_config.py",
        "tests/test_repo_registry*.py",
        "tests/test_cli.py",
        "tests/test_app.py",
        "tests/test_doctor.py",
    ),
    "switchboard/core/persona_seed.py": (
        "tests/test_persona*.py",
        "tests/test_doctor_personas.py",
        "tests/test_api_personas.py",
        "tests/test_cli_personas.py",
        "tests/test_orchestrator_persona_tools.py",
    ),
    "switchboard/personas_seed.yaml": (
        "tests/test_persona*.py",
        "tests/test_doctor_personas.py",
        "tests/test_api_personas.py",
        "tests/test_cli_personas.py",
        "tests/test_orchestrator_persona_tools.py",
    ),
}
PARALLEL_MIN = 8  # touched: from this many files, pytest runs under xdist
HANG_SECONDS = 900  # pytest-timeout per test: a hang net, never a budget
FULL_HINT = "run `uv run sb-test full`"

# `from tests.e2e import x`-style names in strings (`python -m tests.e2e.x`,
# `monkeypatch.setattr("switchboard.a.b.attr", ...)`) count as imports.
_MODULE_STRING = re.compile(r"(?:switchboard|tests)(?:\.\w+)+(?::\w+)?")


@dataclass(frozen=True)
class DynamicEdge:
    site: str  # the file under src/ naming what is loaded dynamically
    source: str  # its module
    targets: tuple[str, ...]  # the modules it loads
    calls: int = 1  # the import_module / __import__ calls in `site`


DYNAMIC_EDGES = (
    # workflow/engine.py `_resolve` (importlib.import_module): INTAKE_SOURCES
    # (031 Task 14: Deliver's step runners, agent steps, verdict acceptor,
    # returns to the builder and recover hooks went with it).
    DynamicEdge(
        "switchboard/workflow/engine.py",
        "switchboard.workflow.engine",
        ("switchboard.workflow.intake",),
    ),
    # workflow/executors.py `load` (importlib.import_module): EXECUTORS.
    DynamicEdge(
        "switchboard/workflow/executors.py",
        "switchboard.workflow.executors",
        ("switchboard.workflow.graph.executor",),
    ),
    # workflow/graph/deps.py `require_langgraph` (importlib.import_module):
    # MODULES, all third-party langgraph modules.
    DynamicEdge(
        "switchboard/workflow/graph/deps.py", "switchboard.workflow.graph.deps", ()
    ),
    # workflow/kinds.py `kind_for` (through engine `_resolve`): KINDS.
    DynamicEdge(
        "switchboard/workflow/kinds.py",
        "switchboard.workflow.kinds",
        (
            "switchboard.compose.kind",
            "switchboard.workflow.stack.kind",
        ),
        calls=0,
    ),
)


def escalates(path: str) -> bool:
    return path in ESCALATE or (
        path.startswith(TESTS) and PurePosixPath(path).name == "conftest.py"
    )


class UsageError(Exception):
    """A bad argument or a missing base: exit 2."""


# --- the changed set ---------------------------------------------------------


# A repository named by the environment (a worktree runner sets GIT_DIR and
# GIT_WORK_TREE) wins over `git -C`: it is dropped unless it is `root`'s own.
_REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)
# t_20436f1534d6: what a test step (and tests/conftest.py, at import) drops
# from the environment it inherits: the repository variables and a runner's
# injected config. One list, shared with the conftest guard.
INHERITED_GIT_VARS = (*_REPO_VARS, "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
INHERITED_GIT_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def scrub_git_env(environ: Mapping[str, str]) -> dict[str, str]:
    """`environ` without INHERITED_GIT_VARS and the INHERITED_GIT_PREFIXES
    names."""
    return {
        k: v
        for k, v in environ.items()
        if k not in INHERITED_GIT_VARS and not k.startswith(INHERITED_GIT_PREFIXES)
    }


# end t_20436f1534d6


def _git_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    tree = env.get("GIT_WORK_TREE")
    if "GIT_DIR" in env and not (tree and Path(tree).resolve() == root.resolve()):
        for name in _REPO_VARS:
            env.pop(name, None)
    return env


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(root),
    )


def _nul_split(text: str) -> list[str]:
    return [part for part in text.split("\0") if part]


def resolve_base(root: Path, base: str) -> str:
    candidates = [base] if base.startswith("origin/") else [base, f"origin/{base}"]
    for ref in candidates:
        if (
            _git(
                root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"
            ).returncode
            == 0
        ):
            return ref
    raise UsageError(f"base not found: {', '.join(candidates)}")


def changed_files(root: Path, base: str = "main") -> set[str]:
    ref = resolve_base(root, base)
    merge_base = _git(root, "merge-base", "HEAD", ref)
    if merge_base.returncode != 0:
        raise UsageError(f"no merge-base between HEAD and {ref}")
    out = _git(
        root, "diff", "--name-status", "-z", "-M", merge_base.stdout.strip(), "HEAD"
    )
    parts = _nul_split(out.stdout)
    changed: set[str] = set()
    i = 0
    while i < len(parts):
        status = parts[i]
        n = 2 if status[:1] in ("R", "C") else 1  # a rename gives both paths
        changed.update(parts[i + 1 : i + 1 + n])
        i += 1 + n
    for args in (
        ("diff", "--name-only", "-z"),
        ("diff", "--name-only", "-z", "--cached"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    ):
        changed.update(_nul_split(_git(root, *args).stdout))
    return changed


# --- the import map ----------------------------------------------------------


def is_test_file(rel: str) -> bool:
    name = PurePosixPath(rel).name
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def module_name(rel: str) -> str:
    """`tests/e2e/x.py` -> `tests.e2e.x`; an `__init__.py` names its package."""
    parts = list(PurePosixPath(rel).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _prefixes(name: str) -> set[str]:
    parts = name.split(".")
    return {".".join(parts[: i + 1]) for i in range(len(parts))}


def _imports(tree: ast.AST, module: str, is_package: bool) -> set[str]:
    names: set[str] = set()
    package = module if is_package else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names |= _prefixes(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, *([node.module] if node.module else [])])
            else:
                base = node.module or ""
            if not base:
                continue
            names |= _prefixes(base)
            names |= {f"{base}.{a.name}" for a in node.names if a.name != "*"}
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _MODULE_STRING.fullmatch(node.value)
        ):
            names |= _prefixes(node.value.partition(":")[0])
    return names


@dataclass
class ImportMap:
    """What every module under `switchboard/tests/` imports, transitively
    through the other `tests/` modules. Paths are relative to `switchboard/`."""

    modules: dict[str, str] = field(default_factory=dict)  # name -> file
    own: dict[str, set[str]] = field(default_factory=dict)  # file -> names
    closure: dict[str, set[str]] = field(default_factory=dict)
    source: dict[str, str] = field(default_factory=dict)  # file -> text
    unparsable: list[str] = field(default_factory=list)

    @classmethod
    def build(cls, project: Path) -> ImportMap:
        imap = cls()
        for path in sorted((project / "tests").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(project).as_posix()
            module = module_name(rel)
            imap.modules[module] = rel
            source = imap.source[rel] = path.read_text(errors="replace")
            try:
                tree = ast.parse(source, filename=rel)
            except SyntaxError as exc:
                imap.unparsable.append(f"{rel} ({exc.msg}, line {exc.lineno})")
                imap.own[rel] = set()
                continue
            imap.own[rel] = _imports(tree, module, path.name == "__init__.py")
        for rel in imap.own:
            imap.closure[rel] = imap._walk(rel)
        return imap

    def _walk(self, rel: str) -> set[str]:
        names = set(self.own[rel])
        seen = {rel}
        todo = [rel]
        while todo:
            for name in list(self.own[todo.pop()]):
                dep = self.modules.get(name)
                if dep is not None and dep not in seen:
                    seen.add(dep)
                    names |= self.own[dep]
                    todo.append(dep)
        return names

    @property
    def tests(self) -> list[str]:
        return sorted(rel for rel in self.source if is_test_file(rel))

    def direct_users(self, module: str) -> set[str]:
        """The tests importing `module` themselves (not through a helper)."""
        return {rel for rel in self.tests if module in self.own[rel]}

    def users(self, module: str) -> set[str]:
        """The tests whose transitive imports reach `module` (a package is
        reached through any module under it: imports record their parents)."""
        return {rel for rel in self.tests if module in self.closure[rel]}

    def mentioning(self, *terms: str) -> set[str]:
        """Every `tests/` file (tests and helpers) naming one of `terms`."""
        pattern = _mention_pattern(terms)
        return {rel for rel, text in self.source.items() if pattern.search(text)}


def _mention_pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(t) for t in terms)
    return re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])")


# --- the web plan ------------------------------------------------------------


@dataclass
class WebPlan:
    checks: bool = False  # tsc and vitest
    configs: set[str] = field(default_factory=set)  # Playwright, after a build

    def describe(self) -> str:
        parts = ["tsc", "vitest"] if self.checks else []
        if self.configs:
            parts += ["build", *sorted(self.configs)]
        return ", ".join(parts) or "none"

    def __bool__(self) -> bool:
        return self.checks or bool(self.configs)


@dataclass(frozen=True)
class PlaywrightConfig:
    name: str  # `playwright.n1.config.ts`
    test_match: tuple[str, ...]
    server: str | None  # `tests.e2e.n1_server`


def playwright_configs(web: Path) -> list[PlaywrightConfig]:
    configs = []
    for path in sorted(web.glob("playwright*.config.ts")):
        text = path.read_text(errors="replace")
        match = re.search(r"testMatch:\s*(\[[^\]]*\]|\"[^\"]*\"|'[^']*')", text)
        globs = (
            tuple(re.findall(r"[\"']([^\"']+)[\"']", match.group(1))) if match else ()
        )
        server = re.search(r"python -m (tests(?:\.\w+)+)", text)
        configs.append(
            PlaywrightConfig(path.name, globs, server.group(1) if server else None)
        )
    return configs


def _web_rule(rel: str, root: Path, imap: ImportMap, plan: WebPlan) -> None:
    web = root / WEB
    configs = playwright_configs(web)
    if rel.startswith(
        ("node_modules/", "dist/", "test-results/", "playwright-report/")
    ):
        return
    if re.fullmatch(r"playwright(\.\w+)?\.config\.ts", rel):
        plan.configs.add(rel)
    elif rel.startswith("e2e/"):
        name = PurePosixPath(rel).name
        if name.endswith(".spec.ts"):
            plan.configs |= {
                c.name
                for c in configs
                if any(fnmatch.fnmatch(name, g) for g in c.test_match)
            }
        elif name.endswith(".ts"):  # a spec helper: the configs whose specs import it
            stem = PurePosixPath(name).stem
            imports = re.compile(rf"from\s+[\"']\./{re.escape(stem)}(\.ts)?[\"']")
            for c in configs:
                specs = [
                    s
                    for s in (web / "e2e").glob("*.spec.ts")
                    if any(fnmatch.fnmatch(s.name, g) for g in c.test_match)
                ]
                if any(imports.search(s.read_text(errors="replace")) for s in specs):
                    plan.configs.add(c.name)
    else:  # src/, vite.config.ts, tsconfig.json, index.html, public/, scripts/
        plan.checks = True


def _server_rule(module: str, root: Path, imap: ImportMap, plan: WebPlan) -> None:
    """A `tests/` module a Playwright server imports (or the server itself)."""
    for c in playwright_configs(root / WEB):
        server = imap.modules.get(c.server or "")
        if server is not None and (
            c.server == module or module in imap.closure[server]
        ):
            plan.configs.add(c.name)


def _mentions(
    terms: tuple[str, ...], helpers: bool, root: Path, imap: ImportMap, web: WebPlan
) -> set[str]:
    """The tests naming one of `terms`; with `helpers`, also the users of a
    helper naming one (and its Playwright configs)."""
    found: set[str] = set()
    for rel in imap.mentioning(*terms):
        if is_test_file(rel):
            found.add(rel)
        elif helpers:
            module = module_name(rel)
            found |= imap.users(module)
            _server_rule(module, root, imap, web)
    return found


# --- selection ---------------------------------------------------------------


@dataclass
class Selection:
    files: dict[str, set[str]] = field(default_factory=dict)  # test -> reasons
    web: WebPlan = field(default_factory=WebPlan)
    escalated: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add(self, files: set[str] | list[str], reason: str) -> None:
        for rel in files:
            self.files.setdefault(rel, set()).add(reason)


def _src_texts(root: Path) -> dict[str, str]:
    src = root / SB / "src"
    return {
        module_name(p.relative_to(src).as_posix()): p.read_text(errors="replace")
        for p in sorted((src / "switchboard").rglob("*.py"))
        if "__pycache__" not in p.parts
    }


def _containing_package(root: Path, rel: str) -> str:
    """The nearest package directory above a src data file, as a module."""
    src = root / SB / "src"
    directory = PurePosixPath(rel[len(f"{SB}/src/") :]).parent
    while len(directory.parts) > 1 and not (src / directory / "__init__.py").exists():
        directory = directory.parent
    return ".".join(directory.parts)


def _key_suites(project: Path, key: str) -> set[str]:
    return {
        p.relative_to(project).as_posix()
        for pattern in KEY_SUITES[key]
        for p in project.glob(pattern)
        if is_test_file(p.name)
    }


def _importers(
    module: str, sel: Selection, imap: ImportMap, reason: str = "imports"
) -> None:
    """The tests importing `module`, under the fan-out cap (rule 3a)."""
    users = imap.users(module)
    if len(users) <= FANOUT_CAP:
        sel.add(users, f"{reason}:{module}")
        return
    direct = imap.direct_users(module)
    sel.add(direct, f"direct:{module}")
    sel.notes.append(
        f"capped: {module} ({len(users)} importing test files): the "
        f"{len(direct)} importing it directly; {FULL_HINT} for the rest"
    )


def select(changed: set[str], root: Path) -> Selection:
    sel = Selection()
    sel.escalated = sorted(p for p in changed if escalates(p))
    if sel.escalated:
        return sel
    project = root / SB
    imap = ImportMap.build(project)
    for bad in imap.unparsable:
        sel.notes.append(f"unparsable: {bad}")
        rel = bad.split(" ", 1)[0]
        if is_test_file(rel):
            sel.add([rel], "changed")
    smoke = [s for s in SMOKE if (project / s).exists()]
    src_texts: dict[str, str] | None = None

    for path in sorted(changed):
        exists = (root / path).exists()
        name = PurePosixPath(path).name
        if path.startswith(TESTS) and path.endswith(".py"):
            rel = path[len(SB) + 1 :]
            if is_test_file(rel) and exists:
                sel.add([rel], "changed")
            module = module_name(rel)
            sel.add(imap.users(module) - {rel}, f"helper:{rel}")
            _server_rule(module, root, imap, sel.web)
            found = _mentions((name,), True, root, imap, sel.web)
            sel.add(found - {rel}, f"mentions:{name}")
        elif path.startswith(SRC) and path.endswith(".py"):
            key = path[len(f"{SB}/src/") :]
            module = module_name(key)
            package = name == "__init__.py"
            if key in KEY_SUITES:
                suites = _key_suites(project, key)
                sel.add(suites, f"key-suite:{module}")
                sel.notes.append(
                    f"capped: {module} ({len(imap.users(module))} importing test "
                    f"files): its {len(suites)} key suites; {FULL_HINT} for the rest"
                )
            else:
                _importers(module, sel, imap)
            for edge in DYNAMIC_EDGES:
                if any(
                    t == module or (package and t.startswith(module + "."))
                    for t in edge.targets
                ):
                    _importers(edge.source, sel, imap, "dynamic")
            sel.add(smoke, "smoke")
        elif path.startswith(SRC) and path[len(f"{SB}/src/") :] in KEY_SUITES:
            key = path[len(f"{SB}/src/") :]
            sel.add(_key_suites(project, key), f"key-suite:{name}")
        elif path.startswith(SRC):
            if src_texts is None:
                src_texts = _src_texts(root)
            stem = name.split(".", 1)[0]
            terms = (name, stem) if re.search(r"[-_]", stem) else (name,)
            reason = f"package-data:{name}"
            found = _mentions(terms, False, root, imap, sel.web)
            pattern = _mention_pattern(terms)
            for module, text in src_texts.items():
                if pattern.search(text):
                    found |= imap.users(module)
            if not found:
                found = imap.users(_containing_package(root, path))
            sel.add(found, reason)
        else:
            if path.startswith(WEB):
                _web_rule(path[len(WEB) :], root, imap, sel.web)
            terms = (name,)
            if name.endswith(".e2e.json"):  # an artifact, written by its name
                terms = (name, name.removesuffix(".e2e.json"))
            helpers = path.startswith(TESTS)  # fakes, fixtures, golden files
            found = _mentions(terms, helpers, root, imap, sel.web)
            sel.add(found, f"mentions:{name}")
    return sel


# --- running -----------------------------------------------------------------


def _say(text: str) -> None:
    print(text, flush=True)


def _escalation_line(sel: Selection) -> str:
    return f"escalated: {', '.join(sel.escalated)}: {FULL_HINT}"


def print_selection(sel: Selection) -> None:
    for note in sel.notes:
        print(note, file=sys.stderr, flush=True)
    for rel in sorted(sel.files):
        _say(f"{rel}: {', '.join(sorted(sel.files[rel]))}")
    _say(f"selected: {len(sel.files)} test files")
    _say(f"web: {sel.web.describe()}")
    _say("escalated: no")


def _step_env() -> dict[str, str]:
    """The tests build their own repositories, as on CI: an inherited GIT_DIR
    (a worktree runner's) would point their git calls at this checkout, and a
    runner's injected config (GIT_CONFIG_COUNT/KEY_n/VALUE_n, e.g.
    core.fsmonitor=false) defeats the tests that plant one on purpose."""
    return scrub_git_env(os.environ)  # t_20436f1534d6


def _run(argv: list[str], cwd: Path) -> int:
    _say(f"$ {' '.join(argv)}")
    env = _step_env()
    try:
        return subprocess.run(argv, cwd=cwd, check=False, env=env).returncode
    except FileNotFoundError as exc:
        _say(f"cannot run {argv[0]}: {exc}")
        return 127


# 016s-a: one typecheck per repository at a time, off unless
# SB_TEST_TYPECHECK_PERMIT=1 (a devtool has no settings.yaml).
def _typecheck(web: Path) -> int:
    argv = ["pnpm", "exec", "tsc", "--noEmit"]
    if os.environ.get("SB_TEST_TYPECHECK_PERMIT", "").strip() not in ("1", "true"):
        return _run(argv, web)
    with full_permit(web, "typecheck"):
        return _run(argv, web)


def run_web(plan: WebPlan, web: Path) -> int:
    rc = 0
    if plan.checks:
        rc = _typecheck(web) or rc
        rc = _run(["pnpm", "exec", "vitest", "run"], web) or rc
    if plan.configs:
        built = _run(["pnpm", "run", "build"], web)
        if built:
            return rc or built
        for config in sorted(plan.configs):
            rc = _run(["pnpm", "exec", "playwright", "test", "-c", config], web) or rc
    return rc


def parallel_args(workers: str) -> list[str]:
    """xdist, two tests per hand-out, longest files first (testorder). `0`
    runs in one process."""
    if workers == "0":
        return []
    return [
        *("-n", workers, "--dist", "load", "--maxschedchunk", "2"),
        *("-p", "switchboard.devtools.testorder"),
    ]


def touched(sel: Selection, root: Path, no_web: bool, workers: str = "auto") -> int:
    started = time.monotonic()
    project = root / SB
    web = root / WEB
    if sel.web and not no_web and not (web / "node_modules").is_dir():
        _say(
            "web-ui changed but node_modules is missing: "
            "run pnpm install or pass --no-web"
        )
        return 2
    for note in sel.notes:
        print(note, file=sys.stderr)
    files = sorted(sel.files)
    if files:
        _say(f"touched: {len(files)} test files")
        parallel = parallel_args(workers) if len(files) >= PARALLEL_MIN else []
        pytest_rc = _run(
            [sys.executable, "-m", "pytest", "-q", *parallel, *files], project
        )
        if pytest_rc == 5:  # every selected test deselected (e.g. `live` only)
            _say("pytest collected no tests (exit 5): counted as passed")
            pytest_rc = 0
        pytest_text = str(pytest_rc)
    else:
        _say("no tests selected: pytest skipped")
        pytest_rc, pytest_text = 0, "skipped"
    ruff_rc = _run([sys.executable, "-m", "ruff", "check", "."], project)
    if no_web or not sel.web:
        web_rc, web_text = 0, "skipped"
    else:
        web_rc = run_web(sel.web, web)
        web_text = str(web_rc)
    secs = time.monotonic() - started
    _say(
        f"touched: {len(files)} files, pytest {pytest_text}, ruff {ruff_rc}, "
        f"web {web_text}, {secs:.0f}s"
    )
    return next((rc for rc in (pytest_rc, ruff_rc, web_rc) if rc), 0)


# --- the full tier (035) -----------------------------------------------------


def record_durations(junit: Path, out: Path) -> int:
    """Seconds per test file from a junit report, written to `out` (sorted
    keys, one decimal). Returns the number of files."""
    import xml.etree.ElementTree as ET

    totals: dict[str, float] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        classname = case.get("classname") or ""
        parts = classname.split(".")
        # `tests.e2e.test_x` or `tests.test_x.TestClass`
        while parts and not parts[-1].startswith("test_") and len(parts) > 1:
            parts.pop()
        rel = "/".join(parts) + ".py"
        totals[rel] = totals.get(rel, 0.0) + float(case.get("time") or 0)
    data = {k: round(v, 1) for k, v in sorted(totals.items())}
    out.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    return len(data)


# 016 salvage (Harness 315, 477): one full suite at a time per repository,
# and one pass per tree. Both live in the git common dir, which every
# worktree of the repository shares (and an agent's sandbox may write).
PERMIT_DIR = "sb-test"
PERMIT_FILE = "full.lock"
EVIDENCE_FILE = "full-evidence.json"
MAX_EVIDENCE = 200  # trees kept, newest last


@dataclass(frozen=True)
class TreeState:
    commit: str
    tree: str


def _permit_dir(root: Path) -> Path:
    out = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if out.returncode != 0:
        raise UsageError(f"not a git checkout: {root}")
    path = Path(out.stdout.strip()) / PERMIT_DIR
    path.mkdir(exist_ok=True)
    return path


@contextlib.contextmanager
def full_permit(root: Path, cls: str = "full") -> Iterator[None]:
    """Hold the repository's permit of class `cls` (`full`, or 016s-a's
    `typecheck`): an OS lock (`flock`) on PERMIT_FILE (`typecheck.lock` for
    the typecheck class), released with the process, so a dead holder leaves
    nothing stale. A second holder waits, with one line naming the first."""
    import fcntl

    path = _permit_dir(root) / (PERMIT_FILE if cls == "full" else f"{cls}.lock")
    with open(path, "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            holder = f.read().strip() or "an unknown holder"
            label = "full-suite" if cls == "full" else cls
            _say(f"{cls}: waiting for the {label} permit (held by {holder[:300]})")
            fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        f.truncate()
        f.write(f"pid {os.getpid()} in {root} since {_now()}\n")
        f.flush()
        try:
            yield
        finally:
            f.truncate(0)
            f.flush()
            fcntl.flock(f, fcntl.LOCK_UN)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def clean_state(root: Path) -> TreeState | None:
    """HEAD's commit and tree when nothing is uncommitted (tracked changes,
    staged or untracked files not ignored), else None."""
    status = _git(root, "status", "--porcelain", "--untracked-files=all")
    head = _git(root, "rev-parse", "HEAD", "HEAD^{tree}")
    if status.returncode or head.returncode or status.stdout.strip():
        return None
    commit, tree = head.stdout.split()
    return TreeState(commit, tree)


def _load_evidence(root: Path) -> dict[str, dict[str, object]]:
    """Passes by tree SHA; an unreadable file is no evidence."""
    try:
        data = json.loads((_permit_dir(root) / EVIDENCE_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def passed_at(root: Path, state: TreeState) -> dict[str, object] | None:
    got = _load_evidence(root).get(state.tree)
    return got if isinstance(got, dict) else None


def record_evidence(root: Path, state: TreeState, secs: float) -> None:
    """A full pass of `state`'s tree (held under the permit): written whole
    through a rename, the oldest trees dropped past MAX_EVIDENCE."""
    data = _load_evidence(root)
    data.pop(state.tree, None)
    data[state.tree] = {"commit": state.commit, "at": _now(), "secs": round(secs)}
    keep = dict(list(data.items())[-MAX_EVIDENCE:])
    path = _permit_dir(root) / EVIDENCE_FILE
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(keep, indent=1) + "\n")
    tmp.replace(path)


def _reused(root: Path, state: TreeState | None) -> bool:
    found = passed_at(root, state) if state else None
    if found is None:
        return False
    assert state is not None
    _say(
        f"full: already passed at {str(found.get('commit', state.commit))[:12]} "
        f"(tree {state.tree[:12]}, {found.get('at')}); pass --rerun to run it again"
    )
    return True


def full(
    root: Path, workers: str, record: bool, extra: list[str], rerun: bool = False
) -> int:
    """The whole suite under the repository's permit. A clean tree that
    passed before is not run again (unless `rerun`, or durations are wanted);
    a pass of a clean tree with no narrowing pytest arguments is recorded,
    if the tree is still the same once the run ends."""
    # PYTEST_ADDOPTS reaches pytest through the step env and can narrow the
    # run (`-k`, paths, `-x`) as `extra` does.
    narrowed = bool(extra) or bool(os.environ.get("PYTEST_ADDOPTS", "").strip())
    reuse = not (rerun or record or narrowed)
    if reuse and _reused(root, clean_state(root)):
        return 0
    with full_permit(root):
        # The holder we waited for may have just passed this very tree.
        state = clean_state(root)
        if reuse and _reused(root, state):
            return 0
        rc, secs = _full_run(root, workers, record, extra)
        if rc == 0:
            if extra:
                _say("full: no evidence recorded: pytest arguments narrow the run")
            elif narrowed:
                _say("full: no evidence recorded: PYTEST_ADDOPTS may narrow the run")
            elif state is None:
                _say("full: no evidence recorded: the tree has uncommitted changes")
            elif clean_state(root) != state:
                _say("full: no evidence recorded: the tree changed during the run")
            else:
                record_evidence(root, state, secs)
                _say(f"full: evidence recorded for {state.commit[:12]}")
        return rc


# end 016 salvage


def _full_run(
    root: Path, workers: str, record: bool, extra: list[str]
) -> tuple[int, float]:
    started = time.monotonic()
    project = root / SB
    report = project / ".sb-test"
    report.mkdir(exist_ok=True)
    junit = report / "junit.xml"
    pytest_rc = _run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"),
            *parallel_args(workers),
            *("--timeout", str(HANG_SECONDS), "--junitxml", str(junit)),
            *extra,
        ],
        project,
    )
    if record and junit.exists():
        n = record_durations(junit, project / "tests" / "durations.json")
        _say(f"durations: {n} files written to tests/durations.json")
    ruff_rc = _run([sys.executable, "-m", "ruff", "check", "."], project)
    secs = time.monotonic() - started
    _say(f"full: pytest {pytest_rc}, ruff {ruff_rc}, workers {workers}, {secs:.0f}s")
    return pytest_rc or ruff_rc, secs


# --- CI shards ---------------------------------------------------------------


def collectable(project: Path) -> list[str]:
    return sorted(
        {
            p.relative_to(project).as_posix()
            for pattern in ("test_*.py", "*_test.py")
            for p in (project / "tests").rglob(pattern)
            if "__pycache__" not in p.parts
        }
    )


def shards(project: Path, total: int) -> list[list[str]]:
    """Every collectable test file in exactly one of `total` shards: greedy,
    heaviest first, by size in bytes (times 3 under `tests/e2e/`)."""
    files = collectable(project)
    weight = {
        f: (project / f).stat().st_size * (3 if f.startswith("tests/e2e/") else 1)
        for f in files
    }
    bins: list[list[str]] = [[] for _ in range(total)]
    loads = [0] * total
    for f in sorted(files, key=lambda f: (-weight[f], f)):
        i = min(range(total), key=lambda i: (loads[i], i))
        bins[i].append(f)
        loads[i] += weight[f]
    return [sorted(b) for b in bins]


# --- the command line --------------------------------------------------------


def _default_root() -> Path:
    """The checkout the current directory is in (an inherited GIT_DIR is
    ignored here: it may name another work tree), else the nearest parent
    holding `switchboard/pyproject.toml`."""
    env = {k: v for k, v in os.environ.items() if k not in _REPO_VARS}
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if out.returncode == 0 and (Path(out.stdout.strip()) / SB).is_dir():
        return Path(out.stdout.strip())
    for directory in [Path.cwd(), *Path.cwd().parents]:
        if (directory / SB / "pyproject.toml").exists():
            return directory
    raise UsageError("no git checkout here: pass --root")


def _relative(path: str, root: Path) -> str:
    """A `--changed` path: from the git root, else from the current directory
    (`tests/x.py` typed in `switchboard/`)."""
    p = Path(path)
    if not p.is_absolute():
        if (root / p).exists() or not (Path.cwd() / p).exists():
            if not (root / p).exists():
                print(f"note: {path} does not exist: taken as deleted", file=sys.stderr)
            return PurePosixPath(path.removeprefix("./")).as_posix()
        p = Path.cwd() / p
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise UsageError(f"{path} is outside {root}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sb-test",
        description="The local test tiers (touched, full) and the CI shard split.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    t = sub.add_parser(
        "touched", help="run the tests a change affects, ruff and web checks"
    )
    t.add_argument("--root", type=Path, help="the git root (default: this checkout's)")
    t.add_argument(
        "--base", default="main", help="compare with this ref (default: main)"
    )
    t.add_argument("--changed", nargs="+", metavar="F", help="use these paths, not git")
    t.add_argument("--dry-run", action="store_true", help="print the selection only")
    t.add_argument("--no-web", action="store_true", help="skip the web plan")
    t.add_argument(
        "--workers", default="auto", help="xdist workers (default auto; 0: serial)"
    )
    f = sub.add_parser("full", help="run the whole suite in parallel, then ruff")
    f.add_argument("--root", type=Path, help="the git root (default: this checkout's)")
    f.add_argument(
        "--workers", default="auto", help="xdist workers (default auto; 0: serial)"
    )
    f.add_argument(
        "--record-durations",
        action="store_true",
        help="write tests/durations.json from this run (the longest-first order)",
    )
    f.add_argument(
        "--rerun",
        action="store_true",
        help="run even when this clean tree passed before (016 salvage)",
    )
    f.add_argument("pytest_args", nargs="*", help="passed to pytest (after --)")
    s = sub.add_parser("shard", help="print one CI shard's test files")
    s.add_argument("--root", type=Path, help="the git root (default: this checkout's)")
    s.add_argument("--index", type=int, required=True, help="1-based shard index")
    s.add_argument("--total", type=int, required=True, help="number of shards")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:  # argparse's own usage errors are exit 2
        return int(exc.code or 0)
    try:
        root = args.root or _default_root()
        if not (root / SB).is_dir():
            raise UsageError(f"no {SB}/ project under {root}")
        if args.command == "full":
            return full(
                root, args.workers, args.record_durations, args.pytest_args,
                rerun=args.rerun,
            )  # fmt: skip
        if args.command == "shard":
            if not 1 <= args.index <= args.total:
                raise UsageError(f"--index must be 1..{args.total}")
            for f in shards(root / SB, args.total)[args.index - 1]:
                _say(f)
            return 0
        if args.changed:
            changed = {_relative(p, root) for p in args.changed}
        else:
            changed = changed_files(root, args.base)
        sel = select(changed, root)
    except UsageError as exc:
        print(exc, file=sys.stderr)
        return 2
    if sel.escalated:
        _say(_escalation_line(sel))
        return 3
    if args.dry_run:
        print_selection(sel)
        return 0
    return touched(sel, root, args.no_web, args.workers)


if __name__ == "__main__":
    sys.exit(main())

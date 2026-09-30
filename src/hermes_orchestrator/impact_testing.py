"""Impact-driven Python test selection with SHA-bound evidence reuse (INFRA-315).

Goal: shrink Harness test-feedback time by selecting only the tests a
change could plausibly affect, while keeping exactly ONE authoritative
full-suite gate per final Candidate SHA. Selection is never trusted on
its own: it is `pytest-testmon <https://testmon.org>`_ (an established,
small coverage-based selector -- this module adds no custom dependency
graph), expanded by a small deterministic "mandatory safety map" for
change classes whose real impact subprocess/dynamic coverage cannot see
(spawned processes, migrations, CLI argv parsing, runtime activation,
wake/review delivery, config/prompt/template inputs), and it is bound
to a SHA-bound baseline recorded here as a JSON sidecar next to
testmon's own ``.testmondata`` file.

The full-suite gate itself is unchanged: this module never mints a
receipt for ``candidate-full-gate`` under any command other than the
one ``AUTHORIZED_GATES`` in :mod:`hermes_orchestrator.verifier` already
authorizes (``uv run pytest -q``), and it reuses
:class:`~hermes_orchestrator.verifier.Verifier` for every receipt this
module ever reads or writes -- there is no second receipt format here.
The two JSON sidecars this module keeps (``.testmon-baseline.json``
and ``.testmon-fullgate.json``) are *applicability memos*, not
evidence: they can only ever WITHHOLD reuse of an attested receipt,
never grant it. Deleting or corrupting either one costs a rerun; it
can never make an unattested, stale or failing run look acceptable,
because trust still comes exclusively from
``Verifier.validate_attested`` / ``Verifier.find_fresh``.

Every suite invocation -- seeding, the named-file-first run, the
testmon selection, the mandatory-safety expansion and the final gate
-- runs under the host-wide ``pytest-full`` permit class in
:class:`~hermes_orchestrator.command_permits.CommandPermits`, exactly
like the existing ``typecheck`` class, so suite execution stays
sequential across seats, coverage and sidecar publication happen under
that same custody, and a receipt produced while a second caller was
waiting is reused instead of rerun.

Fail-closed is the organizing principle throughout: any gap in the
seed evidence, the coverage provenance, the environment identity, the
derived change set or the collection identity falls back to the full
suite, and any input the receipt binds nothing about (an untracked
module, an inherited ``PYTEST_ADDOPTS`` that narrows collection)
refuses the gate outright rather than minting a success. A partial run
is never reported as sufficient.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.command_permits import CommandPermits, PermitTimeout
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.verifier import (
    VerificationReceipt,
    Verifier,
)
from hermes_orchestrator.verifier import (
    _parse_test_counts as _verifier_parse_test_counts,
)

GATE_ID = "candidate-full-gate"
#: Byte-identical to ``AUTHORIZED_GATES["candidate-full-gate"]`` in
#: verifier.py. Never change this without changing that entry too --
#: ``Verifier.run_verified`` refuses (before running anything) to mint
#: a receipt for ``GATE_ID`` under any other command.
FULL_COMMAND = "uv run pytest -q"
#: The host-wide, command-lifetime permit class that serializes every
#: suite invocation across every seat, mirroring the existing
#: ``typecheck`` class (see ``config.py``'s
#: ``serialized_command_classes``). This module talks to
#: :class:`CommandPermits` directly (as ``verify`` / ``verify-check``
#: talk to ``Verifier`` directly in cli.py) rather than through
#: cli.py's ``command-permit run`` subcommand, so it is not gated by
#: (and does not need to be added to) that config list; see
#: docs/infra-315-impact-testing.md for why the default tuple in
#: config.py was deliberately left unchanged.
PERMIT_CLASS = "pytest-full"

BASELINE_FILENAME = ".testmon-baseline.json"
ATTESTATION_FILENAME = ".testmon-fullgate.json"
COLLECTION_FILENAME = ".testmon-collection.json"
TESTMON_DATA_FILENAME = ".testmondata"
BASELINE_SCHEMA_VERSION = 4
ATTESTATION_SCHEMA_VERSION = 1
COLLECTION_SCHEMA_VERSION = 1
#: How many gate applicability memos to keep (newest last).
ATTESTATION_LIMIT = 32
#: How many measured collections to remember (newest last).
COLLECTION_LIMIT = 16
#: The collected-node identity of a state nobody has measured yet.
#: Never equal to any real digest, so it can only ever fail closed.
UNMEASURED = "unmeasured"

_SEED_PYTEST_ADDOPTS = "--testmon-noselect"
#: The only effective pytest option strings under which a run collects
#: and executes the COMPLETE suite: none at all, or testmon's
#: "collect coverage but never deselect". Anything else (``-k``,
#: ``-m``, ``--lf``, ``--testmon``, ``--deselect`` ...) narrows the
#: collection, so the authorized command's text alone would no longer
#: establish that a full suite ran.
_FULL_COLLECTION_ADDOPTS = frozenset({"", _SEED_PYTEST_ADDOPTS})
#: Environment variables that silently change what pytest collects or
#: which plugins load. The gate refuses to run while any is set.
_PYTEST_ENV_VARS = (
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
)

#: Tracked files that can carry pytest's own ``addopts``/``testpaths``
#: narrowing. ``pyproject.toml`` is already in the digest as a
#: dependency file.
_PYTEST_CONFIG_FILES = ("pytest.ini", "setup.cfg", "tox.ini")
_MIGRATIONS_PREFIX = "src/hermes_orchestrator/migrations/"
_GENERATED_PREFIXES = ("runtimes/", "dist/", "build/")
_DEPENDENCY_FILES = ("pyproject.toml", "uv.lock")
_SOURCE_PREFIX = "src/"
#: Any path inside a ``templates/`` directory: a dynamic, rendered
#: input whose real impact no coverage run can attribute back to the
#: tests that exercise the rendered surface.
_TEMPLATE_MARKER = "templates/"

#: Files whose real impact runs through a spawned subprocess or
#: otherwise defeats line/branch coverage attribution -- a change here
#: is never trusted for testmon-only selection, full suite only. This
#: is only the floor: ``_structural_reasons`` additionally reads each
#: changed source file and treats any module that really spawns
#: processes as a blind spot, so the set cannot silently drift.
_BLIND_SPOT_FILES = frozenset(
    {
        "src/hermes_orchestrator/cli.py",
        "src/hermes_orchestrator/processes.py",
        "src/hermes_orchestrator/process_launchers.py",
        "src/hermes_orchestrator/codex_rpc.py",
        "src/hermes_orchestrator/command_permits.py",
    }
)
_BLIND_SPOT_PREFIX = "src/hermes_orchestrator/hook_"
#: Source tokens that mean "this module's behavior leaves the process".
_SPAWN_MARKERS = (
    "subprocess.",
    "Popen(",
    "os.exec",
    "os.spawn",
    "os.fork",
    "pty.spawn",
    "create_subprocess",
)

#: Untracked working-tree inputs that could change what the suite does.
#: Everything else (editor scratch, coverage databases, these sidecars)
#: is irrelevant. The dependency files are excluded because
#: ``dependency_hash`` binds their bytes into every receipt already,
#: tracked or not.
_RELEVANT_UNTRACKED_SUFFIXES = frozenset(
    {".py", ".pyi", ".sql", ".yaml", ".yml", ".toml", ".html", ".j2", ".ini", ".cfg"}
)


class GateRefused(RuntimeError):
    """The full gate cannot run (or be trusted) in this state.

    Raised BEFORE anything is executed for conditions no receipt can
    ever bind -- an untracked source/config input, an inherited pytest
    environment that narrows collection -- and after a run whose
    identity moved underneath it. Refusing is the fail-closed answer:
    the alternative would be a full-suite "success" that silently did
    not cover the state under test.
    """

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


@dataclass(frozen=True, slots=True)
class SafetyClass:
    """One mandatory-safety-map entry: change triggers -> test targets.

    ``triggers`` are ``fnmatch`` patterns matched against the changed
    path relative to the repo root (posix separators); Python's
    ``fnmatch`` translates ``*`` to ``.*`` so a pattern like
    ``"prompts/*"`` already matches any depth without a separate
    ``**`` form. ``tests`` are the mandatory target files: a matched
    class whose target is absent from this checkout cannot deliver the
    coverage it exists to guarantee, so the whole run falls back to the
    full suite rather than silently dropping the target.
    """

    triggers: tuple[str, ...]
    tests: tuple[str, ...]


#: Small, deterministic, hand-maintained map from change classes to
#: mandatory test targets (INFRA-315 acceptance). Every target listed
#: here exists in ``tests/`` in this checkout today, asserted by
#: ``test_every_safety_map_test_file_exists_in_this_repository``; a
#: trigger pattern naming a source file that does not exist yet (e.g.
#: ``process_launchers.py``) is kept anyway -- it costs nothing when
#: unmatched, and it fires the day that file is added, which is the
#: point of a mandatory (not merely coverage-derived) map.
SAFETY_MAP: dict[str, SafetyClass] = {
    "subprocess": SafetyClass(
        triggers=(
            "src/hermes_orchestrator/processes.py",
            "src/hermes_orchestrator/process_launchers.py",
            "src/hermes_orchestrator/codex_rpc.py",
            "src/hermes_orchestrator/codex_queue.py",
            "src/hermes_orchestrator/command_permits.py",
            "src/hermes_orchestrator/cmux.py",
            "src/hermes_orchestrator/cmux_surfaces.py",
        ),
        tests=(
            "tests/test_processes.py",
            "tests/test_process_launchers.py",
            "tests/test_codex_rpc.py",
            "tests/test_codex_rpc_spawn_custody.py",
            "tests/test_codex_queue.py",
            "tests/test_command_permits.py",
            "tests/test_cmux.py",
            "tests/test_cmux_surfaces.py",
        ),
    ),
    "database": SafetyClass(
        triggers=(
            "src/hermes_orchestrator/db.py",
            "src/hermes_orchestrator/migrations/*",
        ),
        tests=(
            "tests/test_db.py",
            "tests/test_legacy_upgrade.py",
            "tests/test_migration_gate.py",
        ),
    ),
    "cli": SafetyClass(
        triggers=("src/hermes_orchestrator/cli.py",),
        tests=(
            "tests/test_cli.py",
            "tests/test_cli_child_start_gate.py",
            "tests/test_cli_config_adopt.py",
            "tests/test_cli_provider_routes.py",
        ),
    ),
    "runtime": SafetyClass(
        triggers=(
            "src/hermes_orchestrator/runtime*.py",
            "src/hermes_orchestrator/activation*.py",
            "src/hermes_orchestrator/launch_packages.py",
        ),
        tests=(
            "tests/test_activation.py",
            "tests/test_runtime.py",
            "tests/test_launch_packages.py",
        ),
    ),
    "wake": SafetyClass(
        triggers=(
            "src/hermes_orchestrator/codex_merger.py",
            "src/hermes_orchestrator/merger_turns.py",
            "src/hermes_orchestrator/emission.py",
            "src/hermes_orchestrator/merge_flow.py",
            "src/hermes_orchestrator/wake_*.py",
            "src/hermes_orchestrator/*_wake_*.py",
            "src/hermes_orchestrator/legacy_wake_admission.py",
            "src/hermes_orchestrator/pending_wake_admission.py",
        ),
        tests=(
            "tests/test_codex_merger.py",
            "tests/test_merger_turns.py",
            "tests/test_emission.py",
            "tests/test_merge_flow.py",
            "tests/test_codex_queue.py",
            "tests/test_wake_admission_deadline.py",
            "tests/test_wake_admission_exact_input.py",
            "tests/test_wake_admission_real_client.py",
            "tests/test_wake_admission_turn_safety.py",
        ),
    ),
    # Review delivery and the lead wakes that carry it: these modules
    # exist today and were missing from the map entirely (INFRA-315
    # review C05).
    "review": SafetyClass(
        triggers=(
            "src/hermes_orchestrator/reviews.py",
            "src/hermes_orchestrator/review_intake.py",
            "src/hermes_orchestrator/review_drift.py",
            "src/hermes_orchestrator/reviewer_fix.py",
            "src/hermes_orchestrator/lead_wakes.py",
        ),
        tests=(
            "tests/test_reviews.py",
            "tests/test_review_intake.py",
            "tests/test_review_drift.py",
            "tests/test_reviewer_fix.py",
            "tests/test_lead_wakes.py",
        ),
    ),
    "config": SafetyClass(
        triggers=(
            "config/*.yaml",
            "prompts/*",
            "src/hermes_orchestrator/config.py",
            "src/hermes_orchestrator/role_packages.py",
            "pyproject.toml",
        ),
        tests=(
            "tests/test_config.py",
            "tests/test_config_adoption.py",
            "tests/test_role_packages.py",
            "tests/test_launch_packages.py",
        ),
    ),
}


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", "-C", str(cwd), *args),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def _git_try(cwd: Path, *args: str) -> tuple[int, str]:
    """``git`` that reports failure instead of raising -- for the
    queries whose failure IS the answer (an unknown seed commit, a
    non-ancestor baseline)."""

    completed = subprocess.run(
        ("git", "-C", str(cwd), *args),
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode, completed.stdout


def _seeding_env() -> dict[str, str]:
    """The environment for the ONE seeding subprocess: this process's,
    plus testmon's collect-everything-deselect-nothing option. Passed
    explicitly to ``Verifier.run_verified`` rather than exported into
    ``os.environ``, so a concurrent caller in this process can never
    observe (or inherit) it."""

    return {**os.environ, "PYTEST_ADDOPTS": _SEED_PYTEST_ADDOPTS}


def _relative_posix(repo_root: Path, path: Path) -> str:
    return path.relative_to(repo_root).as_posix()


def _normalize_changed(repo_root: Path, raw: str) -> tuple[str, bool]:
    """A caller-supplied changed path, normalized to a repo-root-relative
    posix string, plus whether it lies OUTSIDE the repository. An outside
    path is never silently ignored: it means the caller and this module
    disagree about what is being tested, which is exactly the ambiguity
    that must fail closed."""

    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    resolved = candidate.resolve(strict=False)
    root_resolved = repo_root.resolve(strict=False)
    try:
        return resolved.relative_to(root_resolved).as_posix(), False
    except ValueError:
        return raw.replace("\\", "/"), True


def _sorted_test_files(repo_root: Path) -> tuple[str, ...]:
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return ()
    return tuple(
        sorted(
            _relative_posix(repo_root, path) for path in tests_dir.rglob("test_*.py")
        )
    )


def _conftest_files(repo_root: Path) -> tuple[str, ...]:
    paths: list[str] = []
    root_conftest = repo_root / "conftest.py"
    if root_conftest.is_file():
        paths.append("conftest.py")
    tests_dir = repo_root / "tests"
    if tests_dir.is_dir():
        paths.extend(
            _relative_posix(repo_root, path)
            for path in tests_dir.rglob("conftest.py")
            if path.is_file()
        )
    return tuple(sorted(paths))


def _collected_test_names(body: Any, prefix: str = "") -> list[str]:
    names: list[str] = []
    for node in body.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            names.extend(_collected_test_names(node, f"{prefix}{node.name}::"))
        elif (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test")
        ):
            decorators = ",".join(
                ast.unparse(decorator) for decorator in node.decorator_list
            )
            names.append(f"{prefix}{node.name}[{decorators}]")
    return names


def _collection_digest(repo_root: Path) -> str:
    """sha256 over the COLLECTED test identity, not over file bytes: for
    every test file, the qualified names of its collected tests together
    with their decorators (so a new ``parametrize`` case counts), plus
    the full bytes of every ``conftest.py`` (fixtures and hooks change
    collection for files that did not themselves change). A file this
    cannot parse is recorded as unparseable, which is itself a change.

    Testmon's stored coverage is keyed by test node; a node the baseline
    never saw cannot be selected against it, so any movement here is
    collection uncertainty and forces the full suite."""

    hasher = hashlib.sha256()
    for relative in _sorted_test_files(repo_root):
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\x00")
        try:
            module = ast.parse((repo_root / relative).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            hasher.update(b"<unparseable>\x00")
            continue
        for name in _collected_test_names(module):
            hasher.update(name.encode("utf-8"))
            hasher.update(b"\x00")
    for relative in _conftest_files(repo_root):
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\x00")
        try:
            hasher.update(hashlib.sha256((repo_root / relative).read_bytes()).digest())
        except OSError:
            hasher.update(b"<unreadable>")
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _is_relevant_untracked(path: str) -> bool:
    if path in _DEPENDENCY_FILES:
        return False
    name = path.rsplit("/", 1)[-1]
    if name in {
        BASELINE_FILENAME,
        ATTESTATION_FILENAME,
        COLLECTION_FILENAME,
        TESTMON_DATA_FILENAME,
    }:
        return False
    if path.startswith("prompts/"):
        return True
    return any(path.endswith(suffix) for suffix in _RELEVANT_UNTRACKED_SUFFIXES)


def relevant_untracked(repo_root: Path) -> tuple[str, ...]:
    """Untracked, non-ignored working-tree inputs that could change what
    the suite does. Nothing in a receipt binds these: they are in
    neither ``tree_hash`` nor ``dirty_patch_hash``."""

    output = _git(repo_root, "ls-files", "--others", "--exclude-standard")
    return tuple(
        sorted(
            line.strip()
            for line in output.splitlines()
            if line.strip() and _is_relevant_untracked(line.strip())
        )
    )


def _untracked_digest(repo_root: Path) -> str:
    hasher = hashlib.sha256()
    for relative in relevant_untracked(repo_root):
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\x00")
        try:
            hasher.update(hashlib.sha256((repo_root / relative).read_bytes()).digest())
        except OSError:
            hasher.update(b"<unreadable>")
        hasher.update(b"\x00")
    return hasher.hexdigest()


#: Ignored-file noise that pytest collection never reads as input, and
#: that would otherwise make an unrestricted ignored-file scan
#: prohibitively expensive: virtual environments, VCS internals, and
#: the bytecode/tool caches that live alongside them. Excluded by
#: name, never opened -- keeping this scan cheap regardless of repo
#: size is why it can afford to cover the WHOLE tree (INFRA-315 fourth
#: review round, C04) rather than just ``tests/``. A real data/
#: parameter source anywhere else (e.g. a gitignored root-level
#: ``cases.txt``, or a generated ``build/cases.json``) is never one of
#: these.
_IGNORED_NOISE_MARKERS = (
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".venv/",
    "venv/",
    "node_modules/",
    ".egg-info/",
)
_IGNORED_NOISE_SUFFIXES = (".pyc", ".pyo")


def _is_relevant_ignored(path: str) -> bool:
    if path in _DEPENDENCY_FILES:
        return False
    name = path.rsplit("/", 1)[-1]
    if name in {
        BASELINE_FILENAME,
        ATTESTATION_FILENAME,
        COLLECTION_FILENAME,
        TESTMON_DATA_FILENAME,
    } or name.startswith(TESTMON_DATA_FILENAME + "-"):
        return False
    if any(marker in path for marker in _IGNORED_NOISE_MARKERS):
        return False
    return not path.endswith(_IGNORED_NOISE_SUFFIXES)


def ignored_test_inputs(repo_root: Path) -> tuple[str, ...]:
    """Every gitignored file ANYWHERE in the repository that pytest
    collection could read as a parameter or data source -- not only
    under ``tests/``: the reviewed attack relocated the same ignored
    parameter file to the repo root, and an equally real one is a
    generated ``build/cases.json`` (INFRA-315 fourth review round,
    C04). ``collection_state_key`` excludes everything git considers
    untracked-but-ignored (``relevant_untracked`` uses
    ``--exclude-standard``, which drops them); a state key that cannot
    see them would keep serving a stale cached collection after
    exactly this kind of file changes, so its bytes are bound here
    instead, independent of tracked/untracked status or location."""

    output = _git(repo_root, "ls-files", "--others", "--ignored", "--exclude-standard")
    return tuple(
        sorted(
            line.strip()
            for line in output.splitlines()
            if line.strip() and _is_relevant_ignored(line.strip())
        )
    )


def _ignored_inputs_digest(repo_root: Path) -> str:
    hasher = hashlib.sha256()
    for relative in ignored_test_inputs(repo_root):
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\x00")
        try:
            hasher.update(hashlib.sha256((repo_root / relative).read_bytes()).digest())
        except OSError:
            hasher.update(b"<unreadable>")
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _migrations_digest(repo_root: Path) -> str:
    migrations_dir = repo_root / "src" / "hermes_orchestrator" / "migrations"
    hasher = hashlib.sha256()
    if migrations_dir.is_dir():
        for path in sorted(migrations_dir.glob("*.sql")):
            hasher.update(path.name.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(path.read_bytes())
            hasher.update(b"\x00")
    return hasher.hexdigest()


def _config_digest(repo_root: Path) -> str:
    """Config, prompt and rendered-template inputs. The HTML templates
    under ``src/hermes_orchestrator/remote/templates`` are as much a
    behavioral input as a yaml policy file, and were missing here."""

    hasher = hashlib.sha256()
    paths: list[Path] = []
    config_dir = repo_root / "config"
    if config_dir.is_dir():
        paths.extend(sorted(config_dir.glob("*.yaml")))
    prompts_dir = repo_root / "prompts"
    if prompts_dir.is_dir():
        paths.extend(sorted(path for path in prompts_dir.rglob("*") if path.is_file()))
    source_dir = repo_root / "src"
    if source_dir.is_dir():
        paths.extend(
            sorted(
                path
                for path in source_dir.rglob("templates/*")
                if path.is_file() and not path.name.startswith(".")
            )
        )
    for name in ("pyproject.toml", *_PYTEST_CONFIG_FILES):
        candidate = repo_root / name
        if candidate.is_file():
            paths.append(candidate)
    for path in paths:
        hasher.update(_relative_posix(repo_root, path).encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _dirty_files(repo_root: Path) -> tuple[str, ...]:
    """Paths with uncommitted changes relative to HEAD, exactly the
    set that feeds ``Verifier``'s own ``dirty_patch_hash`` (both use
    ``git diff HEAD``) -- so "clean" here means the same thing
    ``Verifier`` means by it."""

    output = _git(repo_root, "diff", "HEAD", "--name-only")
    return tuple(line.strip() for line in output.splitlines() if line.strip())


def _runtime_generation(database: Database | None) -> int | None:
    if database is None:
        return None
    row = database.execute(
        "SELECT generation FROM runtime_activations WHERE state = 'active'"
    ).fetchone()
    return None if row is None else int(row["generation"])


@dataclass(frozen=True, slots=True)
class Identity:
    """The environment identity this module binds selection AND final
    gate evidence to -- everything ``run_verified``/``validate``
    already measure (tree hash, dirty patch hash, dependency hash,
    runner fingerprint) plus the fields a receipt does not carry:
    the candidate SHA itself, the active runtime generation, the
    migrations digest, the config/prompt/template digest, the
    collected test-file set, the collection identity, and the
    untracked-input digest."""

    candidate_sha: str
    tree_hash: str
    dirty_patch_hash: str
    dependency_hash: str
    runner_fingerprint: str
    runtime_generation: int | None
    migrations_digest: str
    config_digest: str
    test_files: tuple[str, ...]
    collection_digest: str
    collected_nodes_digest: str
    untracked_digest: str

    def to_json(self) -> dict[str, Any]:
        return {
            "candidate_sha": self.candidate_sha,
            "tree_hash": self.tree_hash,
            "dirty_patch_hash": self.dirty_patch_hash,
            "dependency_hash": self.dependency_hash,
            "runner_fingerprint": self.runner_fingerprint,
            "runtime_generation": self.runtime_generation,
            "migrations_digest": self.migrations_digest,
            "config_digest": self.config_digest,
            "test_files": list(self.test_files),
            "collection_digest": self.collection_digest,
            "collected_nodes_digest": self.collected_nodes_digest,
            "untracked_digest": self.untracked_digest,
        }


def collection_state_key(
    *,
    tree_hash: str,
    dirty_patch_hash: str,
    dependency_hash: str,
    runner_fingerprint: str,
    untracked_digest: str,
    config_digest: str,
    ignored_digest: str,
) -> str:
    """The state a measured collection belongs to: everything that can
    change which nodes pytest collects (tracked tree, uncommitted diff,
    untracked inputs, resolved packages, interpreter, the pytest
    configuration files themselves, and gitignored inputs collection
    could read that no other digest sees). A measurement is never
    reused across a change to any of them."""

    material = "\x00".join(
        (
            tree_hash,
            dirty_patch_hash,
            dependency_hash,
            runner_fingerprint,
            untracked_digest,
            config_digest,
            ignored_digest,
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def build_identity(
    repo_root: Path, verifier: Verifier, database: Database | None
) -> Identity:
    candidate_sha = _git(repo_root, "rev-parse", "HEAD").strip()
    # Reuse: tree_hash, dirty_patch_hash, dependency_hash, and
    # runner_fingerprint are exactly what Verifier._measured_bindings
    # measures for its own receipts -- never recomputed independently.
    measured = verifier._measured_bindings(repo_root)
    config_digest = _config_digest(repo_root)
    untracked_digest = _untracked_digest(repo_root)
    # The collected-node identity is measured by a collection probe
    # (``ImpactRunner._measure_collection``) and cached by state, so
    # building an identity -- and therefore planning -- never runs
    # anything. An unmeasured state reads as UNMEASURED and fails
    # closed at ``build_plan``.
    key = collection_state_key(
        tree_hash=measured["tree_hash"],
        dirty_patch_hash=measured["dirty_patch_hash"],
        dependency_hash=measured["dependency_hash"],
        runner_fingerprint=measured["runner_fingerprint"],
        untracked_digest=untracked_digest,
        config_digest=config_digest,
        ignored_digest=_ignored_inputs_digest(repo_root),
    )
    recorded = load_collection_cache(repo_root).get(key)
    return Identity(
        candidate_sha=candidate_sha,
        tree_hash=measured["tree_hash"],
        dirty_patch_hash=measured["dirty_patch_hash"],
        dependency_hash=measured["dependency_hash"],
        runner_fingerprint=measured["runner_fingerprint"],
        runtime_generation=_runtime_generation(database),
        migrations_digest=_migrations_digest(repo_root),
        config_digest=config_digest,
        test_files=_sorted_test_files(repo_root),
        collection_digest=_collection_digest(repo_root),
        collected_nodes_digest=(
            UNMEASURED if recorded is None else str(recorded.get("digest", UNMEASURED))
        ),
        untracked_digest=untracked_digest,
    )


# --------------------------------------------------------------------
# coverage provenance
# --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CoverageFacts:
    """What testmon's own database says about itself: which environment
    collected it, which tests it actually recorded, and how much it
    covers. ``tests_digest`` is what distinguishes the seeded database
    from an unrelated one that merely shares the environment and the
    row count -- testmon rewrites the rows of the tests a selective run
    re-executes, but never changes which test identities it holds
    unless the collection itself changed. ``provenance_digest`` binds
    those same test identities to the dependency/fingerprint rows
    testmon associated with each one: two databases can share names,
    environment and row count while recording entirely different
    coverage for those names, which ``tests_digest`` alone cannot see
    (INFRA-315 third review round, C01)."""

    size: int
    environment_digest: str
    environments: int
    test_executions: int
    files: int
    tests_digest: str
    test_files: tuple[str, ...]
    provenance_digest: str


def read_coverage_facts(repo_root: Path) -> CoverageFacts | None:
    """Testmon's coverage provenance, or ``None`` when the database is
    missing, empty, not a database at all, or missing the tables a
    testmon collection always creates -- each of which means there is
    no coverage evidence to select against."""

    path = repo_root / TESTMON_DATA_FILENAME
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size == 0:
        return None
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        environments = list(
            connection.execute(
                "SELECT environment_name, system_packages, python_version "
                "FROM environment ORDER BY environment_name"
            )
        )
        test_names = sorted(
            {
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT test_name FROM test_execution"
                )
            }
        )
        test_executions = int(
            connection.execute("SELECT COUNT(*) FROM test_execution").fetchone()[0]
        )
        files = int(connection.execute("SELECT COUNT(*) FROM file_fp").fetchone()[0])
        provenance_rows = list(
            connection.execute(
                "SELECT te.test_name, f.filename, f.fsha, f.method_checksums "
                "FROM test_execution te "
                "JOIN test_execution_file_fp tef ON tef.test_execution_id = te.id "
                "JOIN file_fp f ON f.id = tef.fingerprint_id "
                "ORDER BY te.test_name, f.filename, f.fsha, f.method_checksums"
            )
        )
    except (sqlite3.Error, TypeError, ValueError, IndexError):
        return None
    finally:
        connection.close()

    hasher = hashlib.sha256()
    for row in environments:
        for column in row:
            hasher.update(str(column).encode("utf-8"))
            hasher.update(b"\x00")
    provenance_hasher = hashlib.sha256()
    for row in provenance_rows:
        for column in row:
            provenance_hasher.update(str(column).encode("utf-8"))
            provenance_hasher.update(b"\x00")
    return CoverageFacts(
        size=size,
        environment_digest=hasher.hexdigest(),
        environments=len(environments),
        test_executions=test_executions,
        files=files,
        tests_digest=hashlib.sha256(
            "\x00".join(test_names).encode("utf-8")
        ).hexdigest(),
        test_files=tuple(sorted({name.split("::", 1)[0] for name in test_names})),
        provenance_digest=provenance_hasher.hexdigest(),
    )


def coverage_dependencies(repo_root: Path) -> dict[str, tuple[str, ...]] | None:
    """The dependency/impact evidence this module ALREADY records, read
    back as ``test node id -> the source files that node was
    fingerprinted against`` (INFRA-304, Sol correction ce7bed08).

    This is a READ of the same ``.testmondata`` rows
    ``read_coverage_facts`` hashes into ``provenance_digest`` -- the
    ``test_execution``/``test_execution_file_fp``/``file_fp`` join
    testmon itself writes while it collects coverage. Nothing new is
    stored, measured or derived here; the rows are simply exposed so a
    caller (``verifier.baseline_lookup``'s touched-behavior rule) can ask
    which production files a given failing test actually exercises,
    instead of guessing from a file name.

    ``None`` -- not ``{}`` -- when there is no coverage database to read
    at all (missing, empty, not a database, missing the tables a testmon
    collection always creates, or holding no coverage rows). The
    distinction is load-bearing: "no evidence exists" is not the same
    claim as "the evidence says this test exercises nothing", and only
    the caller can decide what to do about the former."""

    path = repo_root / TESTMON_DATA_FILENAME
    try:
        if path.stat().st_size == 0:
            return None
    except OSError:
        return None
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        rows = list(
            connection.execute(
                "SELECT te.test_name, f.filename "
                "FROM test_execution te "
                "JOIN test_execution_file_fp tef ON tef.test_execution_id = te.id "
                "JOIN file_fp f ON f.id = tef.fingerprint_id"
            )
        )
    except (sqlite3.Error, TypeError, ValueError, IndexError):
        return None
    finally:
        connection.close()
    if not rows:
        return None
    exercised: dict[str, set[str]] = {}
    for test_name, filename in rows:
        name = str(test_name).strip()
        source = str(filename).strip()
        if not name or not source:
            continue
        exercised.setdefault(name, set()).add(source)
    if not exercised:
        return None
    return {name: tuple(sorted(files)) for name, files in sorted(exercised.items())}


# --------------------------------------------------------------------
# baseline sidecar
# --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Baseline:
    """The JSON sidecar recording which attested green full run seeded
    testmon's coverage data, and under what identity.

    It grants nothing on its own: ``validate_baseline`` re-proves the
    seeding receipt through ``Verifier.validate_attested``, re-derives
    the seeding commit's tree, and re-reads testmon's own coverage
    provenance. ``tree_hash``/``candidate_sha`` are deliberately NOT
    part of the match a later selection requires -- a different (later)
    SHA is exactly the case selection exists for, as long as it chains
    from this green ancestor."""

    schema_version: int
    seeding_sha: str
    seeding_tree_hash: str
    receipt_id: str
    dependency_hash: str
    runner_fingerprint: str
    runtime_generation: int | None
    migrations_digest: str
    config_digest: str
    test_files: tuple[str, ...]
    collection_digest: str
    collected_nodes_digest: str
    untracked_digest: str
    coverage_environment_digest: str
    coverage_tests_digest: str
    coverage_test_executions: int
    coverage_provenance_digest: str
    pytest_addopts: str
    seeded_at: str

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seeding_sha": self.seeding_sha,
            "seeding_tree_hash": self.seeding_tree_hash,
            "receipt_id": self.receipt_id,
            "dependency_hash": self.dependency_hash,
            "runner_fingerprint": self.runner_fingerprint,
            "runtime_generation": self.runtime_generation,
            "migrations_digest": self.migrations_digest,
            "config_digest": self.config_digest,
            "test_files": list(self.test_files),
            "collection_digest": self.collection_digest,
            "collected_nodes_digest": self.collected_nodes_digest,
            "untracked_digest": self.untracked_digest,
            "coverage_environment_digest": self.coverage_environment_digest,
            "coverage_tests_digest": self.coverage_tests_digest,
            "coverage_test_executions": self.coverage_test_executions,
            "coverage_provenance_digest": self.coverage_provenance_digest,
            "pytest_addopts": self.pytest_addopts,
            "seeded_at": self.seeded_at,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Baseline:
        return cls(
            schema_version=int(data["schema_version"]),
            seeding_sha=str(data["seeding_sha"]),
            seeding_tree_hash=str(data["seeding_tree_hash"]),
            receipt_id=str(data["receipt_id"]),
            dependency_hash=str(data["dependency_hash"]),
            runner_fingerprint=str(data["runner_fingerprint"]),
            runtime_generation=(
                None
                if data.get("runtime_generation") is None
                else int(data["runtime_generation"])
            ),
            migrations_digest=str(data["migrations_digest"]),
            config_digest=str(data["config_digest"]),
            test_files=tuple(str(item) for item in data["test_files"]),
            collection_digest=str(data["collection_digest"]),
            collected_nodes_digest=str(data["collected_nodes_digest"]),
            untracked_digest=str(data["untracked_digest"]),
            coverage_environment_digest=str(data["coverage_environment_digest"]),
            coverage_tests_digest=str(data["coverage_tests_digest"]),
            coverage_test_executions=int(data["coverage_test_executions"]),
            coverage_provenance_digest=str(data["coverage_provenance_digest"]),
            pytest_addopts=str(data["pytest_addopts"]),
            seeded_at=str(data["seeded_at"]),
        )


def _baseline_path(repo_root: Path) -> Path:
    return repo_root / BASELINE_FILENAME


def load_baseline(repo_root: Path) -> Baseline | None:
    """The current baseline, or ``None`` if it is missing, unreadable,
    or structurally incomplete -- every one of those is a fail-closed
    "baseline missing" reason to the caller, never a partial trust. A
    baseline whose ``schema_version`` this build does not support parses
    fine here and is rejected (with its version) by
    ``validate_baseline``."""

    path = _baseline_path(repo_root)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw)
        return Baseline.from_json(data)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def save_baseline(repo_root: Path, baseline: Baseline) -> None:
    path = _baseline_path(repo_root)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(baseline.to_json(), indent=2, sort_keys=True), encoding="utf-8"
    )
    tmp.replace(path)


def invalidate_baseline(repo_root: Path) -> None:
    """Drop the sidecar. Called BEFORE every reseed: the seeding run
    rewrites ``.testmondata`` in place, so from the moment it starts the
    old sidecar describes coverage that no longer exists. A failed,
    crashed or interrupted reseed therefore leaves no baseline at all
    rather than an apparently valid one."""

    _baseline_path(repo_root).unlink(missing_ok=True)


# --------------------------------------------------------------------
# full-gate applicability memo (NOT evidence -- see module docstring)
# --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CollectionProof:
    """What a collection probe measured: the identity of the nodes a
    non-narrowed invocation collects, and whether the EFFECTIVE
    configuration collects the same ones. ``narrowed`` or ``error``
    means nothing here may be trusted."""

    digest: str
    count: int
    effective_count: int
    narrowed: bool
    error: str | None = None

    @property
    def usable(self) -> bool:
        return self.error is None and not self.narrowed

    def reason(self) -> str:
        if self.error is not None:
            return f"collected-node identity could not be measured: {self.error}"
        return (
            "effective pytest configuration narrows collection: it collects "
            f"{self.effective_count} of the {self.count} nodes a non-narrowed "
            "invocation collects"
        )


@dataclass(frozen=True, slots=True)
class ExecutionProof:
    """Whether the authoritative run just performed actually executed
    every node a non-narrowed collection probe found for this state,
    proven from testmon's OWN per-node bookkeeping rather than a
    positive passing count plus a separate collect-only invocation
    (INFRA-315 third review round, C02): a tracked
    ``pytest_collection_modifyitems`` hook can deselect nodes during
    the real run while leaving both collect-only probes untouched, so
    exit code and counts alone cannot tell a genuinely complete run
    from a narrowed one. ``executed`` counts test-execution rows this
    run actually rewrote (``duration`` newly set and the row's
    identity changed since before the run started -- testmon deletes
    and reinserts a test's row every time it genuinely runs that test,
    whatever the outcome, so a skipped or xfailed node counts exactly
    like a passing one; a node testmon merely knows about from a
    stale or stub row does not)."""

    proven: bool
    executed: int
    expected: int
    reason: str | None = None


def _execution_rows(repo_root: Path) -> dict[str, tuple[int, float | None]]:
    """test_name -> (rowid, duration) for every row testmon's own
    ``test_execution`` table currently holds, or ``{}`` if the
    database is missing/unreadable -- exactly the "nothing to compare
    against" case ``_execution_completeness`` treats as unproven."""

    path = repo_root / TESTMON_DATA_FILENAME
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        return {
            str(name): (int(row_id), duration)
            for name, row_id, duration in connection.execute(
                "SELECT test_name, id, duration FROM test_execution"
            )
        }
    except (sqlite3.Error, TypeError, ValueError):
        return {}
    finally:
        connection.close()


def _execution_completeness(
    reference_count: int | None,
    before: dict[str, tuple[int, float | None]],
    after: dict[str, tuple[int, float | None]],
) -> ExecutionProof:
    if not reference_count:
        return ExecutionProof(
            False,
            0,
            0,
            "collected-node count not measured for this state: no reference "
            "collection to prove completeness against",
        )
    executed = 0
    for name, after_row in after.items():
        if after_row[1] is None:
            continue  # a stub row testmon knows about but never ran
        before_row = before.get(name)
        # Real testmon's own ``test_execution.id`` is a plain
        # ``INTEGER PRIMARY KEY`` -- NOT ``AUTOINCREMENT`` -- so
        # deleting and reinserting the row that currently holds the
        # table's highest id reassigns that SAME id (verified
        # empirically): id equality alone is not proof this row was
        # left untouched. ``duration`` is a fresh wall-clock
        # measurement every genuine (re)execution writes, so requiring
        # the WHOLE (id, duration) pair to be unchanged is what
        # actually proves nothing happened to this row this run.
        if before_row is None or before_row != after_row:
            executed += 1
    if executed < reference_count:
        return ExecutionProof(
            False,
            executed,
            reference_count,
            "execution collection narrowed: only "
            f"{executed} of {reference_count} collected test nodes were "
            "actually (re)executed by this run",
        )
    return ExecutionProof(True, executed, reference_count)


def _collection_path(repo_root: Path) -> Path:
    return repo_root / COLLECTION_FILENAME


def load_collection_cache(repo_root: Path) -> dict[str, dict[str, Any]]:
    """state key -> the collection measured for that state. Missing or
    corrupt reads as empty, which costs a measurement (and, for a plan
    that cannot run one, the full suite)."""

    try:
        raw = _collection_path(repo_root).read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
        if int(data["schema_version"]) != COLLECTION_SCHEMA_VERSION:
            return {}
        records = data["collections"]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return {}
    if not isinstance(records, dict):
        return {}
    return {str(key): dict(value) for key, value in records.items()}


def record_collection(repo_root: Path, key: str, proof: CollectionProof) -> None:
    records = load_collection_cache(repo_root)
    records.pop(key, None)
    records[key] = {"digest": proof.digest, "count": proof.count}
    while len(records) > COLLECTION_LIMIT:
        records.pop(next(iter(records)))
    path = _collection_path(repo_root)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(
            {"schema_version": COLLECTION_SCHEMA_VERSION, "collections": records},
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    tmp.replace(path)


def _attestation_path(repo_root: Path) -> Path:
    return repo_root / ATTESTATION_FILENAME


def load_attestations(repo_root: Path) -> dict[str, dict[str, Any]]:
    """receipt_id -> the identity the run that produced it was executed
    under. Missing/corrupt reads as empty, which costs a rerun."""

    try:
        raw = _attestation_path(repo_root).read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
        if int(data["schema_version"]) != ATTESTATION_SCHEMA_VERSION:
            return {}
        records = data["attestations"]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return {}
    if not isinstance(records, dict):
        return {}
    return {str(key): dict(value) for key, value in records.items()}


def record_attestation(
    repo_root: Path,
    receipt: VerificationReceipt,
    identity: Identity,
    *,
    pytest_addopts: str = "",
    coverage_provenance_digest: str = "",
) -> None:
    """Record which identity (and which effective pytest options) the
    run behind ``receipt`` actually executed under, so a later caller
    can tell whether that receipt applies to ITS state.
    ``coverage_provenance_digest`` is recorded at the one moment this
    coverage is known-good (right after the authoritative run that
    produced it): a later attempt to reuse ``receipt`` to re-adopt
    whatever ``.testmondata`` currently holds must reprove itself
    against exactly this digest rather than being trusted on the
    receipt's freshness alone (INFRA-315 third review round, C01)."""

    records = load_attestations(repo_root)
    records.pop(receipt.receipt_id, None)
    records[receipt.receipt_id] = {
        **identity.to_json(),
        "pytest_addopts": pytest_addopts,
        "coverage_provenance_digest": coverage_provenance_digest,
    }
    while len(records) > ATTESTATION_LIMIT:
        records.pop(next(iter(records)))
    path = _attestation_path(repo_root)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(
            {
                "schema_version": ATTESTATION_SCHEMA_VERSION,
                "attestations": records,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    tmp.replace(path)


# --------------------------------------------------------------------
# planning
# --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Plan:
    """A decision, and every reason behind it, computed identically by
    ``plan`` (dry run, never executes anything) and ``impact`` (which
    executes it). ``action`` is either ``"impact-selected"`` (testmon
    plus the safety-map expansion) or ``"full-suite"`` (fail closed);
    ``reasons`` is non-empty exactly when ``action == "full-suite"``.
    ``changed`` is the DERIVED change set (what git says actually
    moved since the baseline, plus declared paths), not the caller's
    word for it."""

    action: str
    reasons: tuple[str, ...]
    changed: tuple[str, ...]
    safety_classes: tuple[str, ...]
    safety_test_files: tuple[str, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reasons": list(self.reasons),
            "changed": list(self.changed),
            "safety_classes": list(self.safety_classes),
            "safety_test_files": list(self.safety_test_files),
        }


@dataclass(frozen=True, slots=True)
class SafetyExpansion:
    """Matched mandatory classes, the target files that exist, and the
    ones that do NOT -- a missing target is reported, never dropped."""

    classes: tuple[str, ...]
    test_files: tuple[str, ...]
    missing: tuple[str, ...]


def safety_expansion(repo_root: Path, changed: Sequence[str]) -> SafetyExpansion:
    """The mandatory-safety-map classes matched by ``changed``, their
    target test files, and any target that does not exist in this
    checkout. A changed path matching no class adds nothing beyond
    whatever testmon itself selects."""

    matched_classes: list[str] = []
    files: set[str] = set()
    missing: set[str] = set()
    for class_name, spec in SAFETY_MAP.items():
        if any(
            any(fnmatch.fnmatchcase(path, pattern) for pattern in spec.triggers)
            for path in changed
        ):
            matched_classes.append(class_name)
            for test_file in spec.tests:
                if (repo_root / test_file).is_file():
                    files.add(test_file)
                else:
                    missing.add(test_file)
    return SafetyExpansion(
        classes=tuple(sorted(matched_classes)),
        test_files=tuple(sorted(files)),
        missing=tuple(sorted(missing)),
    )


def _spawns_processes(repo_root: Path, path: str) -> bool:
    try:
        text = (repo_root / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return any(marker in text for marker in _SPAWN_MARKERS)


def _structural_reasons(repo_root: Path, changed: Sequence[str]) -> list[str]:
    """Fail-closed reasons derivable from the change set alone, before
    any baseline/identity comparison -- cheap, and explicit about WHICH
    change tripped them."""

    reasons: list[str] = []
    for path in changed:
        if path.startswith(_MIGRATIONS_PREFIX):
            reasons.append(f"migrations path changed: {path}")
        if any(path.startswith(prefix) for prefix in _GENERATED_PREFIXES) or (
            ".egg-info" in path
        ):
            reasons.append(f"generated artifact changed: {path}")
        if path in _DEPENDENCY_FILES:
            reasons.append(f"dependency file changed: {path}")
        if _TEMPLATE_MARKER in path:
            reasons.append(f"dynamic template input changed: {path}")
        if path in _BLIND_SPOT_FILES or path.startswith(_BLIND_SPOT_PREFIX):
            reasons.append(f"coverage blind spot (subprocess/dynamic): {path}")
            continue
        if path.startswith(_SOURCE_PREFIX) and path.endswith(".py"):
            if not (repo_root / path).is_file():
                reasons.append(f"coverage blind spot (source removed): {path}")
            elif _spawns_processes(repo_root, path):
                reasons.append(f"coverage blind spot (subprocess/dynamic): {path}")
    return reasons


def derive_changed(repo_root: Path, baseline: Baseline | None) -> set[str]:
    """The change set measured from git, not supplied by a caller:
    everything committed since the baseline's seeding commit, everything
    uncommitted against HEAD, and every relevant untracked input. A
    caller's ``--changed`` list is a hint to verify against this, never
    the safety authority."""

    changed: set[str] = set(_dirty_files(repo_root))
    changed.update(relevant_untracked(repo_root))
    if baseline is not None:
        code, output = _git_try(
            repo_root, "diff", "--name-only", baseline.seeding_sha, "HEAD"
        )
        if code == 0:
            changed.update(
                line.strip() for line in output.splitlines() if line.strip()
            )
    return changed


def validate_baseline(
    repo_root: Path, verifier: Verifier, identity: Identity, baseline: Baseline
) -> list[str]:
    """Every reason this baseline cannot be trusted for selection right
    now. Empty means: an attested green full run of the authorized gate
    seeded exactly this coverage, at an ancestor of HEAD, under an
    environment identity that still holds."""

    if baseline.schema_version != BASELINE_SCHEMA_VERSION:
        return [
            f"unsupported baseline schema version: {baseline.schema_version} "
            f"(this build writes {BASELINE_SCHEMA_VERSION})"
        ]

    reasons: list[str] = []

    # 1. The seed evidence itself, through the ONE receipt system.
    attested, why = verifier.validate_attested(baseline.receipt_id, gate_id=GATE_ID)
    if not attested:
        reasons.append(f"baseline seed evidence rejected: {why}")
    else:
        receipt = verifier.get(baseline.receipt_id)
        code, output = _git_try(
            repo_root, "rev-parse", "--verify", f"{baseline.seeding_sha}^{{tree}}"
        )
        if code != 0:
            reasons.append(f"unknown seed commit: {baseline.seeding_sha}")
        else:
            seed_tree = output.strip()
            if (
                receipt.tree_hash != seed_tree
                or receipt.tree_hash != baseline.seeding_tree_hash
            ):
                reasons.append(
                    "baseline seed evidence does not bind the seeding commit's tree"
                )
            ancestry, _ = _git_try(
                repo_root, "merge-base", "--is-ancestor", baseline.seeding_sha, "HEAD"
            )
            if ancestry != 0:
                reasons.append(
                    f"unrelated seed: {baseline.seeding_sha[:12]} is not an "
                    "ancestor of HEAD"
                )
            if (
                receipt.dependency_hash != baseline.dependency_hash
                or receipt.runner_fingerprint != baseline.runner_fingerprint
            ):
                reasons.append("baseline does not match its own seed evidence")

    # 2. The options the seeding run actually ran under.
    if baseline.pytest_addopts not in _FULL_COLLECTION_ADDOPTS:
        reasons.append(
            f"unsupported baseline seeding options: {baseline.pytest_addopts!r} "
            "cannot establish a full collection"
        )

    # 3. The selector database's own provenance and completeness.
    facts = read_coverage_facts(repo_root)
    if facts is None:
        if not (repo_root / TESTMON_DATA_FILENAME).exists():
            reasons.append(
                f"coverage evidence missing: {TESTMON_DATA_FILENAME} not found"
            )
        else:
            reasons.append(
                f"coverage evidence unreadable: {TESTMON_DATA_FILENAME} is not a "
                "usable testmon database"
            )
    elif facts.environments != 1:
        reasons.append(
            f"coverage evidence ambiguous: {facts.environments} testmon "
            "environments recorded"
        )
    elif facts.environment_digest != baseline.coverage_environment_digest:
        reasons.append("coverage evidence replaced since seeding (environment)")
    elif facts.test_executions < baseline.coverage_test_executions:
        reasons.append(
            "coverage evidence incomplete: "
            f"{facts.test_executions} test executions recorded, "
            f"{baseline.coverage_test_executions} seeded"
        )
    elif facts.tests_digest != baseline.coverage_tests_digest:
        # Environment metadata and a row count cannot tell the seeded
        # database from an unrelated one; the recorded test identities
        # can. A selective run rewrites rows for the tests it re-ran,
        # never which tests are recorded -- only a collection change
        # does that, and that is a fail-closed reason of its own.
        reasons.append(
            "coverage evidence replaced since seeding (recorded test identities)"
        )
    elif facts.provenance_digest != baseline.coverage_provenance_digest:
        # Same names, same environment, same count is not proof
        # either: the dependency/fingerprint data testmon associated
        # with those names can be independently replaced without
        # moving any of the above. This digest DOES legitimately move
        # on every selective run that changes what a test depends on
        # -- ``impact()`` is the only place permitted to advance it
        # (via ``_advance_baseline_provenance``, bound to a run this
        # module directly witnessed starting from the last-trusted
        # digest); a value this module never recorded is rejected here
        # rather than blanket-exempted (INFRA-315 fourth review round,
        # C01).
        reasons.append(
            "coverage evidence replaced since seeding (dependency/fingerprint data)"
        )
    else:
        foreign = [
            name for name in facts.test_files if name not in set(identity.test_files)
        ]
        if foreign:
            reasons.append(
                "coverage evidence foreign: recorded tests that are not test "
                "files in this checkout: " + ", ".join(foreign[:5])
            )

    # 4. The environment identity the coverage only applies under.
    if identity.dependency_hash != baseline.dependency_hash:
        reasons.append("stale baseline: dependency hash changed")
    if identity.runner_fingerprint != baseline.runner_fingerprint:
        reasons.append("stale baseline: runner fingerprint changed")
    if identity.runtime_generation != baseline.runtime_generation:
        reasons.append(
            "stale baseline: runtime activation generation changed "
            f"(baseline={baseline.runtime_generation!r}, "
            f"current={identity.runtime_generation!r})"
        )
    if identity.migrations_digest != baseline.migrations_digest:
        reasons.append("stale baseline: migrations digest changed")
    if identity.config_digest != baseline.config_digest:
        reasons.append("stale baseline: config/prompt/template digest changed")
    if identity.test_files != baseline.test_files:
        reasons.append("stale baseline: test-file set changed (collection changed)")
    if identity.collection_digest != baseline.collection_digest:
        reasons.append(
            "stale baseline: collection identity changed (tests, parametrization "
            "or conftest)"
        )
    if identity.collected_nodes_digest == UNMEASURED:
        reasons.append(
            "collected-node identity not measured for this state: run `seed`, "
            "`impact` or `full` (a dry `plan` never collects)"
        )
    elif identity.collected_nodes_digest != baseline.collected_nodes_digest:
        reasons.append(
            "stale baseline: collected-node identity changed since seeding "
            "(pytest collects a different set of test nodes)"
        )
    if identity.untracked_digest != baseline.untracked_digest:
        reasons.append("stale baseline: untracked input set changed")
    return reasons


def build_plan(
    repo_root: Path,
    verifier: Verifier,
    database: Database | None,
    changed: Sequence[str],
) -> Plan:
    declared: set[str] = set()
    reasons: list[str] = []
    for raw in changed:
        normalized, outside = _normalize_changed(repo_root, raw)
        if outside:
            reasons.append(f"declared path outside the repository: {normalized}")
        else:
            declared.add(normalized)

    baseline = load_baseline(repo_root)
    derived = derive_changed(repo_root, baseline)
    effective = tuple(sorted(declared | derived))

    for path in sorted(declared - derived):
        if not (repo_root / path).exists():
            reasons.append(f"unknown change path: {path}")

    reasons.extend(_structural_reasons(repo_root, effective))

    if baseline is None:
        reasons.append("baseline missing: run `seed` first")
    else:
        identity = build_identity(repo_root, verifier, database)
        reasons.extend(validate_baseline(repo_root, verifier, identity, baseline))
        undeclared = sorted(set(_dirty_files(repo_root)) - declared)
        if undeclared:
            reasons.append(
                "dirty worktree beyond declared change: " + ", ".join(undeclared)
            )

    expansion = safety_expansion(repo_root, effective)
    reasons.extend(
        f"mandatory safety target missing: {target}" for target in expansion.missing
    )

    # De-duplicate while preserving first-seen order (a structural
    # reason and its baseline-mismatch echo can otherwise both fire).
    deduped_reasons = tuple(dict.fromkeys(reasons))

    return Plan(
        action="full-suite" if deduped_reasons else "impact-selected",
        reasons=deduped_reasons,
        changed=effective,
        safety_classes=expansion.classes,
        safety_test_files=expansion.test_files,
    )


# --------------------------------------------------------------------
# outcomes
# --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PytestRun:
    """One sequential pytest invocation this module ran directly
    (outside the Verifier receipt path -- ``focused``/``impact``
    selection runs are dev-loop feedback, not the authoritative gate),
    always under the shared ``pytest-full`` permit."""

    argv: tuple[str, ...]
    returncode: int
    duration_seconds: float
    test_counts: dict[str, int]

    def to_json(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv),
            "returncode": self.returncode,
            "duration_seconds": self.duration_seconds,
            "test_counts": self.test_counts,
        }


@dataclass(frozen=True, slots=True)
class SeedOutcome:
    receipt: VerificationReceipt
    baseline: Baseline | None
    seeded: bool
    reused: bool = False
    reasons: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt.receipt_id,
            "exit_code": self.receipt.exit_code,
            "test_counts": self.receipt.test_counts,
            "seeded": self.seeded,
            "reused": self.reused,
            "reasons": list(self.reasons),
            "baseline": None if self.baseline is None else self.baseline.to_json(),
        }


@dataclass(frozen=True, slots=True)
class FullOutcome:
    receipt: VerificationReceipt
    reused: bool
    waited_for_permit: bool
    attested: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt.receipt_id,
            "exit_code": self.receipt.exit_code,
            "test_counts": self.receipt.test_counts,
            "reused": self.reused,
            "waited_for_permit": self.waited_for_permit,
            "attested": self.attested,
        }


@dataclass(frozen=True, slots=True)
class ImpactOutcome:
    plan: Plan
    testmon: PytestRun | None
    safety: PytestRun | None
    full: FullOutcome | None

    def to_json(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_json(),
            "testmon": None if self.testmon is None else self.testmon.to_json(),
            "safety": None if self.safety is None else self.safety.to_json(),
            "full": None if self.full is None else self.full.to_json(),
        }


class ImpactRunner:
    """The stateful entry point every subcommand goes through.

    ``run`` is the same kind of injection point ``Verifier`` and
    ``CommandPermits`` already use: production passes ``None`` (real
    ``subprocess.run``), tests inject a callable and drive real temp
    git repositories so tree/dirty hashes stay genuine (mirroring
    ``tests/test_verifier.py``).
    """

    def __init__(
        self,
        repo_root: Path,
        *,
        verifier: Verifier,
        database: Database | None,
        permits: CommandPermits,
        session_id: str,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        now: Callable[[], datetime] | None = None,
        full_timeout_seconds: float | None = None,
        on_permit_acquired: Callable[[], None] | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.verifier = verifier
        self.database = database
        self.permits = permits
        self.session_id = session_id
        self._run = run or subprocess.run
        self._now = now or (lambda: datetime.now(UTC))
        self._full_timeout_seconds = full_timeout_seconds
        self._permit_depth = 0
        #: Test-only observation seam: called once, synchronously,
        #: immediately after this runner actually ACQUIRES the shared
        #: permit (never on a reentrant no-op acquisition). Lets a test
        #: deterministically inject a mutation exactly at the boundary
        #: a waiting caller resumes at, instead of racing a real wait
        #: with a sleep. Never set in production (``None``, the
        #: default, is a no-op).
        self._on_permit_acquired = on_permit_acquired

    # -- shared execution custody -----------------------------------

    @contextmanager
    def _permit(self) -> Iterator[None]:
        """Hold the host-wide ``pytest-full`` permit for the block.

        Every suite invocation in this module goes through here, so
        suite execution stays sequential across seats and coverage /
        sidecar publication happens under the same ownership as the run
        that produced it. Re-entrant within one runner (``impact`` may
        fall back to ``full``): ``flock`` would otherwise block this
        very process on its own second file descriptor.
        """

        if self._permit_depth:
            yield
            return
        self._permit_depth += 1
        try:
            with self.permits.acquire(
                PERMIT_CLASS,
                session_id=self.session_id,
                command=list(shlex.split(FULL_COMMAND)),
                timeout_seconds=self._full_timeout_seconds,
            ):
                if self._on_permit_acquired is not None:
                    self._on_permit_acquired()
                yield
        finally:
            self._permit_depth -= 1

    # -- identity / plan (read-only, never execute anything) --------

    def identity(self) -> Identity:
        return build_identity(self.repo_root, self.verifier, self.database)

    def _collect_nodes(
        self, extra: Sequence[str]
    ) -> tuple[tuple[str, ...], str | None]:
        argv = ("uv", "run", "pytest", "-q", "--collect-only", *extra)
        completed = self._run(
            list(argv),
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        if int(completed.returncode) != 0:
            return (), f"`{' '.join(argv)}` exited {completed.returncode}"
        nodes = tuple(
            sorted(
                line.strip()
                for line in output.splitlines()
                if "::" in line and not line.startswith((" ", "\t", "E", "<"))
            )
        )
        return nodes, None

    def _collection_state_key(self) -> str:
        measured = self.verifier._measured_bindings(self.repo_root)
        return collection_state_key(
            tree_hash=measured["tree_hash"],
            dirty_patch_hash=measured["dirty_patch_hash"],
            dependency_hash=measured["dependency_hash"],
            runner_fingerprint=measured["runner_fingerprint"],
            untracked_digest=_untracked_digest(self.repo_root),
            config_digest=_config_digest(self.repo_root),
            ignored_digest=_ignored_inputs_digest(self.repo_root),
        )

    def _reference_collection_count(self) -> int | None:
        """The node count the last USABLE (non-narrowed) collection
        measurement recorded for the CURRENT state, or ``None`` if
        nothing proved this state's collection yet. Used to bind the
        authoritative run's own completeness to a count nobody but a
        genuine collection probe could have produced (INFRA-315 third
        review round, C02)."""

        record = load_collection_cache(self.repo_root).get(self._collection_state_key())
        if record is None:
            return None
        try:
            return int(record["count"])
        except (KeyError, TypeError, ValueError):
            return None

    def _measure_collection(self) -> CollectionProof:
        """Measure the node ids pytest actually collects, twice: once
        under the EFFECTIVE configuration (what ``uv run pytest -q``
        would run) and once under a deliberately non-narrowed
        invocation (``-o addopts=`` plus the suite root explicitly, so
        neither a configured ``addopts`` nor ``testpaths`` can hide
        anything). They must agree -- otherwise the authorized command
        string does not establish a full collection, whatever the
        environment says.

        The agreed set is the collected-node identity: it contains the
        parametrized node ids themselves, so a case added through a
        module constant, an import or a generator changes it even
        though the decorator source did not. It is cached by state so
        that planning can read it without collecting."""

        reference_args: list[str] = ["-o", "addopts="]
        if (self.repo_root / "tests").is_dir():
            reference_args.append("tests")
        reference, error = self._collect_nodes(reference_args)
        if error is not None:
            return CollectionProof(UNMEASURED, 0, 0, False, error)
        if not reference:
            return CollectionProof(UNMEASURED, 0, 0, False, "no tests collected")
        effective, error = self._collect_nodes([])
        if error is not None:
            return CollectionProof(UNMEASURED, 0, 0, False, error)

        proof = CollectionProof(
            digest=hashlib.sha256("\x00".join(reference).encode("utf-8")).hexdigest(),
            count=len(reference),
            effective_count=len(effective),
            narrowed=effective != reference,
        )
        if proof.usable:
            record_collection(self.repo_root, self._collection_state_key(), proof)
        return proof

    def _ensure_collection(self) -> CollectionProof | None:
        """Measure the collected-node identity unless this exact state
        was already measured. Only non-narrowed measurements are ever
        cached, so a cache hit is itself the proof that the effective
        configuration collects the whole suite for this state."""

        if self.identity().collected_nodes_digest != UNMEASURED:
            return None
        return self._measure_collection()

    def _require_full_collection(self) -> None:
        proof = self._ensure_collection()
        if proof is not None and not proof.usable:
            raise GateRefused((proof.reason(),))

    def plan(self, changed: Sequence[str]) -> Plan:
        """Decide from whatever collection evidence an EXECUTION path
        (``seed``/``full``/``impact``) has already proven for the
        CURRENT state. Dry planning is purely observational: this
        method never runs pytest, never imports anything, and never
        writes the collection cache -- a state nothing has measured
        collection under yet reads as UNMEASURED, which ``build_plan``
        turns into a fail-closed full-suite reason rather than a
        reason to go measure it here (INFRA-315 third review round,
        C04 -- a prior version of this method measured collection
        itself on a cache miss, which made a `plan`-only caller run
        pytest)."""

        return build_plan(self.repo_root, self.verifier, self.database, changed)

    # -- pytest invocations (dev-loop feedback, not receipted) ------

    def _run_pytest(self, extra_args: Sequence[str]) -> PytestRun:
        argv = ("uv", "run", "pytest", "-q", *extra_args)
        started = time.monotonic()
        completed = self._run(
            list(argv),
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        duration = time.monotonic() - started
        combined = (completed.stdout or "") + (completed.stderr or "")
        return PytestRun(
            argv=argv,
            returncode=int(completed.returncode),
            duration_seconds=duration,
            test_counts=_verifier_parse_test_counts(combined),
        )

    def focused(self, test_file: str) -> PytestRun:
        """Builder loop step 1: the one named regression/test file,
        run on its own, still collecting testmon coverage data
        (``--testmon-noselect``: run everything given, never deselect,
        still write updated coverage) so later selection benefits.

        A successful run is ALSO a supported provenance transition
        (INFRA-315 fifth review round, C01): the starting baseline and
        coverage are captured immediately after acquiring the permit
        (never before -- there is nothing to revalidate against a
        snapshot taken before this caller could have been made to
        wait), so a run that genuinely started from trusted coverage
        gets its legitimate dependency update recorded, while one
        starting from already-untrusted coverage never does."""

        with self._permit():
            baseline_before = load_baseline(self.repo_root)
            facts_before = read_coverage_facts(self.repo_root)
            run = self._run_pytest([_SEED_PYTEST_ADDOPTS, test_file])
            if baseline_before is not None and run.returncode == 0:
                self._advance_baseline_provenance(baseline_before, facts_before)
            return run

    def impact(self, changed: Sequence[str]) -> ImpactOutcome:
        """Builder loop step 2: testmon selection expanded by the
        mandatory safety map, or a fail-closed fallback to the one
        authoritative full gate.

        Unlike ``plan``, this is an EXECUTION path: it may perform the
        one collection measurement ``plan`` itself is no longer
        allowed to, but only under the shared ``pytest-full`` permit,
        exactly like ``seed``/``full`` -- collection subprocesses are
        suite invocations too, and stay sequential across seats."""

        if self.identity().collected_nodes_digest == UNMEASURED:
            with self._permit():
                self._ensure_collection()
        current_plan = self.plan(changed)
        if current_plan.action == "full-suite":
            full_outcome = self.full()
            return ImpactOutcome(
                plan=current_plan, testmon=None, safety=None, full=full_outcome
            )

        with self._permit():
            # Re-validate immediately before using the selector
            # (INFRA-315 fifth review round, C01): this caller may
            # have WAITED for the permit above, and whatever changed
            # the evidence while it waited is not provable from a
            # plan/baseline snapshot taken before the wait began.
            # Fail closed to the full-suite path rather than trusting
            # it -- publication (via ``_advance_baseline_provenance``)
            # stays under this same custody too.
            reconfirmed_plan = self.plan(changed)
            if reconfirmed_plan.action == "full-suite":
                full_outcome = self.full()
                return ImpactOutcome(
                    plan=reconfirmed_plan, testmon=None, safety=None, full=full_outcome
                )
            baseline_before = load_baseline(self.repo_root)
            facts_before = read_coverage_facts(self.repo_root)

            testmon_run = self._run_pytest(["--testmon"])
            safety_run: PytestRun | None = None
            if reconfirmed_plan.safety_test_files:
                # Explicit paths appended alongside `--testmon` get
                # DESELECTED by testmon when they are unchanged
                # (verified empirically -- see
                # docs/infra-315-impact-testing.md) -- so the safety map
                # runs as its own sequential invocation with
                # `--testmon-noselect`, which never deselects an
                # explicit target and still records coverage for it.
                safety_run = self._run_pytest(
                    [_SEED_PYTEST_ADDOPTS, *reconfirmed_plan.safety_test_files]
                )
            if (
                baseline_before is not None
                and testmon_run.returncode == 0
                and (safety_run is None or safety_run.returncode == 0)
            ):
                self._advance_baseline_provenance(baseline_before, facts_before)
        return ImpactOutcome(
            plan=reconfirmed_plan, testmon=testmon_run, safety=safety_run, full=None
        )

    def _advance_baseline_provenance(
        self, baseline: Baseline, facts_before: CoverageFacts | None
    ) -> None:
        """After THIS module's own selective run (the one just finished
        under the permit above), record the coverage identity it
        produced as a PROVEN transition of the baseline -- but only
        when the run started from exactly the last-trusted digest.

        This is the "supported selective execution" evolution path
        (INFRA-315 fourth review round, C01): ``validate_baseline``
        rejects any coverage whose provenance this module never
        recorded, which would otherwise also reject the ordinary,
        legitimate case of testmon rewriting a re-executed test's
        dependency data. Requiring ``facts_before`` to already equal
        ``baseline.coverage_provenance_digest`` is what makes this
        safe rather than a laundering hole: a run that started from an
        already-untrusted (e.g. externally replaced) database can never
        advance the recorded digest, whatever it produces -- only a
        run this module itself witnessed starting from trusted
        coverage can move the baseline forward, one witnessed step at
        a time."""

        if (
            facts_before is None
            or facts_before.provenance_digest != baseline.coverage_provenance_digest
        ):
            return
        facts_after = read_coverage_facts(self.repo_root)
        if (
            facts_after is None
            or facts_after.environments != 1
            or facts_after.environment_digest != baseline.coverage_environment_digest
            or facts_after.tests_digest != baseline.coverage_tests_digest
            or facts_after.test_executions < baseline.coverage_test_executions
            or facts_after.provenance_digest == baseline.coverage_provenance_digest
        ):
            return
        save_baseline(
            self.repo_root,
            replace(
                baseline,
                coverage_provenance_digest=facts_after.provenance_digest,
                coverage_test_executions=facts_after.test_executions,
            ),
        )

    # -- the authoritative full gate ---------------------------------

    def _refuse_unbound_pytest_env(self) -> list[str]:
        return [
            f"{name}={os.environ[name]!r} is set: the authorized command's text "
            "alone cannot establish a full collection"
            for name in _PYTEST_ENV_VARS
            if os.environ.get(name)
        ]

    def _refuse_unbound_state(self) -> None:
        reasons = self._refuse_unbound_pytest_env()
        untracked = relevant_untracked(self.repo_root)
        if untracked:
            reasons.append(
                "untracked relevant inputs are bound by no receipt: "
                + ", ".join(untracked)
            )
        if reasons:
            raise GateRefused(reasons)

    def _reusable(self, identity: Identity) -> VerificationReceipt | None:
        """A fresh receipt whose run is ALSO known to have executed
        under exactly this identity and a full collection. A receipt
        with no recorded applicability is ambiguous, so it is not
        reused -- ambiguity costs a rerun, never a false pass."""

        receipt = self.verifier.find_fresh(
            self.repo_root, gate_id=GATE_ID, command=FULL_COMMAND
        )
        if receipt is None:
            return None
        record = load_attestations(self.repo_root).get(receipt.receipt_id)
        if record is None:
            return None
        if record.get("pytest_addopts", "") not in _FULL_COLLECTION_ADDOPTS:
            return None
        recorded_identity = {
            key: value
            for key, value in record.items()
            if key not in ("pytest_addopts", "coverage_provenance_digest")
        }
        if recorded_identity != identity.to_json():
            return None
        return receipt

    def _attest(
        self,
        receipt: VerificationReceipt,
        identity: Identity,
        execution: ExecutionProof,
        *,
        pytest_addopts: str = "",
    ) -> bool:
        """Record applicability only for a run that actually completed
        the whole suite green. Exit 0 with nothing collected (or with
        failures) is a partial execution, never a full-gate success --
        and so, now, is a green exit with a positive passing count
        whose own coverage bookkeeping shows fewer nodes were actually
        (re)executed than a non-narrowed collection probe found for
        this state (``execution.proven``; INFRA-315 third review
        round, C02)."""

        counts = receipt.test_counts
        if (
            receipt.exit_code != 0
            or counts.get("passed", 0) <= 0
            or counts.get("failed", 0)
            or counts.get("error", 0)
        ):
            return False
        if not execution.proven:
            return False
        facts = read_coverage_facts(self.repo_root)
        if facts is None:
            return False
        record_attestation(
            self.repo_root,
            receipt,
            identity,
            pytest_addopts=pytest_addopts,
            coverage_provenance_digest=facts.provenance_digest,
        )
        return True

    def _publish_baseline(
        self,
        receipt: VerificationReceipt,
        identity: Identity,
        *,
        expected_provenance: str | None = None,
    ) -> tuple[Baseline | None, tuple[str, ...]]:
        """Turn a green, fully-collected authoritative run into the
        selection baseline, once its coverage proves complete. Shared
        by ``seed`` and ``full`` so one authoritative suite serves both
        entry points whichever order they are called in.

        ``expected_provenance``, when given, is the coverage provenance
        digest recorded at attestation time for ``receipt`` -- the one
        moment that receipt's coverage was known-good. Passing it means
        this call is ADOPTING a receipt from a run that already
        happened (``seed``'s reuse of a fresh ``full`` receipt), not
        publishing the coverage a run just produced: the current
        ``.testmondata`` must reprove it still matches, or this refuses
        rather than re-blessing whatever is on disk now (INFRA-315
        third review round, C01) -- a receipt being reusable is a fact
        about the CODE identity a receipt binds, never proof about
        coverage collected in a separate, unwitnessed step since."""

        facts = read_coverage_facts(self.repo_root)
        if facts is None:
            return None, ("coverage evidence missing or unreadable after the run",)
        if facts.environments != 1:
            return None, (
                f"coverage evidence ambiguous: {facts.environments} testmon "
                "environments recorded",
            )
        passed = receipt.test_counts.get("passed", 0)
        if facts.test_executions < passed:
            return None, (
                "coverage evidence incomplete: "
                f"{facts.test_executions} test executions recorded for "
                f"{passed} passing tests",
            )
        foreign = [
            name for name in facts.test_files if name not in set(identity.test_files)
        ]
        if foreign:
            return None, (
                "coverage evidence foreign: recorded tests that are not test "
                "files in this checkout: " + ", ".join(foreign[:5]),
            )
        if (
            expected_provenance is not None
            and facts.provenance_digest != expected_provenance
        ):
            return None, (
                "coverage evidence provenance mismatch: current coverage does "
                "not match the recorded authoritative run for this receipt; "
                "reject reuse and regenerate",
            )
        baseline = Baseline(
            schema_version=BASELINE_SCHEMA_VERSION,
            seeding_sha=identity.candidate_sha,
            seeding_tree_hash=identity.tree_hash,
            receipt_id=receipt.receipt_id,
            dependency_hash=identity.dependency_hash,
            runner_fingerprint=identity.runner_fingerprint,
            runtime_generation=identity.runtime_generation,
            migrations_digest=identity.migrations_digest,
            config_digest=identity.config_digest,
            test_files=identity.test_files,
            collection_digest=identity.collection_digest,
            collected_nodes_digest=identity.collected_nodes_digest,
            untracked_digest=identity.untracked_digest,
            coverage_environment_digest=facts.environment_digest,
            coverage_tests_digest=facts.tests_digest,
            coverage_test_executions=facts.test_executions,
            coverage_provenance_digest=facts.provenance_digest,
            pytest_addopts=_SEED_PYTEST_ADDOPTS,
            seeded_at=self._now().isoformat(),
        )
        save_baseline(self.repo_root, baseline)
        return baseline, ()

    def _run_authoritative_suite(self) -> tuple[VerificationReceipt, ExecutionProof]:
        """The ONE authoritative suite: the byte-identical authorized
        command, with testmon collection switched on for that
        subprocess only through an explicit environment (every test
        still runs; ``--testmon-noselect`` deselects nothing, and is
        the one value ``Verifier`` itself accepts for an authorized
        gate). Collecting here is what lets the final gate and the
        selection baseline share a single run.

        Also proves what actually executed: a snapshot of testmon's
        own per-node bookkeeping taken immediately before and after
        this one subprocess, compared against the reference collection
        count already proven for this state (INFRA-315 third review
        round, C02)."""

        reference_count = self._reference_collection_count()
        before = _execution_rows(self.repo_root)
        receipt = self.verifier.run_verified(
            self.repo_root,
            gate_id=GATE_ID,
            command=FULL_COMMAND,
            env=_seeding_env(),
        )
        after = _execution_rows(self.repo_root)
        return receipt, _execution_completeness(reference_count, before, after)

    def seed(self) -> SeedOutcome:
        """Seed (or reseed) the baseline from ONE green full-suite run
        under the shared permit.

        Evidence-aware in both directions: a baseline already seeded at
        exactly this commit that still validates is reused, and so is a
        fresh authoritative receipt that applies to this identity (the
        gate collects coverage as it runs, so a ``full`` that already
        happened at this SHA is adopted instead of rerun). Only when
        neither exists is the suite run, and then the old sidecar is
        dropped FIRST -- the run overwrites the coverage it describes,
        so a failed, crashed or interrupted reseed leaves no baseline
        rather than an apparently valid one."""

        refusals = self._refuse_unbound_pytest_env()
        if refusals:
            raise GateRefused(refusals)
        self._require_full_collection()

        with self._permit():
            identity = self.identity()
            existing = load_baseline(self.repo_root)
            if (
                existing is not None
                and existing.seeding_sha == identity.candidate_sha
                and not validate_baseline(
                    self.repo_root, self.verifier, identity, existing
                )
            ):
                # ``validate_baseline`` alone is not enough to skip a
                # run here: it deliberately tolerates coverage that
                # legitimately evolved (a selective rerun updates the
                # rows of the tests it re-executed) so ordinary
                # SELECTION keeps working across code changes. Reusing
                # the recorded receipt WITHOUT running anything is a
                # stronger claim than that -- it asserts today's
                # ``.testmondata`` still IS the exact coverage the last
                # authoritative run produced -- so it is checked
                # against that run's own recorded provenance
                # (INFRA-315 third review round, C01).
                current = read_coverage_facts(self.repo_root)
                if (
                    current is not None
                    and current.provenance_digest == existing.coverage_provenance_digest
                ):
                    return SeedOutcome(
                        receipt=self.verifier.get(existing.receipt_id),
                        baseline=existing,
                        seeded=True,
                        reused=True,
                    )

            # A full gate that already ran at this identity collected
            # the coverage too: adopt it rather than run a second
            # authoritative suite for the same SHA -- but only if the
            # coverage on disk right now still proves it is that same
            # run's coverage (INFRA-315 third review round, C01): a
            # receipt being reusable is a code-identity fact, never
            # proof that nothing touched ``.testmondata`` since.
            applicable = self._reusable(identity)
            if applicable is not None:
                record = load_attestations(self.repo_root).get(
                    applicable.receipt_id, {}
                )
                adopted, _ = self._publish_baseline(
                    applicable,
                    identity,
                    expected_provenance=str(
                        record.get("coverage_provenance_digest", "")
                    ),
                )
                if adopted is not None:
                    return SeedOutcome(
                        receipt=applicable,
                        baseline=adopted,
                        seeded=True,
                        reused=True,
                    )

            invalidate_baseline(self.repo_root)
            receipt, execution = self._run_authoritative_suite()
            if receipt.exit_code != 0:
                return SeedOutcome(
                    receipt=receipt,
                    baseline=None,
                    seeded=False,
                    reasons=(
                        "seeding run was not green: fix the suite and seed again",
                    ),
                )

            after = self.identity()
            if after != identity:
                return SeedOutcome(
                    receipt=receipt,
                    baseline=None,
                    seeded=False,
                    reasons=(
                        "identity changed during seeding: the coverage just "
                        "collected does not describe any single state",
                    ),
                )

            # Require proven actual-execution completeness BEFORE
            # publishing anything: a green exit and a positive passing
            # count are not enough (see ``_attest``) -- a run a tracked
            # conftest hook narrowed during execution but not during
            # either collect-only probe must never become a selectable
            # baseline (INFRA-315 fourth review round, C02). Publishing
            # first and then ignoring a failed attestation, as this did
            # before, left exactly that narrowed run selectable.
            attested = self._attest(
                receipt, after, execution, pytest_addopts=_SEED_PYTEST_ADDOPTS
            )
            if not attested:
                return SeedOutcome(
                    receipt=receipt,
                    baseline=None,
                    seeded=False,
                    reasons=(
                        "seeding run did not prove complete execution: refusing "
                        "to publish a baseline from unproven coverage",
                    ),
                )
            baseline, reasons = self._publish_baseline(receipt, after)
            if baseline is None:
                return SeedOutcome(
                    receipt=receipt, baseline=None, seeded=False, reasons=reasons
                )
            return SeedOutcome(receipt=receipt, baseline=baseline, seeded=True)

    def full(self) -> FullOutcome:
        """The final gate: reuse evidence that provably applies to THIS
        candidate state, otherwise run the authorized command exactly
        once under the host-wide permit.

        Reuse requires both halves: a receipt ``Verifier.find_fresh``
        still calls fresh (tree, dirty patch, dependencies, runner,
        green exit, authorized command) AND a recorded applicability
        for the richer identity a receipt cannot carry -- the candidate
        SHA itself, the active runtime generation, migrations, config /
        prompt / template inputs, collection identity, the collected
        node ids, untracked inputs, and the effective pytest options.
        Either half missing or mismatched means the mismatched receipt
        is never returned: the gate runs again.

        Before anything runs, the effective collection is proved
        complete (see ``_measure_collection``); after it runs, the
        identity is re-measured before anything is published; and the
        run's coverage is published as the selection baseline, so a
        later ``seed`` at this SHA adopts this suite instead of running
        a second one."""

        self._refuse_unbound_state()
        self._require_full_collection()

        identity = self.identity()
        existing = self._reusable(identity)
        if existing is not None:
            return FullOutcome(
                receipt=existing, reused=True, waited_for_permit=False, attested=True
            )

        with self._permit():
            before = self.identity()
            reconfirmed = self._reusable(before)
            if reconfirmed is not None:
                return FullOutcome(
                    receipt=reconfirmed,
                    reused=True,
                    waited_for_permit=True,
                    attested=True,
                )
            receipt, execution = self._run_authoritative_suite()
            after = self.identity()
            if after != before:
                raise GateRefused(
                    (
                        "identity changed during the full gate: the run does not "
                        "describe the current candidate state",
                    )
                )
            attested = self._attest(
                receipt, after, execution, pytest_addopts=_SEED_PYTEST_ADDOPTS
            )
            if attested:
                self._publish_baseline(receipt, after)
        return FullOutcome(
            receipt=receipt, reused=False, waited_for_permit=False, attested=attested
        )


# --------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------


def _print(payload: dict[str, Any], *, json_output: bool, human: str) -> None:
    if json_output:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(human)


def _default_state_dir() -> Path:
    return Path.home() / ".local" / "share" / "hermes-orchestrator"


def _build_runner(args: argparse.Namespace) -> ImpactRunner:
    repo_root = args.repo_root.expanduser().resolve()
    state_dir = (args.state_dir or _default_state_dir()).expanduser().resolve()
    database = Database.open(state_dir / "state.db")
    verifier = Verifier(database, events=EventStore(database), state_dir=state_dir)
    permits = CommandPermits(state_dir / "permits")
    session_id = args.session or os.environ.get("CLAUDE_SESSION_ID") or "hermes-impact"
    return ImpactRunner(
        repo_root,
        verifier=verifier,
        database=database,
        permits=permits,
        session_id=session_id,
        full_timeout_seconds=args.permit_timeout,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hermes-impact",
        description=(
            "Impact-driven Python test selection and SHA-bound evidence "
            "reuse (INFRA-315)."
        ),
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help=(
            "Harness state directory used for verification receipts and "
            "the runtime_activations generation lookup; defaults to "
            "~/.local/share/hermes-orchestrator."
        ),
    )
    parser.add_argument("--session", default=None)
    parser.add_argument(
        "--permit-timeout",
        type=float,
        default=None,
        help="seconds to wait for the pytest-full permit (default: wait indefinitely)",
    )
    parser.add_argument("--json", action="store_true")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("identity", help="print the environment identity")
    subparsers.add_parser(
        "seed", help="seed/validate the baseline from ONE green full run"
    )
    focused_parser = subparsers.add_parser(
        "focused", help="run one named regression/test file first"
    )
    focused_parser.add_argument("--test", required=True)
    impact_parser = subparsers.add_parser(
        "impact", help="impact-selected tests plus the mandatory safety map"
    )
    impact_parser.add_argument("--changed", nargs="+", required=True)
    subparsers.add_parser(
        "full", help="the final full gate: reuse a fresh receipt or run once"
    )
    plan_parser = subparsers.add_parser(
        "plan",
        help="dry run: print what would run and why, including fail-closed reasons",
    )
    plan_parser.add_argument("--changed", nargs="+", default=())

    args = parser.parse_args(argv)
    runner = _build_runner(args)

    if args.command == "identity":
        identity = runner.identity()
        _print(
            identity.to_json(),
            json_output=args.json,
            human=f"candidate_sha={identity.candidate_sha} "
            f"dependency_hash={identity.dependency_hash[:12]} "
            f"runtime_generation={identity.runtime_generation}",
        )
        return 0

    if args.command == "plan":
        computed_plan = runner.plan(args.changed)
        _print(
            computed_plan.to_json(),
            json_output=args.json,
            human=f"plan: {computed_plan.action}"
            + (
                f" ({'; '.join(computed_plan.reasons)})"
                if computed_plan.reasons
                else f" safety_classes={list(computed_plan.safety_classes)}"
            ),
        )
        return 0

    try:
        if args.command == "seed":
            seed_outcome = runner.seed()
            _print(
                seed_outcome.to_json(),
                json_output=args.json,
                human=f"seed: receipt={seed_outcome.receipt.receipt_id} "
                f"exit={seed_outcome.receipt.exit_code} "
                f"seeded={seed_outcome.seeded} reused={seed_outcome.reused}"
                + (
                    f" ({'; '.join(seed_outcome.reasons)})"
                    if seed_outcome.reasons
                    else ""
                ),
            )
            return 0 if seed_outcome.seeded else 1

        if args.command == "focused":
            run = runner.focused(args.test)
            _print(
                run.to_json(),
                json_output=args.json,
                human=f"focused: exit={run.returncode} "
                f"duration={run.duration_seconds:.2f}s counts={run.test_counts}",
            )
            return run.returncode

        if args.command == "impact":
            outcome = runner.impact(args.changed)
            _print(
                outcome.to_json(),
                json_output=args.json,
                human=f"impact: plan={outcome.plan.action} "
                f"safety_classes={list(outcome.plan.safety_classes)}",
            )
            if outcome.full is not None:
                return 0 if outcome.full.receipt.exit_code == 0 else 1
            codes = [
                run.returncode
                for run in (outcome.testmon, outcome.safety)
                if run is not None
            ]
            return 0 if all(code == 0 for code in codes) else 1

        if args.command == "full":
            full_outcome = runner.full()
            _print(
                full_outcome.to_json(),
                json_output=args.json,
                human=f"full: receipt={full_outcome.receipt.receipt_id} "
                f"exit={full_outcome.receipt.exit_code} "
                f"reused={full_outcome.reused} "
                f"attested={full_outcome.attested}",
            )
            return 0 if full_outcome.receipt.exit_code == 0 else 1
    except PermitTimeout as timeout:
        _print(
            {"error": str(timeout)},
            json_output=args.json,
            human=f"{args.command}: {timeout}",
        )
        return 2
    except GateRefused as refused:
        _print(
            {"error": str(refused), "reasons": list(refused.reasons)},
            json_output=args.json,
            human=f"{args.command}: refused: {refused}",
        )
        return 2

    parser.error(f"unknown command {args.command!r}")
    return 2  # pragma: no cover - argparse exits before this


if __name__ == "__main__":
    sys.exit(main())

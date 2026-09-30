#!/usr/bin/env python3
"""INFRA-394 Stage 0: deterministic Hermes-naming occurrence inventory.

Regenerates the machine-readable half of
``docs/infra-394-harness-rename-inventory.md``: a set of named
"occurrence classes" over the repository, each backed by an explicit file
glob and a regular expression, counted deterministically (sorted file
order, no environment-dependent input).

Usage:
    python3 tools/harness_rename_inventory.py            # (re)write the baseline JSON
    python3 tools/harness_rename_inventory.py --check    # fail if any class grew

``--check`` compares the freshly computed counts against the committed
``docs/infra-394-harness-rename-baseline.json`` and fails (exit 1) if any
class's occurrence count went UP. Counts are allowed to shrink or hold
steady -- that is the point: later rename stages prove they are shrinking
the Hermes-naming footprint by making this check pass while the class
counts they targeted go down. The keep-list classes (the ``hermes``
runtime adapter, "Hermes Agent", third-party links) are tracked the same
way; growth there is not expected either and is worth a human look.

Stdlib only. No renames are performed by this script.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO_ROOT / "docs" / "infra-394-harness-rename-baseline.json"

# Directories never walked, anywhere in the tree.
EXCLUDE_DIR_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "dist",
    "build",
}

# Files this script itself owns, excluded from every scan so the inventory
# never counts its own class names/regexes/output as "occurrences", and so
# re-running the script after it edits the baseline does not move the
# baseline it is about to compare against.
SELF_PATHS = {
    Path("tools/harness_rename_inventory.py"),
    Path("docs/infra-394-harness-rename-inventory.md"),
    Path("docs/infra-394-harness-rename-baseline.json"),
}

# The rename's own documents, by prefix. A stage's notes (e.g.
# ``docs/infra-394-stage3-notes.md``) exist to say which names moved,
# which stayed and why, so they necessarily spell BOTH spellings of
# everything they describe. Counting them makes the metric lie in the
# same way counting this script would: the footprint would appear to
# grow every time a stage explains itself. Same rule as SELF_PATHS,
# applied to the whole ``infra-394-`` family so later stages need no
# edit here.
SELF_DOC_PREFIX = "infra-394-"


def _is_excluded(path: Path) -> bool:
    rel = path.relative_to(REPO_ROOT)
    if rel in SELF_PATHS:
        return True
    if rel.parent == Path("docs") and rel.name.startswith(SELF_DOC_PREFIX):
        return True
    return any(part in EXCLUDE_DIR_NAMES for part in rel.parts)


def _resolve(patterns: Iterable[str]) -> list[Path]:
    """Expand glob patterns (relative to REPO_ROOT) into a sorted, deduped,
    excluded-dir-filtered list of existing files."""
    found: set[Path] = set()
    for pattern in patterns:
        for path in REPO_ROOT.glob(pattern):
            if path.is_file() and not _is_excluded(path):
                found.add(path)
    return sorted(found)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


@dataclass(frozen=True)
class OccurrenceClass:
    name: str
    stage: str
    description: str
    globs: tuple[str, ...]
    pattern: str
    ignore_case: bool = False
    # Whether ``--check`` fails when this class grows. Every class is
    # gated except the stage-5 package import sites: those count each
    # ``hermes_orchestrator`` import in the tree, so ANY change that adds
    # a module import grows them (main grew them by hundreds between
    # this inventory and INFRA-394 stage 1), and stage 5 renames all of
    # them in one pass. Gating them would make the check unsatisfiable
    # for ordinary development without measuring naming at all; they are
    # still counted, reported, and written to the baseline.
    gated: bool = True

    def compiled(self) -> re.Pattern[str]:
        flags = re.IGNORECASE if self.ignore_case else 0
        return re.compile(self.pattern, flags)

    def count(self) -> tuple[int, int]:
        """Return (occurrences, files_matched)."""
        regex = self.compiled()
        occurrences = 0
        files_matched = 0
        for path in _resolve(self.globs):
            text = _read_text(path)
            if text is None:
                continue
            hits = len(regex.findall(text))
            if hits:
                occurrences += hits
                files_matched += 1
        return occurrences, files_matched


# ---------------------------------------------------------------------------
# Occurrence classes. Each maps to one of the five migration stages from
# INFRA-394, plus a "keep" bucket for names the issue says must NOT change.
# Kept deliberately coarse (file-glob + regex, no AST/semantic parsing) so
# the script stays small, stdlib-only, and fast; docs/infra-394-harness-
# rename-inventory.md carries the human classification and nuance this
# regex grain cannot express (e.g. a single file mixing prose to migrate
# with a keep-list phrase).
# ---------------------------------------------------------------------------

CLASSES: tuple[OccurrenceClass, ...] = (
    # --- Stage 1: prose and presentation ---
    OccurrenceClass(
        "stage1_docs_prose",
        "1-prose",
        "case-insensitive 'hermes' in docs/**",
        ("docs/**/*.md", "docs/**/*.json"),
        r"hermes",
        ignore_case=True,
    ),
    OccurrenceClass(
        "stage1_readme_notice",
        "1-prose",
        "case-insensitive 'hermes' in README.md / NOTICE",
        ("README.md", "NOTICE"),
        r"hermes",
        ignore_case=True,
    ),
    OccurrenceClass(
        "stage1_prompts_prose",
        "1-prose",
        "case-insensitive 'hermes' in prompts/**/*.md",
        ("prompts/**/*.md",),
        r"hermes",
        ignore_case=True,
    ),
    OccurrenceClass(
        "stage1_config_examples",
        "1-prose",
        "case-insensitive 'hermes' in config/**/*.yaml",
        ("config/**/*.yaml",),
        r"hermes",
        ignore_case=True,
    ),
    # --- Stage 3: command surface ---
    OccurrenceClass(
        "stage3_pyproject_entrypoints",
        "3-command",
        "console-script / distribution names in pyproject.toml",
        ("pyproject.toml",),
        r"hermes-orchestrator|hermes-impact",
    ),
    OccurrenceClass(
        "stage3_hermes_command_surface_src",
        "3-command",
        "'hermes-command' intent surface and hermes_tools references in src/",
        ("src/**/*.py",),
        r"hermes-command|hermes_tools",
    ),
    OccurrenceClass(
        "stage3_mcp_control_channel",
        "3-command",
        "hermes-control MCP server naming (excludes package-lock.json)",
        (
            "channels/hermes-control/*.json",
            "channels/hermes-control/src/*.ts",
            "channels/hermes-control/test/*.ts",
            "channels/hermes-control/PROTOCOL.md",
        ),
        r"hermes",
        ignore_case=True,
    ),
    OccurrenceClass(
        "stage3_env_vars_src",
        "3-command",
        "HERMES_* environment/config identifiers in src/",
        ("src/**/*.py",),
        r"HERMES_[A-Z0-9_]+",
    ),
    OccurrenceClass(
        "stage3_env_vars_tests",
        "3-command",
        "HERMES_* environment/config identifiers in tests/",
        ("tests/**/*.py",),
        r"HERMES_[A-Z0-9_]+",
    ),
    OccurrenceClass(
        "stage3_env_vars_config",
        "3-command",
        "HERMES_* environment/config identifiers in config/",
        ("config/**/*.yaml",),
        r"HERMES_[A-Z0-9_]+",
    ),
    OccurrenceClass(
        "stage3_hooks_and_launchd",
        "3-command",
        "hook install / launchd deploy naming",
        (
            "src/hermes_orchestrator/hook_install.py",
            "src/hermes_orchestrator/deploy/*.py",
        ),
        r"hermes",
        ignore_case=True,
    ),
    OccurrenceClass(
        "stage3_cmux_markers",
        "3-command",
        "cmux surface markers naming the orchestrator ('hermes-orch...')",
        ("src/hermes_orchestrator/cmux*.py",),
        r"hermes-orch\w*",
    ),
    # --- Stage 4: durable protocol constants ---
    OccurrenceClass(
        "stage4_kind_literals_migrations",
        "4-durable",
        "HERMES_*_READY kind literals in migration CHECK constraints",
        ("src/hermes_orchestrator/migrations/*.sql",),
        r"HERMES_(CORRECTION_READY|WORK_READY|ASSIGNMENT_READY|CONTROL_READY)",
    ),
    OccurrenceClass(
        "stage4_kind_literals_src",
        "4-durable",
        "HERMES_*_READY kind literals in src/ (constant defs + comparisons)",
        ("src/**/*.py",),
        r"HERMES_(CORRECTION_READY|WORK_READY|ASSIGNMENT_READY|CONTROL_READY)",
    ),
    OccurrenceClass(
        "stage4_kind_literals_tests",
        "4-durable",
        "HERMES_*_READY kind literals in tests/",
        ("tests/**/*.py",),
        r"HERMES_(CORRECTION_READY|WORK_READY|ASSIGNMENT_READY|CONTROL_READY)",
    ),
    OccurrenceClass(
        "stage4_actor_strings",
        "4-durable",
        "journaled actor='hermes' event-history literals in src/",
        ("src/**/*.py",),
        r'actor\s*=\s*"hermes"',
    ),
    # --- Stage 5: package, distribution, paths ---
    OccurrenceClass(
        "stage5_package_import_sites_src",
        "5-package",
        "'hermes_orchestrator' package import/reference sites in src/",
        ("src/**/*.py",),
        r"hermes_orchestrator",
        gated=False,
    ),
    OccurrenceClass(
        "stage5_package_import_sites_tests",
        "5-package",
        "'hermes_orchestrator' package import/reference sites in tests/",
        ("tests/**/*.py",),
        r"hermes_orchestrator",
        gated=False,
    ),
    OccurrenceClass(
        "stage5_state_dir_path",
        "5-package",
        "literal '~/.local/share/hermes-orchestrator' state dir path",
        ("**/*.py", "**/*.md", "**/*.sh"),
        r"\.local/share/hermes-orchestrator",
    ),
    OccurrenceClass(
        "stage5_issue_worktree_pattern",
        "5-package",
        "literal 'hermes-orchestrator-issue-' worktree naming (mostly historical docs)",
        ("**/*.py", "**/*.md"),
        r"hermes-orchestrator-issue-",
    ),
    OccurrenceClass(
        "stage5_distribution_name",
        "5-package",
        "PyPI/setuptools distribution name in pyproject.toml",
        ("pyproject.toml",),
        r"hermes-orchestrator",
    ),
    # --- Keep list: must NOT be renamed by this issue ---
    OccurrenceClass(
        "keep_runtime_adapter_value",
        "keep",
        "runtime adapter value 'hermes' in role_bindings/role_topology",
        (
            "src/hermes_orchestrator/role_bindings.py",
            "src/hermes_orchestrator/role_topology.py",
        ),
        r'"hermes"',
    ),
    OccurrenceClass(
        "keep_hermes_agent_phrase",
        "keep",
        "'Hermes Agent' product phrase (the third-party runtime CLI)",
        ("**/*.py", "**/*.md"),
        r"Hermes Agent",
    ),
    OccurrenceClass(
        "keep_hermes_chat_command",
        "keep",
        "'hermes chat' pane/session command (the third-party CLI's own verb)",
        ("**/*.py", "**/*.md"),
        r"hermes chat",
    ),
    OccurrenceClass(
        "keep_third_party_link",
        "keep",
        "third-party Nous Research Hermes Agent repository link",
        ("README.md",),
        r"NousResearch/hermes-agent",
    ),
)


def compute() -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for occurrence_class in CLASSES:
        occurrences, files_matched = occurrence_class.count()
        result[occurrence_class.name] = {
            "stage": occurrence_class.stage,
            "description": occurrence_class.description,
            "occurrences": occurrences,
            "files_matched": files_matched,
            "gated": occurrence_class.gated,
        }
    return result


def _print_table(counts: dict[str, dict[str, object]]) -> None:
    width = max(len(name) for name in counts)
    print(f"{'class':{width}}  stage      occurrences  files")
    for name, data in counts.items():
        print(
            f"{name:{width}}  {data['stage']:<9}  "
            f"{data['occurrences']:>11}  {data['files_matched']:>5}"
        )


def write_baseline(counts: dict[str, dict[str, object]]) -> None:
    payload = {
        "_comment": (
            "Generated by tools/harness_rename_inventory.py. Do not hand-edit. "
            "Regenerate with `python3 tools/harness_rename_inventory.py`."
        ),
        "classes": counts,
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def check(counts: dict[str, dict[str, object]]) -> int:
    if not BASELINE_PATH.exists():
        print(
            f"error: no committed baseline at {BASELINE_PATH}; "
            "run without --check first to create one.",
            file=sys.stderr,
        )
        return 1
    baseline = json.loads(BASELINE_PATH.read_text())
    baseline_classes = baseline.get("classes", {})
    regressions = []
    informational = []
    for name, data in counts.items():
        old = baseline_classes.get(name)
        if old is None:
            # A brand-new class isn't a regression; it has no prior count
            # to have grown past.
            continue
        old_count = old["occurrences"]
        new_count = data["occurrences"]
        if new_count > old_count:
            if data.get("gated", True):
                regressions.append((name, old_count, new_count))
            else:
                informational.append((name, old_count, new_count))
    if informational:
        print("note: ungated classes grew (reported, never a failure):")
        for name, old_count, new_count in informational:
            print(f"  {name}: {old_count} -> {new_count}")
    removed = sorted(set(baseline_classes) - set(counts))
    if regressions:
        print("FAIL: occurrence classes grew versus the committed baseline:")
        for name, old_count, new_count in regressions:
            print(f"  {name}: {old_count} -> {new_count}")
    if removed:
        print(
            "note: classes present in the baseline but not produced this run "
            f"(renamed/removed in the script, not a growth failure): {removed}"
        )
    if regressions:
        return 1
    print("OK: no occurrence class grew versus the committed baseline.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare against the committed baseline and fail on growth "
        "instead of rewriting it",
    )
    args = parser.parse_args(argv)

    counts = compute()
    _print_table(counts)

    if args.check:
        return check(counts)

    write_baseline(counts)
    print(f"\nwrote {BASELINE_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

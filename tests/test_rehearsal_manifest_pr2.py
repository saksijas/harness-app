"""INFRA-605 slice B: the lifted PR2 rehearsal manifest.

``config/rehearsals/pr2.yaml`` is PR2's ``phase-keys.ts`` closures lifted
into the manifest schema. These tests pin its shape (38 phases, one owner
for the migrations, the pinned milestone set, the client-regeneration
hook) and drive ``tools rehearse plan`` through the real CLI on a tmp
tree shaped like PR2 -- every closure entry materialised, no database and
no PR2 checkout.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.rehearsal import (
    COMPANIONS_ENTRY,
    applied_digest,
    canonical_applied,
)
from hermes_orchestrator.rehearsal_manifest import (
    RehearsalManifest,
    load_manifest,
)

MANIFEST = Path(__file__).resolve().parents[1] / "config" / "rehearsals" / "pr2.yaml"
ISSUE = "ENG-605"

PHASE_NAMES = (
    "restore-stage",
    "skip-eligibility-cutover-before-schema",
    "roster-rewrite",
    "dscr-rate-curves",
    "reconcile-workos",
    "remove-notification-subscriptions",
    "hydrate-loan-config-product-scopes",
    "hydrate-relational-config-versions",
    "hydrate-exact-product-configs",
    "restamp-sizer-version-hashes",
    "migrate-dscr-generic-program",
    "migrate-dscr-custom-adjustment-legs",
    "migrate-bridge-generic-program",
    "migrate-sizer-input-options",
    "verify-sizer-availability",
    "hydrate-source-owner-hashes-final",
    "hydrate-loan-config-product-scopes-final",
    "receipt-bundle-backfill",
    "rewrite-recorded-bridge-requests",
    "offer-model-conversion-apply",
    "offer-model-conversion-verify",
    "hydrate-offer-document-artifacts",
    "verify-offer-document-artifacts",
    "convert-stored-offer-identity",
    "verify-futures-availability",
    "verify-sizer-assembly",
    "verify-head-references",
    "verify-multibox-assignment-cutover",
    "lock-receipt-backfill",
    "lock-receipt-rebuild",
    "migrate-bridge-config-by-path",
    "migrate-lock-extension-in-place",
    "migrate-dscr-cashout-ctc-fee-sign",
    "migrate-ellington-dscr-amortizing-denominator",
    "migrate-dscr-self-serve-display-origination",
    "migrate-dscr-run-raw-price",
    "verify-active-locks",
    "verify-no-default-na-scope-tables",
)
PINNED = (1, 5, 10, 15, 18, 22, 27, 31)


@pytest.fixture(scope="module")
def manifest() -> RehearsalManifest:
    return load_manifest(MANIFEST).manifest


def test_loads_with_38_phases_in_order(manifest: RehearsalManifest) -> None:
    assert tuple(phase.name for phase in manifest.phases) == PHASE_NAMES
    assert len(manifest.phases) == 38
    for phase in manifest.phases[1:]:
        assert phase.argv[:2] == ("pnpm", "run")
        assert phase.argv[2].startswith("db:")
    assert manifest.phases[0].argv == ("sh", "scripts/hydrate-from-stage.sh")
    assert all(phase.cwd == "packages/database" for phase in manifest.phases)


def test_store_and_budget_are_the_operator_defaults(
    manifest: RehearsalManifest,
) -> None:
    assert manifest.store.backend == "postgres-template"
    assert manifest.store.namespace == "jo_pr2h"
    assert manifest.store.connection_env == "DATABASE_URL"
    budget = manifest.budget
    assert (budget.max_total_gib, budget.min_free_gib, budget.keep_last) == (60, 40, 4)


def test_prisma_migrations_is_owned_by_restore_stage_only(
    manifest: RehearsalManifest,
) -> None:
    owners = [phase.name for phase in manifest.phases if phase.inputs.append_only]
    assert owners == ["restore-stage"]
    assert manifest.phases[0].inputs.append_only == ("prisma_migrations",)
    assert manifest.owner_index("prisma_migrations") == 0
    assert set(manifest.append_only) == {"prisma_migrations"}
    # The directory moved out of every closure into the append-only set.
    migrations = manifest.append_only["prisma_migrations"].tree
    assert migrations == "packages/database/prisma/migrations"
    for phase in manifest.phases:
        assert not any(entry.startswith(migrations) for entry in phase.inputs.tree), (
            phase.name
        )


def test_pinned_milestones_and_final_phase(manifest: RehearsalManifest) -> None:
    pinned = tuple(
        index for index, phase in enumerate(manifest.phases, 1) if phase.milestone
    )
    assert pinned == PINNED
    assert [phase.name for phase in manifest.phases if phase.final] == [
        "verify-no-default-na-scope-tables"
    ]
    assert manifest.phases[-1].final


def test_client_regeneration_hook_is_on_the_generating_phase(
    manifest: RehearsalManifest,
) -> None:
    assert manifest.hooks["generate-client"].argv == (
        "pnpm",
        "--filter",
        "@jo/database",
        "run",
        "db:generate:types",
    )
    hooked = [phase.name for phase in manifest.phases if phase.after]
    assert hooked == ["skip-eligibility-cutover-before-schema"]
    assert manifest.phases[1].after == ("generate-client",)
    # The tail apply is followed by the same regeneration.
    assert manifest.append_only["prisma_migrations"].then == (
        manifest.hooks["generate-client"].argv,
    )


def test_a_phase_naming_an_undeclared_hook_is_refused(tmp_path: Path) -> None:
    from hermes_orchestrator.rehearsal_manifest import RehearsalRefused

    text = MANIFEST.read_text(encoding="utf-8").replace(
        "after: [generate-client]", "after: [regen-client]"
    )
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(RehearsalRefused) as refused:
        load_manifest(path)
    assert refused.value.code == "rehearsal_manifest_invalid"
    assert "undeclared hook" in refused.value.detail


def _materialise(root: Path, entry: str) -> None:
    """A file when the last segment has an extension, else a directory
    holding one file."""

    target = root / entry
    if "." in target.name:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"// {entry} v1\n", encoding="utf-8")
    else:
        target.mkdir(parents=True, exist_ok=True)
        (target / "index.ts").write_text(f"// {entry} v1\n", encoding="utf-8")


@pytest.fixture
def checkout(tmp_path: Path, manifest: RehearsalManifest) -> Path:
    root = tmp_path / "jo-loans-issue-ENG-605"
    root.mkdir()
    entries = set(manifest.envelope.tree)
    for phase in manifest.phases:
        entries.update(phase.inputs.tree)
    for entry in sorted(entries):
        _materialise(root, entry)
    migrations = root / "packages/database/prisma/migrations"
    for name in ("20260901000000_init", "20260915000000_rates"):
        (migrations / name).mkdir(parents=True)
        (migrations / name / "migration.sql").write_text("select 1;\n")
    (migrations / "migration_lock.toml").write_text('provider = "postgresql"\n')
    (root / "base.dump.sha256").write_text("ab" * 32 + "  base.dump\n")
    return root


@pytest.fixture
def local_manifest(tmp_path: Path) -> Path:
    """pr2.yaml with the operator's dump paths and host tools swapped for
    the fixture's: the closures, phases and hooks are untouched."""

    text = MANIFEST.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^  path: .*dump$", "  path: /nonexistent/base.dump", text)
    text = re.sub(r"(?m)^  digest_file: .*$", "  digest_file: base.dump.sha256", text)
    text = text.replace("tool_versions: [node, pnpm]", "tool_versions: []")
    path = tmp_path / "rehearsals" / "pr2.yaml"
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")
    return path


def _plan(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    manifest: Path,
    checkout: Path,
) -> dict[str, Any]:
    state_dir = tmp_path / "state"
    if not (state_dir / "state.db").exists():
        Database.open(state_dir / "state.db").close()
    code = main(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state_dir),
            "tools",
            "rehearse",
            "plan",
            ISSUE,
            "--manifest",
            str(manifest),
            "--checkout",
            str(checkout),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0, payload
    return payload


def test_plan_resolves_every_closure_on_a_pr2_shaped_tree(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    checkout: Path,
    local_manifest: Path,
) -> None:
    payload = _plan(capsys, tmp_path, local_manifest, checkout)
    phases = payload["chain"]["phases"]
    assert [phase["name"] for phase in phases] == list(PHASE_NAMES)
    assert all(phase["missing_inputs"] == [] for phase in phases)
    assert payload["verdict"] == "full"
    spec = payload["append_only"]["prisma_migrations"]
    assert spec["owner"] == "restore-stage"
    assert [entry[0] for entry in spec["entries"]] == [
        "20260901000000_init",
        "20260915000000_rates",
        COMPANIONS_ENTRY,
    ]


def test_a_closure_edit_moves_only_the_phases_that_reach_it(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    checkout: Path,
    local_manifest: Path,
    manifest: RehearsalManifest,
) -> None:
    before = _plan(capsys, tmp_path, local_manifest, checkout)
    exclusive = "packages/database/scripts/hmx-102-eligibility-default-none"
    owners = [
        index
        for index, phase in enumerate(manifest.phases)
        if exclusive in phase.inputs.tree
    ]
    assert owners == [37]
    target = checkout / exclusive / "index.ts"
    target.write_text("// edited\n", encoding="utf-8")
    after = _plan(capsys, tmp_path, local_manifest, checkout)
    keys_before = [phase["key"] for phase in before["chain"]["phases"]]
    keys_after = [phase["key"] for phase in after["chain"]["phases"]]
    assert keys_before[:37] == keys_after[:37]
    assert keys_before[37] != keys_after[37]


def _record_pinned_milestones(tmp_path: Path, payload: dict[str, Any]) -> None:
    """Ledger rows for every pinned phase of ``payload``'s chain, as a
    refresh run on that tree would leave them."""

    applied = {
        name: tuple(tuple(entry) for entry in spec["entries"])
        for name, spec in payload["append_only"].items()
    }
    stamp = "2026-09-29T14:03:11Z"
    database = Database.open(tmp_path / "state" / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO rehearsal_runs(run_id, manifest_name, "
                "manifest_digest, checkout, mode, state, started_at, "
                "finished_at) VALUES ('run-1', ?, ?, ?, 'refresh', "
                "'succeeded', ?, ?)",
                (
                    payload["manifest"]["name"],
                    payload["manifest"]["digest"],
                    payload["checkout"],
                    stamp,
                    stamp,
                ),
            )
            for number in PINNED:
                phase = payload["chain"]["phases"][number - 1]
                connection.execute(
                    "INSERT INTO rehearsal_milestones(milestone_id, "
                    "manifest_name, kind, phase_index, phase_name, chain_key, "
                    "applied_json, applied_digest, base_digest, run_id, "
                    "backend_ref, size_bytes, state, created_at, updated_at) "
                    "VALUES (?, ?, 'milestone', ?, ?, ?, ?, ?, ?, 'run-1', ?, "
                    "1000, 'ready', ?, ?)",
                    (
                        f"ms-{number - 1:02d}",
                        payload["manifest"]["name"],
                        number - 1,
                        phase["name"],
                        phase["key"],
                        canonical_applied(applied),
                        applied_digest(applied),
                        payload["chain"]["base_digest"],
                        f"jo_pr2h_{number - 1:02d}",
                        stamp,
                        stamp,
                    ),
                )
    finally:
        database.close()


def test_a_migration_with_its_schema_edit_resumes_from_the_last_valid_milestone(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    checkout: Path,
    local_manifest: Path,
    manifest: RehearsalManifest,
) -> None:
    """A new migration edits schema.prisma. That must extend the pinned
    milestones (tail only), not invalidate them: with an input edited
    past the phase-10 milestone too, the run resumes from that milestone
    (index 9)."""

    first = _plan(capsys, tmp_path, local_manifest, checkout)
    _record_pinned_milestones(tmp_path, first)
    assert _plan(capsys, tmp_path, local_manifest, checkout)["verdict"] == "resume"

    migrations = checkout / "packages/database/prisma/migrations"
    (migrations / "20260929000000_next").mkdir()
    (migrations / "20260929000000_next" / "migration.sql").write_text("select 2;\n")
    schema = checkout / "packages/database/prisma/schema.prisma"
    schema.write_text("// schema with the new column\n", encoding="utf-8")
    # Phases 10-12 only re-read earlier closures; the first input past the
    # index-9 milestone that no earlier phase reads is phase 13's.
    first_own = next(
        (index, sorted(set(phase.inputs.tree) - {
            entry for earlier in manifest.phases[:index]
            for entry in earlier.inputs.tree
        }))
        for index, phase in enumerate(manifest.phases)
        if index > 9
        and set(phase.inputs.tree) - {
            entry for earlier in manifest.phases[:index]
            for entry in earlier.inputs.tree
        }
    )
    assert first_own[0] < 14, "the edit must land before the next milestone"
    edited = checkout / first_own[1][0]
    if edited.is_dir():
        edited = edited / "index.ts"
    edited.write_text("// edited\n", encoding="utf-8")

    after = _plan(capsys, tmp_path, local_manifest, checkout)

    assert after["verdict"] == "resume"
    assert after["resume_from"]["phase_index"] == 9
    assert after["resume_from"]["milestone_id"] == "ms-09"
    assert after["tails"] == {"prisma_migrations": ["20260929000000_next"]}
    keys_before = [phase["key"] for phase in first["chain"]["phases"]]
    keys_after = [phase["key"] for phase in after["chain"]["phases"]]
    assert keys_before[:10] == keys_after[:10]
    assert keys_before[37] != keys_after[37]


def test_schema_files_are_companions_of_the_migrations(
    manifest: RehearsalManifest,
) -> None:
    spec = manifest.append_only["prisma_migrations"]
    assert spec.companions == (
        "packages/database/prisma/schema.prisma",
        "packages/database/prisma.config.ts",
    )
    # The client-generating phase is the first past the owner.
    assert manifest.phases[1].after == ("generate-client",)


@pytest.mark.parametrize(
    "edited",
    ["packages/database/prisma/schema.prisma", "packages/database/prisma.config.ts"],
)
def test_a_schema_only_edit_resumes_no_later_than_the_client_generating_phase(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    checkout: Path,
    local_manifest: Path,
    edited: str,
) -> None:
    """A renamed field in schema.prisma with no migration: every phase
    past restore-stage runs against the client generated from it, so a
    full run would meet the rename at the first phase that uses it. No
    milestone taken past the client-generating phase (index 1) may be
    resumed from, and nothing reports green_current."""

    first = _plan(capsys, tmp_path, local_manifest, checkout)
    _record_pinned_milestones(tmp_path, first)
    resumed = _plan(capsys, tmp_path, local_manifest, checkout)
    assert resumed["verdict"] == "resume"
    assert resumed["resume_from"]["phase_index"] == PINNED[-1] - 1

    (checkout / edited).write_text("// renamed a field, no migration\n")
    after = _plan(capsys, tmp_path, local_manifest, checkout)

    assert after["verdict"] != "green_current"
    if after["resume_from"] is not None:
        assert after["resume_from"]["phase_index"] <= 1
    # Every pinned milestone recorded the set, so none matches: full.
    assert after["verdict"] == "full"
    assert after["tails"] == {}
    keys_before = [phase["key"] for phase in first["chain"]["phases"]]
    keys_after = [phase["key"] for phase in after["chain"]["phases"]]
    # The phase keys themselves only move where a closure names the file.
    assert keys_before[:37] == keys_after[:37]


def test_a_schema_only_edit_never_reports_green_current(
    tmp_path: Path, checkout: Path, local_manifest: Path
) -> None:
    from hermes_orchestrator.rehearsal import compute_chain

    loaded = load_manifest(local_manifest)
    before = compute_chain(loaded.manifest, checkout)
    (checkout / "packages/database/prisma/schema.prisma").write_text("// v2\n")
    after = compute_chain(loaded.manifest, checkout)
    assert before.envelope_key == after.envelope_key
    assert [p.key for p in before.phases[:37]] == [p.key for p in after.phases[:37]]
    assert before.phases[37].key != after.phases[37].key
    # The companions digest moved; the migration prefix did not.
    old, new = (
        chain.entries["prisma_migrations"] for chain in (before, after)
    )
    assert old[:-1] == new[:-1]
    assert old[-1][0] == new[-1][0] == COMPANIONS_ENTRY
    assert old[-1][1] != new[-1][1]

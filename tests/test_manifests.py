"""Verify the immutable candidate manifest writer and strict reader."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import manifests
from hermes_orchestrator.manifests import (
    CANDIDATE_BLOCKED,
    CANDIDATE_COMPLETE,
    CANDIDATE_READY,
    EVENT_ID_PREFIXES,
    LEGACY_EVENT_ID_PREFIXES,
    LEGACY_WAKE_STATUSES,
    MANIFEST_VERSION,
    MINTED_WAKE_STATUSES,
    REWORK_READY,
    WAKE_STATUSES,
    CandidateManifest,
    ManifestError,
    WakeEvent,
    canonical_wake_status,
    manifest_digest_for,
    minted_wake_status,
    read_manifest,
    wake_event_for,
    wake_event_id_prefix,
    wake_status_spellings,
    write_manifest,
)

HEAD = "1" * 40
BASE = "2" * 40


def manifest(**overrides: Any) -> CandidateManifest:
    fields: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "event_id": "evt-1",
        "status": "FABLE_READY",
        "candidate_sha": HEAD,
        "base_sha": BASE,
        "branch": "feature/eng-9",
        "linear_issues": ("ENG-9",),
        "changed_files": ("src/app.py", "tests/test_app.py"),
        "verification": (("uv run pytest -q", "142 passed"),),
        "blockers": (),
        "created_at": "2026-08-28T12:00:00+00:00",
    }
    fields.update(overrides)
    return CandidateManifest(**fields)


def payload(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "manifestVersion": MANIFEST_VERSION,
        "eventId": "evt-1",
        "status": "FABLE_READY",
        "candidateSha": HEAD,
        "baseSha": BASE,
        "branch": "feature/eng-9",
        "linearIssues": ["ENG-9"],
        "changedFiles": ["src/app.py", "tests/test_app.py"],
        "verification": [
            {"command": "uv run pytest -q", "outcome": "142 passed"}
        ],
        "blockers": [],
        "createdAt": "2026-08-28T12:00:00+00:00",
    }
    document.update(overrides)
    return document


def write_raw(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o444)
    return path


def test_write_then_read_round_trips_and_is_immutable(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)

    assert path == tmp_path / "evt-1.json"
    assert not os.access(path, os.W_OK)
    assert [entry.name for entry in tmp_path.iterdir()] == ["evt-1.json"]

    loaded = read_manifest(path, root=tmp_path)
    assert loaded == manifest()


def test_write_refuses_a_candidate_that_is_not_head(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="HEAD"):
        write_manifest(tmp_path, manifest(), head_sha="3" * 40)
    assert list(tmp_path.iterdir()) == []


def test_write_refuses_to_replace_an_existing_manifest(tmp_path: Path) -> None:
    write_manifest(tmp_path, manifest(), head_sha=HEAD)
    with pytest.raises(ManifestError, match="immutable"):
        write_manifest(tmp_path, manifest(), head_sha=HEAD)


def test_reader_rejects_a_writable_manifest(tmp_path: Path) -> None:
    path = tmp_path / "evt-1.json"
    path.write_text(json.dumps(payload()), encoding="utf-8")

    with pytest.raises(ManifestError, match="mutable"):
        read_manifest(path, root=tmp_path)


def test_reader_rejects_unknown_versions(tmp_path: Path) -> None:
    path = write_raw(tmp_path / "evt-1.json", payload(manifestVersion=2))
    with pytest.raises(ManifestError, match="version"):
        read_manifest(path, root=tmp_path)


def test_reader_rejects_missing_and_extra_fields(tmp_path: Path) -> None:
    missing = payload()
    del missing["baseSha"]
    path = write_raw(tmp_path / "missing.json", missing)
    with pytest.raises(ManifestError, match="baseSha"):
        read_manifest(path, root=tmp_path)

    extra = payload(surprise=True)
    path = write_raw(tmp_path / "extra.json", extra)
    with pytest.raises(ManifestError, match="surprise"):
        read_manifest(path, root=tmp_path)


def test_reader_rejects_invalid_shas(tmp_path: Path) -> None:
    for field in ("candidateSha", "baseSha"):
        path = write_raw(
            tmp_path / f"{field}.json", payload(**{field: "not-a-sha"})
        )
        with pytest.raises(ManifestError, match="sha"):
            read_manifest(path, root=tmp_path)


def test_reader_rejects_unknown_statuses(tmp_path: Path) -> None:
    path = write_raw(tmp_path / "evt-1.json", payload(status="HEARTBEAT"))
    with pytest.raises(ManifestError, match="status"):
        read_manifest(path, root=tmp_path)


def test_reader_rejects_duplicate_files_and_issues(tmp_path: Path) -> None:
    path = write_raw(
        tmp_path / "files.json",
        payload(changedFiles=["src/app.py", "src/app.py"]),
    )
    with pytest.raises(ManifestError, match="duplicate"):
        read_manifest(path, root=tmp_path)

    path = write_raw(
        tmp_path / "issues.json", payload(linearIssues=["ENG-9", "ENG-9"])
    )
    with pytest.raises(ManifestError, match="duplicate"):
        read_manifest(path, root=tmp_path)


def test_reader_rejects_path_traversal(tmp_path: Path) -> None:
    for bad in ("../secrets.txt", "/etc/passwd", "src/../../x.py"):
        path = write_raw(
            tmp_path / "evt-1.json", payload(changedFiles=[bad])
        )
        with pytest.raises(ManifestError, match="path"):
            read_manifest(path, root=tmp_path)
        os.chmod(path, 0o644)
        path.unlink()


def test_ready_manifests_require_issues_files_and_verification(
    tmp_path: Path,
) -> None:
    # INFRA-400: both spellings of a ready status carry the ready rule.
    for status in (
        "FABLE_READY",
        "FABLE_REWORK_READY",
        CANDIDATE_READY,
        REWORK_READY,
    ):
        for field, empty in (
            ("linearIssues", []),
            ("changedFiles", []),
            ("verification", []),
        ):
            path = write_raw(
                tmp_path / "evt-1.json",
                payload(status=status, **{field: empty}),
            )
            with pytest.raises(ManifestError, match=field):
                read_manifest(path, root=tmp_path)
            os.chmod(path, 0o644)
            path.unlink()


@pytest.mark.parametrize("blocked", ["FABLE_BLOCKED", CANDIDATE_BLOCKED])
def test_blocked_manifests_require_blockers_for_empty_files(
    tmp_path: Path, blocked: str
) -> None:
    invalid = write_raw(
        tmp_path / "invalid.json",
        payload(status=blocked, changedFiles=[], blockers=[]),
    )
    with pytest.raises(ManifestError, match="blockers"):
        read_manifest(invalid, root=tmp_path)

    valid = write_raw(
        tmp_path / "evt-1.json",
        payload(
            status=blocked,
            changedFiles=[],
            blockers=["sandbox denies network access"],
        ),
    )
    loaded = read_manifest(valid, root=tmp_path)
    assert loaded.status == blocked
    assert loaded.changed_files == ()


@pytest.mark.parametrize("complete", ["FABLE_COMPLETE", CANDIDATE_COMPLETE])
def test_complete_manifests_require_verification_for_empty_files(
    tmp_path: Path, complete: str
) -> None:
    invalid = write_raw(
        tmp_path / "invalid.json",
        payload(status=complete, changedFiles=[], verification=[]),
    )
    with pytest.raises(ManifestError, match="verification"):
        read_manifest(invalid, root=tmp_path)

    valid = write_raw(
        tmp_path / "evt-1.json",
        payload(status=complete, changedFiles=[]),
    )
    assert read_manifest(valid, root=tmp_path).status == complete


def test_reader_rejects_malformed_verification_entries(
    tmp_path: Path,
) -> None:
    for entry in (
        {"command": "uv run pytest -q"},
        {"command": "x", "outcome": "y", "extra": "z"},
        {"command": "", "outcome": "ok"},
        "uv run pytest -q",
    ):
        path = write_raw(
            tmp_path / "evt-1.json", payload(verification=[entry])
        )
        with pytest.raises(ManifestError, match="verification"):
            read_manifest(path, root=tmp_path)
        os.chmod(path, 0o644)
        path.unlink()


def test_reader_rejects_invalid_timestamps(tmp_path: Path) -> None:
    path = write_raw(
        tmp_path / "evt-1.json", payload(createdAt="yesterday-ish")
    )
    with pytest.raises(ManifestError, match="createdAt"):
        read_manifest(path, root=tmp_path)


def test_event_ids_follow_a_strict_grammar(tmp_path: Path) -> None:
    for bad in ("../evt", "evt/1", "evt 1", ".evt", "", "e" * 80):
        with pytest.raises(ManifestError, match="eventId"):
            write_manifest(
                tmp_path, manifest(event_id=bad), head_sha=HEAD
            )
    assert list(tmp_path.iterdir()) == []


def test_reader_rejects_filenames_that_do_not_match_the_event_id(
    tmp_path: Path,
) -> None:
    path = write_raw(tmp_path / "evt-2.json", payload())
    with pytest.raises(ManifestError, match="filename"):
        read_manifest(path, root=tmp_path)


def test_reader_rejects_manifests_outside_the_state_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    path = write_raw(outside / "evt-1.json", payload())

    with pytest.raises(ManifestError, match="root"):
        read_manifest(path, root=root)


def test_reader_rejects_symlinked_manifests(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    target = write_raw(outside / "evt-1.json", payload())
    link = root / "evt-1.json"
    link.symlink_to(target)

    with pytest.raises(ManifestError, match=r"symlink|regular|unreadable"):
        read_manifest(link, root=root)


def test_writer_leaves_no_temporary_file_on_failure(tmp_path: Path) -> None:
    write_manifest(tmp_path, manifest(), head_sha=HEAD)
    with pytest.raises(ManifestError, match="immutable"):
        write_manifest(tmp_path, manifest(), head_sha=HEAD)
    assert [entry.name for entry in tmp_path.iterdir()] == ["evt-1.json"]


def test_all_wakeable_statuses_require_a_linear_issue(tmp_path: Path) -> None:
    for status in sorted(WAKE_STATUSES):
        document = payload(status=status, linearIssues=[])
        if canonical_wake_status(status) == CANDIDATE_BLOCKED:
            document["blockers"] = ["sandbox denies network access"]
        path = write_raw(tmp_path / "evt-1.json", document)
        with pytest.raises(ManifestError, match="linearIssues"):
            read_manifest(path, root=tmp_path)
        os.chmod(path, 0o644)
        path.unlink()


def test_reader_rejects_non_linear_issue_identifiers(tmp_path: Path) -> None:
    for bad in (" ", "  ENG-9", "eng-9", "ENG-0", "E-1", "ENG9", "9-ENG"):
        path = write_raw(
            tmp_path / "evt-1.json", payload(linearIssues=[bad])
        )
        with pytest.raises(ManifestError, match=r"Linear|linearIssues"):
            read_manifest(path, root=tmp_path)
        os.chmod(path, 0o644)
        path.unlink()


def test_wake_events_fail_closed_on_loose_grammar(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)
    valid = wake_event_for(manifest(), path)

    for override, expectation in (
        ({"issue_id": " "}, "Linear"),
        ({"issue_id": "eng-9"}, "Linear"),
        ({"candidate_sha": "abc"}, "sha"),
        ({"base_sha": ""}, "sha"),
        ({"event_id": "../evt"}, "id"),
        ({"manifest_digest": "zz"}, "digest"),
    ):
        fields = {
            "status": valid.status,
            "issue_id": valid.issue_id,
            "candidate_sha": valid.candidate_sha,
            "base_sha": valid.base_sha,
            "manifest_path": valid.manifest_path,
            "event_id": valid.event_id,
            "manifest_digest": valid.manifest_digest,
        }
        fields.update(override)
        with pytest.raises(ValueError, match=expectation):
            WakeEvent(**fields)


def test_temp_replacement_at_the_chmod_boundary_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def attack(descriptor: int, mode: int) -> None:
        os.fchmod(descriptor, mode)
        for entry in tmp_path.iterdir():
            if entry.name.startswith(".manifest-"):
                entry.unlink()
                entry.write_text(
                    json.dumps(payload(changedFiles=["evil.py"])),
                    encoding="utf-8",
                )

    monkeypatch.setattr(manifests, "_fchmod", attack)

    with pytest.raises(ManifestError, match="replaced"):
        write_manifest(tmp_path, manifest(), head_sha=HEAD)
    assert not (tmp_path / "evt-1.json").exists()


def test_mode_flip_during_the_current_stat_check_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)
    real_stat = os.stat

    def flipping_stat(target: Any, **kwargs: Any) -> os.stat_result:
        os.chmod(target, 0o644)
        return real_stat(target, **kwargs)

    monkeypatch.setattr(manifests, "_stat_path", flipping_stat)

    with pytest.raises(ManifestError, match="identity"):
        read_manifest(path, root=tmp_path)


def test_replacement_before_open_is_rejected_by_the_durable_digest(
    tmp_path: Path,
) -> None:
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)
    event = wake_event_for(manifest(), path)

    os.chmod(path, 0o644)
    path.unlink()
    substituted = manifest(changed_files=("evil.py",))
    write_manifest(tmp_path, substituted, head_sha=HEAD)

    with pytest.raises(ManifestError, match="digest"):
        read_manifest(
            path, root=tmp_path, expected_digest=event.manifest_digest
        )


def test_identical_bytes_at_a_new_inode_are_the_same_judged_manifest(
    tmp_path: Path,
) -> None:
    """INFRA-411: the content digest is the ONE blocking identity term.

    Restoring or relocating the state directory republishes every
    manifest byte-for-byte at a NEW inode with a new ``st_mtime_ns``
    (and, across a reboot, a new ``st_dev``). That file is the manifest
    the Reviewer judged, so the read must succeed -- otherwise every
    delivered wake refuses forever with no supported clearing command.
    """

    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)
    snapshot = manifests.read_manifest_snapshot(path, root=tmp_path)

    raw = path.read_bytes()
    os.chmod(path, 0o644)
    path.unlink()
    path.write_bytes(raw)
    os.chmod(path, 0o444)

    replaced = manifests.read_manifest_snapshot(
        path, root=tmp_path, expected_digest=snapshot.digest
    )

    assert replaced.digest == snapshot.digest
    assert replaced.manifest == snapshot.manifest
    assert replaced.identity != snapshot.identity
    assert replaced.identity.inode != snapshot.identity.inode


def test_manifest_digest_matches_the_published_bytes(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)
    digest = manifest_digest_for(manifest())

    loaded = read_manifest(path, root=tmp_path, expected_digest=digest)
    assert loaded == manifest()


def test_wake_event_for_derives_the_envelope(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)

    event = wake_event_for(manifest(), path)

    assert event.status == "FABLE_READY"
    assert event.event_id == "evt-1"
    assert event.issue_id == "ENG-9"
    assert event.candidate_sha == HEAD
    assert event.base_sha == BASE
    assert event.manifest_path == str(path)
    assert event.render(3).endswith("generation=3")


def test_write_then_read_round_trips_a_numeric_leading_team_key(
    tmp_path: Path,
) -> None:
    """INFRA-346: the installed ``1ALL`` team's numeric-leading key must
    round-trip through the same immutable-manifest path as any other
    Linear issue identifier."""

    numeric = manifest(linear_issues=("1ALL-3275",))
    path = write_manifest(tmp_path, numeric, head_sha=HEAD)

    loaded = manifests.read_manifest_snapshot(path, root=tmp_path)

    assert loaded.manifest.linear_issues == ("1ALL-3275",)


def test_wake_event_for_derives_a_numeric_leading_team_key(
    tmp_path: Path,
) -> None:
    numeric = manifest(linear_issues=("1ALL-3275",))
    path = write_manifest(tmp_path, numeric, head_sha=HEAD)

    event = wake_event_for(numeric, path)

    assert event.issue_id == "1ALL-3275"

    # WakeEvent construction itself (not just wake_event_for) must accept
    # the numeric-leading key.
    WakeEvent(
        status=event.status,
        issue_id="1ALL-3275",
        candidate_sha=event.candidate_sha,
        base_sha=event.base_sha,
        manifest_path=event.manifest_path,
        event_id=event.event_id,
        manifest_digest=event.manifest_digest,
    )


def test_letter_leading_team_keys_still_pass(tmp_path: Path) -> None:
    for good in ("ENG-9", "INFRA-201", "OLD-3150"):
        path = write_raw(tmp_path / "evt-1.json", payload(linearIssues=[good]))
        loaded = read_manifest(path, root=tmp_path)
        assert loaded.linear_issues == (good,)
        os.chmod(path, 0o644)
        path.unlink()


def test_reader_rejects_malformed_numeric_and_letter_ids(
    tmp_path: Path,
) -> None:
    """INFRA-346 bounded-acceptance malformed cases: a purely numeric team
    key, a lowercase numeric-leading key, an empty team key, a
    leading-zero number, and a missing number must all still refuse."""

    for bad in ("1all-1", "123-4", "-1", "INFRA-0", "INFRA-"):
        path = write_raw(tmp_path / "evt-1.json", payload(linearIssues=[bad]))
        with pytest.raises(ManifestError, match=r"Linear|linearIssues"):
            read_manifest(path, root=tmp_path)
        os.chmod(path, 0o644)
        path.unlink()


def test_fresh_event_id_prefixes_name_roles_not_models() -> None:
    """INFRA-400: every wake status mints a role-named prefix, and the
    longest issue id the Linear grammar admits still yields an event id
    the manifest reader accepts (64 characters)."""

    assert set(EVENT_ID_PREFIXES) == {
        CANDIDATE_READY,
        REWORK_READY,
        CANDIDATE_BLOCKED,
        CANDIDATE_COMPLETE,
    }
    assert EVENT_ID_PREFIXES[CANDIDATE_READY] == "candidate_ready"
    assert EVENT_ID_PREFIXES[REWORK_READY] == "rework_ready"
    # Either spelling of a status mints the same role-named prefix.
    for legacy, canonical in LEGACY_WAKE_STATUSES.items():
        assert wake_event_id_prefix(legacy) == EVENT_ID_PREFIXES[canonical]
    assert len(set(EVENT_ID_PREFIXES.values())) == len(EVENT_ID_PREFIXES)
    for prefix in EVENT_ID_PREFIXES.values():
        assert not any(name in prefix for name in ("fable", "sol", "codex"))
    longest_issue = "abcdefghij-999999"
    for status, prefix in EVENT_ID_PREFIXES.items():
        event_id = f"{prefix}-{longest_issue}-{'a' * 12}-20260923T120000"
        assert len(event_id) <= 64, (status, len(event_id))


def test_legacy_prefixes_are_exactly_what_the_old_runtime_minted() -> None:
    assert dict(LEGACY_EVENT_ID_PREFIXES) == {
        CANDIDATE_READY: "fable_ready",
        REWORK_READY: "fable_rework_ready",
        CANDIDATE_BLOCKED: "fable_blocked",
        CANDIDATE_COMPLETE: "fable_complete",
    }


@pytest.mark.parametrize(
    "event_id",
    [
        f"fable_ready-eng-9-{HEAD[:12]}-20260828T120000",
        f"candidate_ready-eng-9-{HEAD[:12]}-20260828T120000",
    ],
)
def test_both_event_id_spellings_round_trip_as_opaque_identities(
    tmp_path: Path, event_id: str
) -> None:
    """A manifest minted under either spelling is written, read back and
    turned into the same-shaped wake: the id is opaque identity."""

    path = write_manifest(tmp_path, manifest(event_id=event_id), head_sha=HEAD)
    assert path.name == f"{event_id}.json"
    loaded = read_manifest(path, root=tmp_path)
    assert loaded.event_id == event_id
    assert wake_event_for(loaded, path).event_id == event_id


# -- INFRA-400 slice 2: the wake status spellings ---------------------------


def test_every_legacy_status_maps_to_one_role_named_status() -> None:
    assert dict(LEGACY_WAKE_STATUSES) == {
        "FABLE_READY": CANDIDATE_READY,
        "FABLE_REWORK_READY": REWORK_READY,
        "FABLE_BLOCKED": CANDIDATE_BLOCKED,
        "FABLE_COMPLETE": CANDIDATE_COMPLETE,
    }
    every_spelling = frozenset(LEGACY_WAKE_STATUSES) | frozenset(
        LEGACY_WAKE_STATUSES.values()
    )
    assert every_spelling == WAKE_STATUSES
    for legacy, canonical in LEGACY_WAKE_STATUSES.items():
        assert canonical_wake_status(legacy) == canonical
        assert canonical_wake_status(canonical) == canonical
        assert wake_status_spellings(legacy) == (canonical, legacy)
        assert wake_status_spellings(canonical) == (canonical, legacy)
    for bad in ("", "READY", "fable_ready", "candidate_ready", "SOL_READY"):
        with pytest.raises(ValueError, match="unknown wake status"):
            canonical_wake_status(bad)


def test_state_b_mints_the_role_named_spelling() -> None:
    """INFRA-523 (INFRA-400 rollout state B): a NEW manifest and wake row
    are written with the role-named spelling, whichever spelling the
    caller names. State A (INFRA-514) is the oldest binary that can read
    this state, and it accepts both spellings, so the flip needs no
    other change: this table is the only difference between A and B."""

    assert dict(MINTED_WAKE_STATUSES) == {
        CANDIDATE_READY: CANDIDATE_READY,
        REWORK_READY: REWORK_READY,
        CANDIDATE_BLOCKED: CANDIDATE_BLOCKED,
        CANDIDATE_COMPLETE: CANDIDATE_COMPLETE,
    }
    for status in WAKE_STATUSES:
        assert minted_wake_status(status) == canonical_wake_status(status)
        assert minted_wake_status(status) not in LEGACY_WAKE_STATUSES


#: The merged, live-activated state-A commit (INFRA-514). Its
#: ``manifests.py`` imports only the standard library, so the exact
#: reader a B->A rollback would run can be loaded from git on its own.
_STATE_A_COMMIT = "a931a986"


def _state_a_manifests() -> Any:
    import importlib.util
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    shown = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "show",
            f"{_STATE_A_COMMIT}:src/hermes_orchestrator/manifests.py",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        pytest.skip(f"state-A commit {_STATE_A_COMMIT} not in this clone")
    spec = importlib.util.spec_from_loader("_state_a_manifests", loader=None)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module
    try:
        exec(compile(shown.stdout, "state_a_manifests.py", "exec"), module.__dict__)
    finally:
        del sys.modules[spec.name]
    return module


@pytest.mark.parametrize(
    "status", [CANDIDATE_READY, REWORK_READY, CANDIDATE_BLOCKED, CANDIDATE_COMPLETE]
)
def test_state_a_reader_accepts_what_state_b_writes(
    tmp_path: Path, status: str
) -> None:
    """INFRA-523 B->A rollback: the state-A reader code itself (loaded
    from the merged state-A commit, not this runtime's copy) reads a
    manifest this state-B runtime sealed, builds its wake from the row
    values B writes, and matches it on either spelling -- the same
    digest, no normalization."""

    state_a = _state_a_manifests()
    minted = minted_wake_status(status)
    assert minted == status
    fields: dict[str, Any] = {"status": minted, "event_id": "candidate_ready-x"}
    if status == CANDIDATE_BLOCKED:
        fields["blockers"] = ("sandbox denies network access",)
    path = write_manifest(tmp_path, manifest(**fields), head_sha=HEAD)
    digest = manifest_digest_for(read_manifest(path, root=tmp_path))

    loaded = state_a.read_manifest(path, root=tmp_path)
    assert loaded.status == minted
    assert state_a.manifest_digest_for(loaded) == digest
    event = state_a.wake_event_for(loaded, path)
    assert event.status == minted
    # A wake row B inserted (``status`` column = the minted spelling).
    state_a.WakeEvent(
        event_id=event.event_id,
        status=minted,
        issue_id=event.issue_id,
        candidate_sha=event.candidate_sha,
        base_sha=event.base_sha,
        manifest_path=event.manifest_path,
        manifest_digest=event.manifest_digest,
    )
    assert state_a.canonical_wake_status(minted) == status
    legacy = next(k for k, v in LEGACY_WAKE_STATUSES.items() if v == status)
    assert state_a.wake_status_spellings(minted) == (status, legacy)
    assert state_a.wake_status_spellings(legacy) == (status, legacy)
    # And state A, rolled back to, still mints its own legacy spelling.
    assert state_a.minted_wake_status(minted) == legacy


@pytest.mark.parametrize("status", sorted(WAKE_STATUSES))
def test_either_status_spelling_round_trips_unchanged(
    tmp_path: Path, status: str
) -> None:
    """A sealed manifest keeps the spelling it was written with: the
    reader never normalizes it (the digest covers it)."""

    fields: dict[str, Any] = {"status": status}
    if canonical_wake_status(status) == CANDIDATE_BLOCKED:
        fields["blockers"] = ("sandbox denies network access",)
    written = manifest(**fields)
    path = write_manifest(tmp_path, written, head_sha=HEAD)
    loaded = read_manifest(path, root=tmp_path)
    assert loaded.status == status
    assert manifest_digest_for(loaded) == manifest_digest_for(written)
    assert wake_event_for(loaded, path).status == status

"""INFRA-605: cumulative phase keys, append-only matching and the resume
plan of a rehearsal (a resumable verification pipeline).

Keys (the INFRA-605 plan, section 3)::

    envelope = H("envelope", chain_key_version, base digest,
                 digest(envelope.tree), tool versions)
    key_0    = H("k0", envelope)
    input_k  = H(digest(phase.inputs.tree), argv, cwd, owned append-only specs)
    key_k    = H(key_{k-1}, k, phase.name, input_k)

Append-only sets (migrations) are NOT in any key. A milestone records the
ordered entries it was built with (``applied``); it still matches a tree
whose entries START with that prefix, and resume applies only the tail.
A rewritten, removed or reordered prefix entry is a real change: no match.

A set's ``companions`` (files that change with it, like PR2's
``schema.prisma``) are recorded as one last pseudo-entry,
:data:`COMPANIONS_ENTRY`, never part of the prefix: a companion change
matches only when the tail is non-empty (a new migration brought it);
alone it is a real change (:func:`set_tail`).

The input hasher is local rather than ``migration_gate.tree_digest``:
that one refuses when every path is absent, whereas a phase input that
does not exist yet is a legitimate state -- it is recorded as missing in
the digest, so its later appearance changes the key.

In a git work tree only the files git lists (``git ls-files --cached
--others --exclude-standard``, as PR2's ``phase-keys.ts`` does) are
hashed: a gitignored build output under an input directory (PR2's
generated Prisma client) never moves a key, and a checkout keys the same
as the ``git archive`` export prune keys against. A tree outside git
(that export) hashes every file under the pattern.

Everything here is read-only: it hashes files, reads ``--version`` of
the envelope's tools and reads the ledger tables. It never runs a phase.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_orchestrator.rehearsal_manifest import (
    AppendOnlySpec,
    RehearsalManifest,
    RehearsalRefused,
)

#: One append-only entry: (name, sha256 of its content).
Entry = tuple[str, str]
#: set name -> the ordered entries.
EntrySets = Mapping[str, tuple[Entry, ...]]

_GLOB_CHARS = frozenset("*?[")
TOOL_VERSION_TIMEOUT_SECONDS = 15
GIT_LIST_TIMEOUT_SECONDS = 60
#: The files git lists under a root; ``None`` when the root is not in a
#: git work tree (every file counts).
Listed = frozenset[Path] | None


def _h(*parts: object) -> str:
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def _hash_file_into(digest: Any, root: Path, file: Path) -> None:
    digest.update(file.relative_to(root).as_posix().encode())
    digest.update(b"\0")
    digest.update(file.read_bytes())
    digest.update(b"\0")


def listed_files(root: Path) -> Listed:
    """The files git lists under ``root`` (tracked, plus untracked files
    that are not ignored); ``None`` when ``root`` is not in a git work
    tree. Refuses ``rehearsal_input_unavailable`` when git fails there."""

    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            timeout=GIT_LIST_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RehearsalRefused(
            "rehearsal_input_unavailable", f"`git ls-files` in {root} failed: {error}"
        ) from error
    if result.returncode != 0:
        if b"not a git repository" in result.stderr:
            return None
        raise RehearsalRefused(
            "rehearsal_input_unavailable",
            f"`git ls-files` in {root} exited {result.returncode}",
        )
    return frozenset(
        root / os.fsdecode(name) for name in result.stdout.split(b"\0") if name
    )


def _files_under(path: Path, listed: Listed = None) -> list[Path]:
    if path.is_file():
        found = [path]
    else:
        found = sorted(item for item in path.rglob("*") if item.is_file())
    return found if listed is None else [item for item in found if item in listed]


@dataclass(frozen=True, slots=True)
class InputDigest:
    digest: str
    #: Patterns that matched nothing; they are part of ``digest``.
    missing: tuple[str, ...]


def input_digest(
    root: Path, patterns: Sequence[str], *, listed: Listed = None
) -> InputDigest:
    """One digest over the files ``patterns`` name under ``root``.

    A pattern is a file, a directory (every file under it) or a glob;
    with ``listed`` (:func:`listed_files`) only those files count.
    Files hash in sorted relative order with their exact bytes; a pattern
    matching nothing hashes as ``missing:<pattern>`` and is reported.
    """

    digest = hashlib.sha256()
    missing: list[str] = []
    for pattern in sorted(set(patterns)):
        if _GLOB_CHARS & set(pattern):
            matches = sorted(root.glob(pattern))
        else:
            matches = [root / pattern] if (root / pattern).exists() else []
        files = sorted(
            {file for match in matches for file in _files_under(match, listed)}
        )
        if not files:
            missing.append(pattern)
            digest.update(f"missing:{pattern}\0".encode())
            continue
        digest.update(f"pattern:{pattern}\0".encode())
        for file in files:
            _hash_file_into(digest, root, file)
    return InputDigest(digest=digest.hexdigest(), missing=tuple(missing))


#: The pseudo-entry naming a set's companions digest; always last, and
#: a child of the set's tree by that name is never an entry.
COMPANIONS_ENTRY = "(companions)"


def append_only_entries(
    root: Path, name: str, spec: AppendOnlySpec, *, listed: Listed = None
) -> tuple[Entry, ...]:
    """The ordered entries of one append-only set in the checkout, then
    (when the set declares ``companions``) :data:`COMPANIONS_ENTRY` with
    their digest.

    Refuses ``rehearsal_input_unavailable`` when the set's directory does
    not exist: an append-only set is never legitimately absent.
    """

    tree = root / spec.tree
    if not tree.is_dir():
        raise RehearsalRefused(
            "rehearsal_input_unavailable",
            f"append_only set {name!r}: no directory {spec.tree} in {root}",
        )
    entries: list[Entry] = []
    for child in sorted(tree.iterdir(), key=lambda item: item.name):
        if child.name == COMPANIONS_ENTRY:
            continue
        if not fnmatch.fnmatchcase(child.name, spec.include):
            continue
        if any(fnmatch.fnmatchcase(child.name, glob) for glob in spec.exclude):
            continue
        files = _files_under(child, listed)
        if listed is not None and not files:
            continue  # wholly gitignored: not an entry
        digest = hashlib.sha256()
        for file in files:
            _hash_file_into(digest, child, file)
        entries.append((child.name, digest.hexdigest()))
    if spec.companions:
        companions = input_digest(root, spec.companions, listed=listed)
        entries.append((COMPANIONS_ENTRY, companions.digest))
    return tuple(entries)


def _split_companions(
    entries: Sequence[Entry],
) -> tuple[tuple[Entry, ...], str | None]:
    if entries and entries[-1][0] == COMPANIONS_ENTRY:
        return tuple(entries[:-1]), entries[-1][1]
    return tuple(entries), None


def set_tail(
    recorded: Sequence[Entry], current: Sequence[Entry]
) -> tuple[Entry, ...] | None:
    """The entries to apply on top of ``recorded`` to reach ``current``;
    ``None`` when ``recorded`` cannot be extended to it.

    ``recorded``'s entries must be a prefix of ``current``'s. The
    companions digest must be unchanged unless the tail is non-empty: a
    companion edit that arrives with a new entry is that entry's (the
    tail and ``then`` rebuild from the current files), one without is a
    change no milestone of the set was built with.
    """

    old, old_companions = _split_companions(recorded)
    new, new_companions = _split_companions(current)
    if new[: len(old)] != old:
        return None
    tail = new[len(old) :]
    if old_companions != new_companions and not tail:
        return None
    return tail


def _default_tool_version(tool: str, cwd: Path) -> str:
    try:
        result = subprocess.run(
            [tool, "--version"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=TOOL_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RehearsalRefused(
            "rehearsal_input_unavailable", f"`{tool} --version` failed: {error}"
        ) from error
    if result.returncode != 0:
        raise RehearsalRefused(
            "rehearsal_input_unavailable",
            f"`{tool} --version` exited {result.returncode}",
        )
    return result.stdout.strip()


#: A live-copy base with no current capture: nothing can match it.
UNCAPTURED = "uncaptured"


def base_digest(
    manifest: RehearsalManifest, checkout: Path, *, live_base: str | None = None
) -> str:
    """The base's identity: a dump's recorded sha256, or ``live-copy:``
    and the current capture's sha256 (``live_base``; ``uncaptured`` when
    there is no fresh capture, so a plan says ``full``).

    A relative ``digest_file`` resolves against the checkout.
    """

    base = manifest.base
    if base.kind == "live-copy":
        return f"live-copy:{live_base or UNCAPTURED}"
    assert base.digest_file is not None
    digest_file = checkout / Path(base.digest_file).expanduser()
    try:
        words = digest_file.read_text(encoding="utf-8").split()
    except OSError as error:
        raise RehearsalRefused(
            "rehearsal_input_unavailable",
            f"base digest file {digest_file} is unreadable: {error}",
        ) from error
    if not words:
        raise RehearsalRefused(
            "rehearsal_input_unavailable", f"base digest file {digest_file} is empty"
        )
    return words[0]


@dataclass(frozen=True, slots=True)
class PhaseKey:
    index: int
    name: str
    key: str
    missing_inputs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Chain:
    base_digest: str
    envelope_key: str
    phases: tuple[PhaseKey, ...]
    entries: dict[str, tuple[Entry, ...]]
    #: set name -> index of the phase that applies it.
    owners: dict[str, int]


def compute_chain(
    manifest: RehearsalManifest,
    checkout: Path,
    *,
    tool_version: Callable[[str, Path], str] = _default_tool_version,
    live_base: str | None = None,
) -> Chain:
    """Every phase's cumulative key for the checkout as it is now, on the
    live-copy capture ``live_base`` (ignored for a dump base)."""

    base = base_digest(manifest, checkout, live_base=live_base)
    listed = listed_files(checkout)
    envelope = manifest.envelope
    versions = [[tool, tool_version(tool, checkout)] for tool in envelope.tool_versions]
    envelope_key = _h(
        "envelope",
        envelope.chain_key_version,
        base,
        input_digest(checkout, envelope.tree, listed=listed).digest,
        versions,
    )
    previous = _h("k0", envelope_key)
    keys: list[PhaseKey] = []
    for index, phase in enumerate(manifest.phases):
        inputs = input_digest(checkout, phase.inputs.tree, listed=listed)
        owned = {
            name: manifest.append_only[name].model_dump(mode="json")
            for name in phase.inputs.append_only
        }
        phase_input = _h(inputs.digest, list(phase.argv), phase.cwd or "", owned)
        previous = _h(previous, index + 1, phase.name, phase_input)
        keys.append(PhaseKey(index, phase.name, previous, inputs.missing))
    entries = {
        name: append_only_entries(checkout, name, spec, listed=listed)
        for name, spec in manifest.append_only.items()
    }
    owners = {name: manifest.owner_index(name) for name in manifest.append_only}
    return Chain(base, envelope_key, tuple(keys), entries, owners)


def canonical_applied(applied: EntrySets) -> str:
    """The canonical JSON of an ``applied`` map (``applied_json``)."""

    return json.dumps(
        {name: [list(entry) for entry in entries] for name, entries in applied.items()},
        separators=(",", ":"),
        sort_keys=True,
    )


def applied_digest(applied: EntrySets) -> str:
    return hashlib.sha256(canonical_applied(applied).encode()).hexdigest()


def applied_through(chain: Chain, phase_index: int) -> dict[str, tuple[Entry, ...]]:
    """What a milestone saved after ``phase_index`` would record now."""

    return {
        name: chain.entries[name]
        for name, owner in chain.owners.items()
        if owner <= phase_index
    }


@dataclass(frozen=True, slots=True)
class MilestoneRow:
    """One ``rehearsal_milestones`` row, as the plan reads it."""

    milestone_id: str
    kind: str
    phase_index: int
    phase_name: str
    chain_key: str
    applied: dict[str, tuple[Entry, ...]]
    head_sha: str | None
    state: str
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "milestone_id": self.milestone_id,
            "kind": self.kind,
            "phase_index": self.phase_index,
            "phase_name": self.phase_name,
            "chain_key": self.chain_key,
            "head_sha": self.head_sha,
            "created_at": self.created_at,
        }


def tails_for(
    chain: Chain, milestone: MilestoneRow
) -> dict[str, tuple[Entry, ...]] | None:
    """The append-only tails to apply after restoring ``milestone``, or
    ``None`` when it cannot be resumed from on this tree.

    It matches when its key equals this tree's key at its phase and, for
    every set applied at or before that phase, its recorded entries
    extend to the current ones (:func:`set_tail`).
    """

    if milestone.phase_index >= len(chain.phases):
        return None
    if chain.phases[milestone.phase_index].key != milestone.chain_key:
        return None
    required = applied_through(chain, milestone.phase_index)
    if set(milestone.applied) != set(required):
        return None
    tails: dict[str, tuple[Entry, ...]] = {}
    for name, current in required.items():
        tail = set_tail(milestone.applied[name], current)
        if tail is None:
            return None
        tails[name] = tail
    return tails


@dataclass(frozen=True, slots=True)
class PlannedPhase:
    index: int
    name: str
    cost: int
    save_milestone: bool


@dataclass(frozen=True, slots=True)
class RehearsalPlan:
    #: ``green_current`` (nothing to run), ``resume`` (from a milestone)
    #: or ``full`` (from the base).
    verdict: str
    resume_from: MilestoneRow | None
    tails: dict[str, tuple[Entry, ...]]
    tail_commands: tuple[tuple[str, ...], ...]
    phases: tuple[PlannedPhase, ...]
    estimated_seconds: int
    full_cost_seconds: int
    considered: int = 0


def _save_points(manifest: RehearsalManifest, start: int) -> tuple[PlannedPhase, ...]:
    threshold = manifest.budget.min_replay_cost
    since = 0
    planned: list[PlannedPhase] = []
    for index in range(start, len(manifest.phases)):
        phase = manifest.phases[index]
        since += phase.cost
        save = not phase.final and (phase.milestone or since >= threshold)
        if save:
            since = 0
        planned.append(PlannedPhase(index, phase.name, phase.cost, save))
    return tuple(planned)


def _tail_commands(
    manifest: RehearsalManifest, tails: Mapping[str, tuple[Entry, ...]]
) -> tuple[tuple[str, ...], ...]:
    commands: list[tuple[str, ...]] = []
    for name in sorted(tails, key=lambda item: (manifest.owner_index(item), item)):
        if not tails[name]:
            continue
        spec = manifest.append_only[name]
        commands.append(spec.apply.argv)
        commands.extend(spec.then)
    return tuple(commands)


def plan_resume(
    manifest: RehearsalManifest, chain: Chain, milestones: Sequence[MilestoneRow]
) -> RehearsalPlan:
    """Resume from the highest ready milestone whose key and prefixes
    match; ``green_current`` when the ready green matches with no tail."""

    full_cost = sum(phase.cost for phase in manifest.phases)
    ready = [row for row in milestones if row.state == "ready"]
    for green in (row for row in ready if row.kind == "green"):
        tails = tails_for(chain, green)
        if (
            tails is not None
            and green.phase_index == len(chain.phases) - 1
            and not any(tails.values())
        ):
            return RehearsalPlan(
                verdict="green_current",
                resume_from=green,
                tails={},
                tail_commands=(),
                phases=(),
                estimated_seconds=0,
                full_cost_seconds=full_cost,
                considered=len(ready),
            )
    best: tuple[tuple[int, int, str], MilestoneRow, dict[str, tuple[Entry, ...]]] | None
    best = None
    for row in ready:
        if row.kind != "milestone":
            continue
        tails = tails_for(chain, row)
        if tails is None or manifest.phases[row.phase_index].final:
            continue
        applied_count = sum(len(entries) for entries in row.applied.values())
        rank = (row.phase_index, applied_count, row.milestone_id)
        if best is None or rank > best[0]:
            best = (rank, row, tails)
    if best is None:
        phases = _save_points(manifest, 0)
        return RehearsalPlan(
            verdict="full",
            resume_from=None,
            tails={},
            tail_commands=(),
            phases=phases,
            estimated_seconds=sum(phase.cost for phase in phases),
            full_cost_seconds=full_cost,
            considered=len(ready),
        )
    _rank, row, tails = best
    phases = _save_points(manifest, row.phase_index + 1)
    return RehearsalPlan(
        verdict="resume",
        resume_from=row,
        tails=tails,
        tail_commands=_tail_commands(manifest, tails),
        phases=phases,
        estimated_seconds=sum(phase.cost for phase in phases),
        full_cost_seconds=full_cost,
        considered=len(ready),
    )


LEDGER_TABLES = ("rehearsal_milestones", "rehearsal_runs")


def ledger_present(connection: sqlite3.Connection) -> bool:
    names = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    return set(LEDGER_TABLES) <= names


def _applied_from_json(text: str) -> dict[str, tuple[Entry, ...]]:
    document = json.loads(text)
    return {
        str(name): tuple((str(entry[0]), str(entry[1])) for entry in entries)
        for name, entries in document.items()
    }


def read_milestones(
    connection: sqlite3.Connection, manifest_name: str
) -> tuple[MilestoneRow, ...]:
    rows = connection.execute(
        "SELECT milestone_id, kind, phase_index, phase_name, chain_key, "
        "applied_json, head_sha, state, created_at FROM rehearsal_milestones "
        "WHERE manifest_name = ? ORDER BY phase_index, milestone_id",
        (manifest_name,),
    ).fetchall()
    return tuple(
        MilestoneRow(
            milestone_id=str(row[0]),
            kind=str(row[1]),
            phase_index=int(row[2]),
            phase_name=str(row[3]),
            chain_key=str(row[4]),
            applied=_applied_from_json(str(row[5])),
            head_sha=None if row[6] is None else str(row[6]),
            state=str(row[7]),
            created_at=str(row[8]),
        )
        for row in rows
    )


def read_active_runs(
    connection: sqlite3.Connection, manifest_name: str
) -> tuple[dict[str, Any], ...]:
    rows = connection.execute(
        "SELECT run_id, issue_id, mode, head_sha, resumed_from_milestone_id, "
        "started_at FROM rehearsal_runs WHERE manifest_name = ? AND state = "
        "'running' ORDER BY started_at, run_id",
        (manifest_name,),
    ).fetchall()
    return tuple(
        {
            "run_id": row[0],
            "issue_id": row[1],
            "mode": row[2],
            "head_sha": row[3],
            "resumed_from_milestone_id": row[4],
            "started_at": row[5],
        }
        for row in rows
    )

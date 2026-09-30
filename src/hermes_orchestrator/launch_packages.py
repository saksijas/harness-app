"""Materialize a bound role-package snapshot into a launchable command
input (INFRA-215, role-packages plan Task 3 -- "launch consumption").

Design doc: ``docs/superpowers/specs/2026-09-06-role-runtime-experimentation-
design.md``. Task 1 (``role_packages.py``) gave Harness an immutable,
content-addressed package snapshot and a write-once seat-generation
binding store; Task 2 (``seat_packages.py``) binds one at seat
provisioning/rotation. Neither of those ever reaches the provider: the
seat's bound instructions and model are attribution metadata only until
something turns them into the exact command-line inputs a launch grammar
accepts. This module is that "something" -- the one place a bound
snapshot's ``instructions``/``binding.model`` become a durable file path
and a validated model string, so the launch boundary consumes the exact
generation that was bound, not whatever the role config happens to say
right now.

:class:`LaunchPackage` is the resolved, launch-ready view of one bound
seat generation. :class:`LaunchPackageMaterializer` produces one from a
``(seat_id, generation)`` pair by reading the durable binding and
snapshot back out of :class:`~hermes_orchestrator.role_packages.
RolePackageStore` and rendering (:func:`render_instructions_document`)
the snapshot's exact instructions, goal, and ordered required/optional
skills into ONE immutable, content-addressed document under
``settings.state_dir / "packages"`` -- so the command grammar
(``cmux_surfaces.classic_resume_command`` / ``classic_channel_command``)
has an absolute path it can validate structurally, and the
``--append-system-prompt-file`` a provider actually reads carries every
one of those bound values, not just the raw instruction text. This is
the difference between attribution METADATA (a package's goal/skills
recorded for provenance) and launch CONSUMPTION (those same values
actually reaching the provider) -- ``required_skills``/
``optional_skills``/``goal`` are exposed as :class:`LaunchPackage`
fields for callers that need the raw values (e.g. the CLI's JSON proof
of the orchestrator boundary), but the rendered document is what a
classic seat's system prompt is actually extended with.

Every failure is a specific, fail-closed reason (never a bare
``KeyError``/``ValueError`` a caller has to pattern-match by string):
``seat_unbound`` (no binding at this generation -- a legacy/unmanaged
seat, the one case launch consumption is expected to fall back to
today's behavior for), ``snapshot_missing`` (the binding's content hash
has no snapshot row -- a durable-state inconsistency, never expected in
practice), ``snapshot_hash_mismatch`` (INFRA-215 integrity fix, mirrors
``CodexMerger._resolve_bound_contract``: the snapshot's
``canonical_json`` recomputes to a sha256 different from the bound
``content_hash`` -- a tampered canonical payload keeping the old
identity while carrying changed model/instructions underneath; checked
FIRST, before the bytes are even parsed as JSON, so a malformed payload
that is ALSO hash-invalid -- the overwhelmingly common case -- is
refused here, never reaching JSON parsing at all), ``snapshot_unparseable``
(the snapshot's ``canonical_json`` -- already hash-verified -- does
not parse to a JSON object; only reachable for a hash-VALID row whose
content was never valid JSON in the first place),
``unsupported_runtime_adapter:<runtime>`` (this launch boundary only
ever hands a runtime it can actually drive to a provider),
``model_invalid`` (the bound model is not a syntactically safe argument
value), ``materialized_package_tampered`` (the on-disk instructions
file no longer matches the content that was written for this hash),
``orchestrator_context_shadowed`` (a hermes-runtime package's
materialized directory sits where the installed Hermes Agent loader's
own context-file discovery would let an ancestor directory's
``.hermes.md``/``AGENTS.md`` shadow or merge ahead of ours -- verified
against the real loader, see the module note above ``_context_shadow``),
and ``orchestrator_context_truncated`` (the rendered document would
exceed the installed loader's own context-file size floor and be
silently cut).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from hermes_orchestrator.db import Database
from hermes_orchestrator.role_packages import RolePackageSnapshot, RolePackageStore
from hermes_orchestrator.role_packages import policy_hash as _compute_policy_hash
from hermes_orchestrator.role_runtime_adapters import (
    RoleRuntimeAdapter,
    RoleRuntimeUnsupported,
)
from hermes_orchestrator.role_runtime_adapters import (
    resolve as _resolve_role_runtime_adapter,
)

# Fixed section markers for the rendered instructions document -- part of
# the deterministic rendering contract :func:`render_instructions_document`
# guarantees (byte-identical output for byte-identical inputs), so two
# callers rendering the SAME snapshot always produce the SAME document and
# ``LaunchPackageMaterializer._materialize``'s write-once check never
# spuriously refuses a legitimate re-render.
_NONE_CONFIGURED = "(none configured)"

# Same "safe as a bare CLI argument" grammar the launch boundary itself
# validates a ``--model`` value against (cmux_surfaces._MODEL_PATTERN) --
# defined once here since this is where a bound model is first checked,
# well before it ever reaches a command string.
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# The runtime adapter(s) each role is actually driven through at THIS
# launch boundary (CmuxLeadSeater/CmuxSurfaceReconciler for the
# implementer, the ``orchestrator-workspace`` CLI boundary for the
# orchestrator) is now read from ``role_runtime_adapters``'s registry
# (INFRA-393) via :func:`_materializable_adapter`, rather than this
# dict of literals. A registered adapter that declares
# ``launch.materializable=False`` (``codex`` for the ``merger`` role,
# today) is a valid role binding that this launch boundary still cannot
# drive. INFRA-495: ``merger`` on ``claude-code`` IS materializable --
# the managed Reviewer seat (``CmuxLeadSeater`` for the review lane)
# consumes it exactly like an implementer package.


def _materializable_adapter(role: str, runtime: str) -> RoleRuntimeAdapter | None:
    """The registered, launch-materializable adapter for ``(role,
    runtime)``, or ``None`` when no adapter is registered for this exact
    pairing at all, or one is registered but declares itself not
    materializable at this launch boundary.
    """

    try:
        adapter = _resolve_role_runtime_adapter(role, runtime)
    except RoleRuntimeUnsupported:
        return None
    return adapter if adapter.launch.materializable else None

_INSTRUCTIONS_FILENAME = "instructions.md"

# The hermes runtime has no chat-level flag for a system-prompt/
# instructions file (verified against the installed Hermes Agent CLI's
# own ``hermes chat --help``/``hermes --help``); its documented,
# supported mechanism is auto-injection of an ``AGENTS.md`` found in
# the session's working directory (``agent/coding_context.py``'s
# ``_CONTEXT_FILES``, loaded by ``agent/prompt_builder.py``'s
# ``_load_agents_md``), which the launch boundary reaches with
# ``--in <dir>`` pointing at this exact materialized package
# directory. So a "hermes" runtime package additionally materializes
# the SAME rendered document under this filename, alongside
# ``instructions.md`` (kept for the JSON proof and parity with the
# claude-code ``--append-system-prompt-file`` mechanism) -- both
# write-once and tamper-checked identically, in the same
# content-addressed directory.
_AGENTS_FILENAME = "AGENTS.md"

# Whether ``adapter`` (a :func:`_materializable_adapter` result) consumes
# AGENTS.md auto-injection rather than an explicit system-prompt-file
# flag -- replaces the ``_AGENTS_MD_RUNTIMES`` literal set (INFRA-393):
# the same registry entry that says a runtime can be materialized here
# also says how its prompt is delivered.


def _uses_agents_md(adapter: RoleRuntimeAdapter) -> bool:
    return adapter.launch.prompt_delivery_mode == "agents_md"

# Bounded, conservative preflight against the installed Hermes Agent's
# own AGENTS.md/context-file truncation cap
# (``agent/prompt_builder.py``'s ``CONTEXT_FILE_MAX_CHARS = 20_000``):
# the floor its own dynamic, model-context-length-scaled budget can
# never go below (``_dynamic_context_file_max_chars`` is
# ``max(CONTEXT_FILE_MAX_CHARS, ...)``), and exactly what an
# operator-unconfigured install actually enforces. This launch
# boundary has no access to the bound model's live context-window size
# -- that would mean a runtime provider call, out of scope for a
# launch-time preflight -- so it checks a rendered document against
# this floor instead: a document under it is GUARANTEED never
# truncated by the real loader, on any model, with no operator
# override. Verified live against the installed loader
# (tests/test_launch_packages.py).
_AGENTS_MD_MAX_CHARS = 20_000

# Every filename the installed Hermes Agent loader can read to build
# "Project Context" from ONE directory (``agent/prompt_builder.py``'s
# ``build_context_files_prompt``, in its own documented priority order
# -- first non-empty source wins, nothing else is even opened once one
# matches): ``_load_hermes_md``'s ``.hermes.md``/``HERMES.md`` (checked
# FIRST; found anywhere on its own walk to a git root, it
# short-circuits AGENTS.md discovery ENTIRELY -- the whole document is
# silently REPLACED, not merged); ``_load_agents_md``'s
# ``AGENTS.override.md``/``AGENTS.md``/``agents.md`` (the first name
# match in EACH directory on its own git-root-down-to-cwd chain, every
# directory's hit MERGED into one shared, re-truncated budget);
# ``_load_claude_md``'s ``CLAUDE.md``/``claude.md`` (cwd only, reached
# only when the WHOLE AGENTS.md chain is empty); and
# ``_load_cursorrules``'s ``.cursorrules`` (cwd only, reached only when
# CLAUDE.md is also absent). ``AGENTS.md`` itself -- the one name this
# materializer writes and already tamper-checks byte-for-byte in
# :meth:`LaunchPackageMaterializer._materialize` -- is deliberately
# EXCLUDED here: every other name in this tuple, found ANYWHERE inside
# the package directory itself, changes what the loader actually reads
# there without changing ``AGENTS.md``'s own bytes, so
# :func:`_own_directory_shadow` refuses on it regardless of git-repo
# membership -- a package directory outside any git repository is
# still exactly the loader's single-directory chain, and that one
# directory still must be exactly what this materializer wrote. Every
# name verified live against the installed loader
# (tests/test_launch_packages.py).
_LOADER_VISIBLE_FILENAMES = (
    ".hermes.md",
    "HERMES.md",
    "AGENTS.override.md",
    "agents.md",
    "CLAUDE.md",
    "claude.md",
    ".cursorrules",
)

# The subset of :data:`_LOADER_VISIBLE_FILENAMES` an ANCESTOR
# directory (git root down to, but excluding, the package directory)
# can still shadow or merge ahead of ours: only the
# ``.hermes.md``/``HERMES.md`` walk (all the way to the git root) and
# the ``AGENTS.md`` merge chain (git root down to cwd) ever look past
# the package directory itself -- ``CLAUDE.md``/``.cursorrules`` are
# cwd-only per the loader and therefore never reached from an
# ancestor. Includes ``AGENTS.md`` itself here (unlike the tuple
# above): an ANCESTOR carrying that exact name is a real, distinct
# file this materializer never wrote and must still refuse on.
_ANCESTOR_SHADOWING_FILENAMES = (
    ".hermes.md",
    "HERMES.md",
    "AGENTS.override.md",
    "AGENTS.md",
    "agents.md",
)


def _own_directory_shadow(directory: Path) -> str | None:
    """The first loader-visible filename found directly inside
    ``directory`` other than what this materializer itself wrote
    there (``AGENTS.md``, and ``instructions.md`` -- entirely
    invisible to the loader, not one of its recognized names), or
    ``None``.

    Compares the ACTUAL directory entries (``Path.iterdir()``), never
    a per-name ``.exists()`` probe: on a case-INSENSITIVE filesystem
    (this environment's default), ``(directory / "agents.md").exists()``
    would spuriously read back the very ``AGENTS.md`` this materializer
    itself wrote, since the two names address the identical path there
    -- comparing the actual stored entry name (case-preserving even on
    a case-insensitive filesystem) against each exact recognized name
    avoids that false positive while still catching a genuinely
    distinct entry using one of the loader's other names.
    """

    if not directory.is_dir():
        return None
    try:
        names = {entry.name for entry in directory.iterdir()}
    except OSError:
        return None
    for name in _LOADER_VISIBLE_FILENAMES:
        if name in names:
            return name
    return None


def _context_shadow(directory: Path) -> Path | None:
    """The directory (``directory`` itself, or an ancestor) that would
    shadow or alter the installed Hermes Agent loader's context-file
    discovery for it, or ``None``.

    Checked in two parts. First, ``directory`` itself must carry
    EXACTLY the verified ``AGENTS.md`` (plus ``instructions.md``,
    invisible to the loader) -- :func:`_own_directory_shadow` checks
    this regardless of git-repo membership, since the loader's own
    chain is a single directory (``directory`` alone) whenever no git
    root exists, and that single directory still must be exactly what
    this materializer wrote. Second, when a git root DOES exist above
    ``directory``, every directory from the git root down to (but
    excluding) ``directory`` is additionally walked for
    :data:`_ANCESTOR_SHADOWING_FILENAMES` -- the subset of names the
    loader's own walks can still reach past ``directory`` itself.
    Verified live against the installed loader
    (tests/test_launch_packages.py).
    """

    current = directory.resolve()
    if _own_directory_shadow(current) is not None:
        return current
    git_root: Path | None = None
    for parent in (current, *current.parents):
        if (parent / ".git").exists():
            git_root = parent
            break
    if git_root is None:
        return None
    probe = current
    while True:
        if probe != current and any(
            (probe / name).exists() for name in _ANCESTOR_SHADOWING_FILENAMES
        ):
            return probe
        if probe == git_root:
            return None
        probe = probe.parent


def render_instructions_document(
    instructions: str,
    *,
    goal: str,
    required_skills: Sequence[str],
    optional_skills: Sequence[str],
) -> str:
    """Render one immutable document carrying every bound package value
    a classic seat's system prompt must actually receive.

    A pure, deterministic function of its four inputs: the exact
    instruction text, verbatim, followed by a fixed-shape "Goal" /
    "Required skills" / "Optional skills" section -- skills numbered in
    their exact bound order (order is part of what a role package
    hashes; a later skill can refine or override an earlier one, so the
    rendered list must preserve that sequence exactly). An unconfigured
    goal or empty skill list still renders its section, with the fixed
    ``(none configured)`` marker, so the document's shape never depends
    on which fields happen to be set -- two packages differing only in
    an empty vs. populated goal are still trivially distinguishable,
    and nothing here ever needs to special-case "no section" spacing.
    """

    lines = [instructions.rstrip("\n"), "", "---", "", "## Goal", ""]
    lines.append(goal if goal else _NONE_CONFIGURED)
    lines += ["", "## Required skills", ""]
    if required_skills:
        lines += [
            f"{index + 1}. {skill}" for index, skill in enumerate(required_skills)
        ]
    else:
        lines.append(_NONE_CONFIGURED)
    lines += ["", "## Optional skills", ""]
    if optional_skills:
        lines += [
            f"{index + 1}. {skill}" for index, skill in enumerate(optional_skills)
        ]
    else:
        lines.append(_NONE_CONFIGURED)
    lines.append("")
    return "\n".join(lines)


class LaunchPackageError(RuntimeError):
    """A seat's launch package could not be resolved or materialized.

    ``reason`` is one of the specific fail-closed codes documented on
    the module -- callers (the cmux launch resolver, the
    ``orchestrator-workspace`` CLI boundary) match on it rather than on
    this exception's message, so wording can stay descriptive without
    breaking a caller's ``seat_unbound`` fallback.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class LaunchPackage:
    """One seat generation's bound package, resolved for launch.

    ``instructions_path`` names the RENDERED document
    (:func:`render_instructions_document`) -- instructions, goal, and
    ordered skills all in one immutable file -- not the raw instruction
    text alone. ``required_skills``/``optional_skills``/``goal``/
    ``capabilities`` are exposed here too, verbatim from the bound
    snapshot, for a caller that needs the raw values directly (the
    orchestrator-workspace CLI boundary's JSON proof, tests asserting
    each value independently of the rendered document's exact prose).
    """

    content_hash: str
    role: str
    runtime: str
    model: str
    capabilities: tuple[str, ...]
    instructions_path: Path
    required_skills: tuple[str, ...]
    optional_skills: tuple[str, ...]
    goal: str
    #: The binding's explicit inference-provider override, if it
    #: declares one -- ``None`` when unset (the legacy default for
    #: every role, and every runtime except ``hermes``: see
    #: ``role_bindings.RoleBinding.provider``), in which case a launch
    #: boundary composing a command from this package omits
    #: ``--provider`` entirely rather than inventing a value.
    provider: str | None = None
    #: The same rendered document as ``instructions_path``, materialized
    #: under the hermes-runtime ``AGENTS.md`` auto-injection filename --
    #: ``None`` for a non-hermes runtime, which has no use for it.
    agents_path: Path | None = None
    #: The config-declared role-package name this snapshot was resolved
    #: from (``role_packages.RolePackageSource.package_id``) -- distinct
    #: from ``content_hash`` (identity of the exact bytes): two
    #: generations bound to the same configured package name can still
    #: carry different ``content_hash`` values once its source changes.
    #: ``None`` only when the parsed snapshot payload carries no
    #: ``package_id`` key at all (never expected in practice --
    #: ``resolve_snapshot`` always writes one).
    package_id: str | None = None
    #: INFRA-215 (Slice A, provider-session receipts): the sha256 hex
    #: digest of the exact rendered document written to
    #: ``instructions_path`` -- a durable receipt can bind to this
    #: digest without ever carrying the instructions text itself.
    instructions_sha256: str | None = None
    #: The sha256 hex digest of the bound snapshot's raw ``goal`` text --
    #: a durable receipt records this digest, NEVER the goal text
    #: itself.
    goal_sha256: str | None = None
    #: Sha256 hex digest of the bound snapshot's ``policy`` mapping
    #: (:func:`hermes_orchestrator.role_packages.policy_hash`) -- part
    #: of the immutable package origin a provider-session receipt binds
    #: to, alongside ``content_hash``.
    policy_hash: str | None = None
    #: INFRA-395: the launch pins a claude-code-runtime Coordinator
    #: generation FREEZES in its snapshot's hashed ``binding`` material
    #: (``seat_packages.SeatPackageBinder`` writes them for that one
    #: role/runtime only) -- the exact profile alias whose
    #: CLAUDE_CONFIG_DIR the pane launches under, and the explicit
    #: ``--dangerously-skip-permissions`` opt-in. Read back verbatim so
    #: a rebuild, a respawn, and a rollback all launch what the
    #: generation was bound to, never what the topology says today.
    #: ``None``/``False`` for every snapshot that carries neither key
    #: (every hermes package and every other role -- byte for byte the
    #: snapshots they always resolved).
    profile: str | None = None
    unattended: bool = False


@dataclass(frozen=True, slots=True)
class LaunchPackagePreview:
    """What a snapshot WOULD launch as (INFRA-295), computed without
    materializing: the exact instructions path and validated model."""

    content_hash: str
    role: str
    runtime: str
    model: str
    instructions_path: Path


class LaunchPackageMaterializer:
    """Resolve a bound seat generation into a :class:`LaunchPackage`.

    ``root`` is ``settings.state_dir / "packages"``: every materialized
    instructions file lives at ``root/<content_hash>/instructions.md``,
    named by the SAME content hash the role-package snapshot itself is
    keyed by -- so the command grammar's path shape
    (``<state_dir>/packages/<64-hex>/instructions.md``) proves, by
    construction, that the path names an exact immutable snapshot and
    nothing a caller could redirect.
    """

    def __init__(self, store: RolePackageStore, *, root: Path) -> None:
        self._store = store
        self._root = root

    def instructions_path_for(self, content_hash: str) -> Path:
        """The path :meth:`for_seat` materializes a snapshot's
        instructions at (``root/<content_hash>/instructions.md``) --
        derivable without writing."""

        return self._root / content_hash / _INSTRUCTIONS_FILENAME

    def preview(self, snapshot: RolePackageSnapshot) -> LaunchPackagePreview:
        """INFRA-295: the launch-relevant fields of ``snapshot`` --
        the instructions path :meth:`for_seat` would materialize and
        the validated model -- WITHOUT materializing anything. Applies
        the same runtime/model validation ``for_seat`` applies, so a
        snapshot this accepts is one ``for_seat`` will launch."""

        try:
            payload = json.loads(snapshot.canonical_json)
        except ValueError as error:
            raise LaunchPackageError(
                "snapshot_unparseable",
                f"role-package snapshot {snapshot.content_hash!r} is not "
                f"valid JSON: {error}",
            ) from error
        if not isinstance(payload, dict):
            raise LaunchPackageError(
                "snapshot_unparseable",
                f"role-package snapshot {snapshot.content_hash!r} did not "
                "parse to a JSON object",
            )
        role = str(payload.get("role") or snapshot.role)
        binding_payload = payload.get("binding")
        binding_payload = binding_payload if isinstance(binding_payload, dict) else {}
        runtime = str(binding_payload.get("runtime") or "")
        model = str(binding_payload.get("model") or "")
        if _materializable_adapter(role, runtime) is None:
            raise LaunchPackageError(
                f"unsupported_runtime_adapter:{runtime}",
                f"role {role!r} bound to runtime {runtime!r}, which this "
                "launch boundary cannot drive",
            )
        if MODEL_PATTERN.fullmatch(model) is None:
            raise LaunchPackageError(
                "model_invalid",
                f"snapshot {snapshot.content_hash!r} bound model {model!r} "
                "is not a valid launch argument",
            )
        return LaunchPackagePreview(
            content_hash=snapshot.content_hash,
            role=role,
            runtime=runtime,
            model=model,
            instructions_path=self.instructions_path_for(snapshot.content_hash),
        )

    def for_seat(self, seat_id: str, generation: int) -> LaunchPackage:
        """Resolve and materialize ``seat_id``'s OPERATIVE ``generation``.

        INFRA-304 (Sol correction 10ef7694): this is the ordinary
        same-generation (re)materialization path -- a restart recovery,
        a resume, a post-compaction re-render all reach a running seat's
        instructions through here -- so it resolves
        :meth:`~hermes_orchestrator.role_packages.RolePackageStore.
        operative`: the newest package this generation has ADOPTED at a
        supported safe continuation, else its untouched launch binding.
        Resolving ``bound`` here instead was what let an adoption be
        recorded as delivered while every later rematerialization
        reverted the seat to the pre-adoption package.

        Nothing about the launch record changes: the generation's own
        ``seat_package_bindings`` row, its session, its generation and
        its active work are untouched, and every ATTRIBUTION read
        (``bound``, ``history``, ``package_binding.bound_package_in``,
        the provider-session receipts) still names the LAUNCH package.
        A generation that has adopted nothing resolves byte for byte
        what it resolved before.

        Launch IDENTITY stays the launch binding's: an adopted package
        whose role, runtime adapter or model differs from the one this
        generation was launched under is refused
        (``continuation_identity_drift``) rather than silently
        relaunching a running worker as a different provider identity.
        A continuation adoption only ever re-resolves the same
        configured role binding, so this cannot arise from an adoption
        alone.

        Raises :class:`LaunchPackageError` for every failure mode --
        never returns ``None`` and never lets a bare KeyError/ValueError
        escape. ``seat_unbound`` is the one reason a caller wiring the
        legacy prompt-file fallback should treat as "nothing to
        consume here"; every other reason is a configuration or
        integrity problem that must fail the launch, not silently
        downgrade it to a different (wrong) package.
        """

        launch = self._store.bound(seat_id, generation)
        binding = self._store.operative(seat_id, generation)
        if binding is None or launch is None:
            raise LaunchPackageError(
                "seat_unbound",
                f"seat {seat_id!r} generation {generation} has no bound "
                "role-package snapshot",
            )
        context = f"seat {seat_id!r} generation {generation}"
        snapshot = self._store.snapshot(binding.content_hash)
        if snapshot is None:
            raise LaunchPackageError(
                "snapshot_missing",
                f"role-package snapshot {binding.content_hash!r} bound to "
                f"{context} no longer exists",
            )
        package = self._materialize_snapshot(
            snapshot, expected_hash=binding.content_hash, context=context
        )
        if binding.content_hash == launch.content_hash:
            return package
        launch_snapshot = self._store.snapshot(launch.content_hash)
        if launch_snapshot is None:
            raise LaunchPackageError(
                "snapshot_missing",
                f"role-package snapshot {launch.content_hash!r} launched "
                f"{context} no longer exists",
            )
        launched_as = self.preview(launch_snapshot)
        identity = (package.role, package.runtime, package.model)
        launched_identity = (
            launched_as.role,
            launched_as.runtime,
            launched_as.model,
        )
        if identity != launched_identity:
            raise LaunchPackageError(
                "continuation_identity_drift",
                f"{context} adopted package {binding.content_hash!r} whose "
                f"launch identity {identity!r} differs from the identity it "
                f"was launched under {launched_identity!r}; refusing rather "
                "than relaunching a running generation as another identity",
            )
        return package

    def for_hash(self, content_hash: str) -> LaunchPackage:
        """Resolve and materialize the package identified by
        ``content_hash`` directly -- no seat/generation binding lookup
        (INFRA-302).

        A staged visible-takeover launch consumes the replacement's
        package by its frozen identity (``FrozenReplacementPackages``)
        BEFORE any ``seat_package_bindings`` row for it exists -- that
        row is only written after the cell transfer commits
        (``ProjectCellService._finalize_transfer``'s ``bind_seat``).
        The snapshot itself, though, is content-addressed and written
        independently of any binding, so this reads it straight from
        :class:`~hermes_orchestrator.role_packages.RolePackageStore` by
        hash. Same integrity checks and materialization as
        :meth:`for_seat`, minus the binding step; raises
        ``snapshot_missing`` when the caller's frozen hash names a
        snapshot that was never stored (or has since been pruned)
        rather than a KeyError.
        """

        snapshot = self._store.snapshot(content_hash)
        if snapshot is None:
            raise LaunchPackageError(
                "snapshot_missing",
                f"role-package snapshot {content_hash!r} does not exist",
            )
        return self._materialize_snapshot(
            snapshot,
            expected_hash=content_hash,
            context=f"content hash {content_hash!r}",
        )

    def preview_package(self, snapshot: RolePackageSnapshot) -> LaunchPackage:
        """INFRA-395: the complete :class:`LaunchPackage` ``snapshot``
        WOULD materialize to, with NO write of any kind -- no store
        row, no binding, no file. Every integrity, adapter, model and
        context check :meth:`for_seat` applies still runs, and the
        returned ``instructions_path``/``agents_path`` are the exact
        content-addressed paths a later materialization writes, so a
        launch command composed from this preview is byte for byte the
        command the materialized package composes. Used by the
        Coordinator adoption preflight to prove a successor's command
        launchable BEFORE its package is bound or the incumbent
        workspace is closed."""

        return self._materialize_snapshot(
            snapshot,
            expected_hash=snapshot.content_hash,
            context=f"content hash {snapshot.content_hash!r} (preview)",
            write=False,
        )

    def materialize(self, snapshot: RolePackageSnapshot) -> LaunchPackage:
        """INFRA-495: materialize ``snapshot``'s launch files (the
        content-addressed ``instructions.md``, plus ``AGENTS.md`` for an
        agents_md runtime) WITHOUT a store row or a seat binding.

        The managed review lane launches its Reviewer against the merger
        package the seat will be bound to only AFTER the launch
        succeeded (``ReviewSeatRecovery._install`` binds it, keyed by the
        reviewer CHANNEL's generation, in the registration transaction).
        A launch that then fails must leave no durable row behind, so the
        snapshot is not stored here -- the files are write-once and
        tamper-checked, and the later bind stores the SAME
        content-addressed snapshot. Every integrity, adapter and model
        check :meth:`for_hash` applies still runs.
        """

        return self._materialize_snapshot(
            snapshot,
            expected_hash=snapshot.content_hash,
            context=f"content hash {snapshot.content_hash!r}",
        )

    def _materialize_snapshot(
        self,
        snapshot: RolePackageSnapshot,
        *,
        expected_hash: str,
        context: str,
        write: bool = True,
    ) -> LaunchPackage:
        """Validate, render, and materialize ``snapshot`` into a
        :class:`LaunchPackage` -- the shared tail of :meth:`for_seat`
        and :meth:`for_hash`, once each has resolved its own snapshot
        row. ``expected_hash`` is whatever identity the caller is
        trusting (a binding's ``content_hash``, or the requested hash
        itself); ``context`` names the caller's lookup key for error
        messages only. ``write=False`` (:meth:`preview_package`) runs
        every check and names the same paths but writes no file.
        """

        # INFRA-215 integrity fix (mirrors
        # ``CodexMerger._resolve_bound_contract``): recompute the exact
        # sha256 of the canonical bytes and require it to equal BOTH the
        # caller's expected ``content_hash`` and the snapshot row's own
        # ``content_hash`` column, BEFORE ANY consumption or
        # materialization below -- including BEFORE the bytes are even
        # parsed as JSON. A ``role_package_snapshots.canonical_json``
        # value tampered in place (its primary key/``content_hash``
        # column left untouched) would otherwise keep the OLD, trusted
        # identity while this launch boundary silently consumed changed
        # model/instructions/skills underneath it; checking the hash
        # FIRST means a malformed payload that is ALSO hash-invalid
        # (the overwhelmingly common case -- any edit to the bytes
        # changes their sha256) is refused as ``snapshot_hash_mismatch``,
        # never reaching (or leaking through) JSON parsing at all.
        recomputed = hashlib.sha256(
            snapshot.canonical_json.encode("utf-8")
        ).hexdigest()
        if recomputed != expected_hash or recomputed != snapshot.content_hash:
            raise LaunchPackageError(
                "snapshot_hash_mismatch",
                f"role-package snapshot content for {context} recomputes "
                f"to sha256 {recomputed!r}, which does not match the "
                f"bound content_hash {expected_hash!r}",
            )
        try:
            payload = json.loads(snapshot.canonical_json)
        except ValueError as error:
            raise LaunchPackageError(
                "snapshot_unparseable",
                f"role-package snapshot {expected_hash!r} bound to "
                f"{context} is not valid JSON: {error}",
            ) from error
        if not isinstance(payload, dict):
            raise LaunchPackageError(
                "snapshot_unparseable",
                f"role-package snapshot {expected_hash!r} bound to "
                f"{context} did not parse to a JSON object",
            )
        role = str(payload.get("role") or snapshot.role)
        binding_payload = payload.get("binding")
        binding_payload = binding_payload if isinstance(binding_payload, dict) else {}
        runtime = str(binding_payload.get("runtime") or "")
        model = str(binding_payload.get("model") or "")
        capabilities = tuple(binding_payload.get("capabilities") or ())
        provider_raw = binding_payload.get("provider")
        provider = str(provider_raw) if provider_raw else None

        adapter = _materializable_adapter(role, runtime)
        if adapter is None:
            raise LaunchPackageError(
                f"unsupported_runtime_adapter:{runtime}",
                f"role {role!r} bound to runtime {runtime!r}, which this "
                "launch boundary cannot drive",
            )
        if MODEL_PATTERN.fullmatch(model) is None:
            raise LaunchPackageError(
                "model_invalid",
                f"{context} bound model {model!r} is not a valid launch "
                "argument",
            )

        instructions = str(payload.get("instructions") or "")
        required_skills = tuple(payload.get("required_skills") or ())
        optional_skills = tuple(payload.get("optional_skills") or ())
        goal = str(payload.get("goal") or "")
        document = render_instructions_document(
            instructions,
            goal=goal,
            required_skills=required_skills,
            optional_skills=optional_skills,
        )
        agents_directory = self._root / snapshot.content_hash
        if _uses_agents_md(adapter):
            shadow = _context_shadow(agents_directory)
            if shadow is not None:
                where = (
                    "the package directory itself"
                    if shadow == agents_directory.resolve()
                    else f"ancestor directory {shadow}"
                )
                raise LaunchPackageError(
                    "orchestrator_context_shadowed",
                    f"materialized package directory {agents_directory} is "
                    f"shadowed by {where} in the installed Hermes Agent "
                    "loader's context-file discovery; AGENTS.md "
                    "auto-injection cannot be trusted to carry only this "
                    "package's instructions",
                )
            wrapped_length = len(f"## {_AGENTS_FILENAME}\n\n{document.strip()}")
            if wrapped_length > _AGENTS_MD_MAX_CHARS:
                raise LaunchPackageError(
                    "orchestrator_context_truncated",
                    f"materialized package document is {wrapped_length} "
                    "chars, exceeding the installed Hermes Agent loader's "
                    f"{_AGENTS_MD_MAX_CHARS}-char context-file floor; it "
                    "would be silently truncated before it ever reaches "
                    "the provider",
                )
        if write:
            instructions_path = self._materialize(
                snapshot.content_hash, document, _INSTRUCTIONS_FILENAME
            )
            agents_path = (
                self._materialize(
                    snapshot.content_hash, document, _AGENTS_FILENAME
                )
                if _uses_agents_md(adapter)
                else None
            )
        else:
            instructions_path = agents_directory / _INSTRUCTIONS_FILENAME
            agents_path = (
                agents_directory / _AGENTS_FILENAME
                if _uses_agents_md(adapter)
                else None
            )
        profile_raw = binding_payload.get("profile")
        profile = (
            profile_raw if isinstance(profile_raw, str) and profile_raw else None
        )
        unattended = binding_payload.get("unattended") is True
        package_id_raw = payload.get("package_id")
        package_id = (
            package_id_raw
            if isinstance(package_id_raw, str) and package_id_raw
            else None
        )
        policy_payload = payload.get("policy")
        resolved_policy_hash = _compute_policy_hash(
            policy_payload if isinstance(policy_payload, dict) else {}
        )
        return LaunchPackage(
            content_hash=snapshot.content_hash,
            role=role,
            runtime=runtime,
            model=model,
            capabilities=capabilities,
            instructions_path=instructions_path,
            required_skills=required_skills,
            optional_skills=optional_skills,
            goal=goal,
            provider=provider,
            agents_path=agents_path,
            package_id=package_id,
            # INFRA-215 (Slice A): digests the receipt needs -- computed
            # from the exact rendered document/raw goal text, never the
            # text itself.
            instructions_sha256=hashlib.sha256(
                document.encode("utf-8")
            ).hexdigest(),
            goal_sha256=hashlib.sha256(goal.encode("utf-8")).hexdigest(),
            policy_hash=resolved_policy_hash,
            profile=profile,
            unattended=unattended,
        )

    def _materialize(self, content_hash: str, document: str, filename: str) -> Path:
        """Write the rendered ``document`` once, immutably, under
        ``content_hash``, as ``filename``.

        A file that already exists is verified byte-for-byte against
        the exact document this content hash's snapshot renders to --
        never overwritten. A mismatch means something outside this
        module rewrote a supposedly immutable file (or a hash
        collision, which sha256 makes practically impossible), so it is
        refused loudly rather than silently launched. Called once per
        filename this content hash materializes (``instructions.md``
        always, plus ``AGENTS.md`` for a hermes-runtime package) -- each
        filename's own write-once/tamper check is independent, all
        rooted at the same ``root/<content_hash>/`` directory.
        """

        encoded = document.encode("utf-8")
        directory = self._root / content_hash
        path = directory / filename
        if path.exists():
            existing = path.read_bytes()
            if existing != encoded:
                raise LaunchPackageError(
                    "materialized_package_tampered",
                    f"materialized {filename} at {path} do not match "
                    f"the content bound to hash {content_hash!r}",
                )
            return path
        directory.mkdir(parents=True, exist_ok=True)
        tmp_path = directory / f"{filename}.tmp"
        tmp_path.write_bytes(encoded)
        tmp_path.replace(path)
        return path


@dataclass(frozen=True, slots=True)
class FrozenReplacementPackage:
    """One staged visible-takeover's frozen replacement launch-package
    identity (INFRA-302).

    Resolved exactly ONCE, at preflight time
    (``CmuxLeadSeater.preflight_resume_command``), from the same
    ``LaunchPackagePreview`` preflight itself validates the composed
    resume command against -- never re-derived from the cell's CURRENT
    (incumbent) worker generation the way ``_seat_command_parts``'s
    ordinary resolution does. The staged launch
    (``CmuxLeadSeater.stage``) reads this row back, unchanged, to
    compose the exact seat it creates, and refuses outright when a
    live re-resolution no longer names this same ``content_hash``.
    """

    cell_id: str
    session_id: str
    project_key: str
    role: str
    content_hash: str
    runtime: str
    model: str
    instructions_path: Path
    frozen_at: str


class FrozenReplacementPackages:
    """Durable carrier for :class:`FrozenReplacementPackage` rows, keyed
    by ``(cell_id, session_id)`` -- the staged takeover's own natural
    identity (INFRA-302).

    ``session_id`` is the exact replacement session
    ``ProjectCellService.prepare_takeover`` mints for this handoff, and
    returns UNCHANGED on an already-acknowledged retry (see its
    docstring) -- so the row one preflight call freezes is the exact
    row the later staged launch reads back, whether that launch runs
    in the same process or after a restart, with no separate
    handoff/permit identity required.

    FREEZE-ONCE (INFRA-302 packet 5, correcting the prior overwrite-in-
    place behavior): :meth:`freeze` never silently replaces an
    existing row for the same ``(cell_id, session_id)`` -- an existing
    row is either already identical (idempotent no-op) or is left
    exactly as it was, UNLESS the caller explicitly passes
    ``force=True``. ``CmuxLeadSeater.preflight_resume_command`` is the
    only caller, and it is the only place that knows whether a staged
    seat has already launched under the frozen identity
    (``CmuxSurfaceBindings.lead_seat_for``): with nothing launched yet,
    a live re-resolution that disagrees with a stale frozen row is a
    harmless attribution correction and is replaced with ``force=True``;
    once a staged seat exists, the SAME disagreement is a
    ``ReplacementPackageDrift`` refusal raised by the caller BEFORE
    ``freeze`` is ever called again -- the frozen identity and the
    running seat are left completely untouched.
    """

    def __init__(
        self, database: Database, *, now: Callable[[], datetime] | None = None
    ) -> None:
        self._database = database
        self._now = now or (lambda: datetime.now(UTC))

    def freeze(
        self,
        *,
        cell_id: str,
        session_id: str,
        project_key: str,
        role: str,
        preview: LaunchPackagePreview,
        force: bool = False,
    ) -> FrozenReplacementPackage:
        """Persist ``preview`` as the frozen replacement package for
        this staged takeover -- FREEZE-ONCE.

        An existing row for the exact same ``(cell_id, session_id)``
        that already names ``preview.content_hash`` is returned
        unchanged (no write). An existing row naming a DIFFERENT
        content hash is also returned unchanged -- the prior frozen
        identity is never silently replaced -- unless ``force=True``,
        the one supported way to explicitly supersede it (safe only
        BEFORE any seat has launched under the stale identity; see the
        class docstring). With no existing row, ``preview`` is frozen
        as the new one, exactly as before.
        """

        existing = self.get(cell_id, session_id)
        if existing is not None:
            if existing.content_hash == preview.content_hash:
                return existing
            if not force:
                return existing

        frozen_at = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO frozen_replacement_packages("
                "cell_id, session_id, project_key, role, content_hash, "
                "runtime, model, instructions_path, frozen_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(cell_id, session_id) DO UPDATE SET "
                "project_key = excluded.project_key, "
                "role = excluded.role, "
                "content_hash = excluded.content_hash, "
                "runtime = excluded.runtime, "
                "model = excluded.model, "
                "instructions_path = excluded.instructions_path, "
                "frozen_at = excluded.frozen_at",
                (
                    cell_id,
                    session_id,
                    project_key,
                    role,
                    preview.content_hash,
                    preview.runtime,
                    preview.model,
                    str(preview.instructions_path),
                    frozen_at,
                ),
            )
        return FrozenReplacementPackage(
            cell_id=cell_id,
            session_id=session_id,
            project_key=project_key,
            role=role,
            content_hash=preview.content_hash,
            runtime=preview.runtime,
            model=preview.model,
            instructions_path=preview.instructions_path,
            frozen_at=frozen_at,
        )

    def get(
        self, cell_id: str, session_id: str
    ) -> FrozenReplacementPackage | None:
        """The frozen replacement package for this exact staged
        takeover, or ``None`` when nothing was ever frozen for it."""

        row = self._database.execute(
            "SELECT cell_id, session_id, project_key, role, content_hash, "
            "runtime, model, instructions_path, frozen_at "
            "FROM frozen_replacement_packages "
            "WHERE cell_id = ? AND session_id = ?",
            (cell_id, session_id),
        ).fetchone()
        if row is None:
            return None
        return FrozenReplacementPackage(
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            project_key=str(row["project_key"]),
            role=str(row["role"]),
            content_hash=str(row["content_hash"]),
            runtime=str(row["runtime"]),
            model=str(row["model"]),
            instructions_path=Path(str(row["instructions_path"])),
            frozen_at=str(row["frozen_at"]),
        )

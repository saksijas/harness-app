"""INFRA-605: the rehearsal manifest -- one project's slow verification
pipeline, declared once.

A manifest lists ordered phases. Each phase names its command, the
checkout paths that can change its result (``inputs.tree``), its
relative cost, and whether a milestone is pinned after it. Inputs that
only grow -- schema migrations -- are declared once under
``append_only`` and owned by the one phase that applies them, so a new
migration extends a milestone instead of invalidating it (see
:mod:`hermes_orchestrator.rehearsal`).

The vocabulary is "rehearsal manifest" and "milestone" on purpose:
``manifests.py`` (candidate wake manifests) and ``checkpoints.py``
(worker checkpoint requests) already own the other names.

Loading refuses with a typed :class:`RehearsalRefused`:
``rehearsal_manifest_missing`` when the file does not exist and
``rehearsal_manifest_invalid`` when it does not parse or validate.
Nothing is written either way.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

_NAME = r"^[a-z0-9][a-z0-9_.-]*$"


class RehearsalRefused(RuntimeError):
    """A typed ``rehearse`` refusal. ``code`` is registered in
    :mod:`hermes_orchestrator.refusals`; ``detail`` names what failed."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _checkout_relative(value: str, *, what: str) -> str:
    """A path pattern inside the checkout: relative, never ``..``."""

    path = PurePosixPath(value)
    if not value.strip() or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{what} {value!r} must be a relative path in the checkout")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StoreSpec(_Model):
    """Where milestones live. The backends themselves are a later slice;
    the manifest names one so a plan is tied to its store."""

    backend: Literal["postgres-template", "sqlite-file"]
    namespace: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    connection_env: str | None = None
    root: str | None = None

    @model_validator(mode="after")
    def _backend_fields(self) -> StoreSpec:
        if self.backend == "postgres-template" and not self.connection_env:
            raise ValueError("store.connection_env is required for postgres-template")
        if self.backend == "sqlite-file" and not self.root:
            raise ValueError("store.root is required for sqlite-file")
        return self


class BaseSpec(_Model):
    """The raw starting state every run restores first.

    ``dump``: ``digest_file`` holds the dump's sha256 and is its
    identity. ``live-copy``: a read-only backup of ``path`` captured into
    the sqlite-file store by a run (never by a plan); its identity is the
    capture's sha256. A run recaptures on ``--no-resume`` or once the
    current capture is older than ``max_age_days``.
    """

    kind: Literal["dump", "live-copy"]
    path: str = Field(min_length=1)
    digest_file: str | None = None
    max_age_days: int = Field(default=7, ge=1)

    @model_validator(mode="after")
    def _dump_has_digest(self) -> BaseSpec:
        if self.kind == "dump" and not self.digest_file:
            raise ValueError("base.digest_file is required for kind: dump")
        return self


class EnvelopeSpec(_Model):
    """Inputs every phase shares; they fold into the first key."""

    tree: tuple[str, ...] = ()
    tool_versions: tuple[str, ...] = ()
    chain_key_version: str = Field(min_length=1)

    @field_validator("tree")
    @classmethod
    def _relative(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            _checkout_relative(item, what="envelope.tree entry")
        return value


class CommandSpec(_Model):
    argv: tuple[str, ...] = Field(min_length=1)


class AppendOnlySpec(_Model):
    """An ordered set that only grows (migrations).

    Entries are the direct children of ``tree`` whose name matches
    ``include`` and no ``exclude`` glob, ordered by name. ``apply`` runs
    only the new tail on resume; ``then`` commands rerun after it.

    ``companions`` are checkout paths that change together with the set
    (PR2: ``schema.prisma``, which every new migration edits). They are
    recorded with the set's entries: a milestone still matches when they
    changed alongside a new tail (the tail and ``then`` rebuild from
    them), but a companion change with no new entry is a real change and
    matches no milestone that recorded the set.
    """

    tree: str
    include: str = Field(default="*", min_length=1)
    exclude: tuple[str, ...] = ()
    order: Literal["name"] = "name"
    apply: CommandSpec
    then: tuple[tuple[str, ...], ...] = ()
    companions: tuple[str, ...] = ()

    @field_validator("tree")
    @classmethod
    def _relative(cls, value: str) -> str:
        return _checkout_relative(value, what="append_only tree")

    @field_validator("companions")
    @classmethod
    def _relative_companions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            _checkout_relative(item, what="append_only companions entry")
        return value


class BudgetSpec(_Model):
    max_total_gib: float = Field(gt=0)
    min_free_gib: float = Field(ge=0)
    keep_last: int | Literal["auto"] = 3
    full_run_estimate_seconds: int = Field(ge=1)
    #: An unpinned milestone is saved once the cost run since the last
    #: saved state reaches this.
    min_replay_cost: int = Field(default=300, ge=1)

    @field_validator("keep_last")
    @classmethod
    def _positive(cls, value: int | str) -> int | str:
        if isinstance(value, int) and value < 1:
            raise ValueError("budget.keep_last must be >= 1 or 'auto'")
        return value


class PhaseInputs(_Model):
    tree: tuple[str, ...] = ()
    append_only: tuple[str, ...] = ()

    @field_validator("tree")
    @classmethod
    def _relative(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            _checkout_relative(item, what="phase inputs.tree entry")
        return value


class PhaseSpec(_Model):
    name: str = Field(pattern=_NAME)
    argv: tuple[str, ...] = Field(min_length=1)
    cwd: str | None = None
    inputs: PhaseInputs = PhaseInputs()
    cost: int = Field(ge=1)
    milestone: bool = False
    final: bool = False
    #: Named ``hooks`` this phase leaves owing: a resume from a milestone
    #: taken past this phase runs them once before the first executed
    #: phase (PR2: the Prisma client regenerated by the cutover phase).
    after: tuple[str, ...] = ()

    @field_validator("cwd")
    @classmethod
    def _relative(cls, value: str | None) -> str | None:
        return None if value is None else _checkout_relative(value, what="cwd")

    @model_validator(mode="after")
    def _final_is_never_pinned(self) -> PhaseSpec:
        if self.final and self.milestone:
            raise ValueError(f"phase {self.name!r}: a final phase is never milestoned")
        return self


class RehearsalManifest(_Model):
    version: Literal[1]
    name: str = Field(pattern=_NAME)
    store: StoreSpec
    base: BaseSpec
    envelope: EnvelopeSpec
    append_only: dict[str, AppendOnlySpec] = {}
    hooks: dict[str, CommandSpec] = {}
    budget: BudgetSpec
    phases: tuple[PhaseSpec, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _base_fits_the_store(self) -> RehearsalManifest:
        # A live copy is captured into and restored from the sqlite-file
        # store; a template store restores only a dump.
        if (self.base.kind == "live-copy") != (self.store.backend == "sqlite-file"):
            raise ValueError(
                "base kind live-copy pairs with store backend sqlite-file, "
                "and dump with postgres-template"
            )
        return self

    @model_validator(mode="after")
    def _phases_consistent(self) -> RehearsalManifest:
        names = [phase.name for phase in self.phases]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate phase names: {', '.join(duplicates)}")
        for set_name in self.append_only:
            if not re.match(_NAME, set_name):
                raise ValueError(f"append_only set name {set_name!r} is invalid")
        owners: dict[str, str] = {}
        for phase in self.phases:
            for hook in phase.after:
                if hook not in self.hooks:
                    raise ValueError(
                        f"phase {phase.name!r} names undeclared hook {hook!r}"
                    )
            for set_name in phase.inputs.append_only:
                if set_name not in self.append_only:
                    raise ValueError(
                        f"phase {phase.name!r} names undeclared append_only "
                        f"set {set_name!r}"
                    )
                if set_name in owners:
                    raise ValueError(
                        f"append_only set {set_name!r} is applied by both "
                        f"{owners[set_name]!r} and {phase.name!r}"
                    )
                owners[set_name] = phase.name
        unowned = sorted(set(self.append_only) - set(owners))
        if unowned:
            raise ValueError(
                f"append_only sets applied by no phase: {', '.join(unowned)}"
            )
        return self

    def owner_index(self, set_name: str) -> int:
        """The index of the one phase that applies ``set_name``."""

        return next(
            index
            for index, phase in enumerate(self.phases)
            if set_name in phase.inputs.append_only
        )


@dataclass(frozen=True, slots=True)
class LoadedManifest:
    manifest: RehearsalManifest
    path: Path
    #: sha256 of the manifest file's bytes.
    digest: str


def load_manifest(path: Path) -> LoadedManifest:
    """Read and validate one manifest file; refuse typed, write nothing."""

    path = path.expanduser()
    if not path.is_file():
        raise RehearsalRefused(
            "rehearsal_manifest_missing", f"no rehearsal manifest at {path}"
        )
    raw = path.read_bytes()
    try:
        document = yaml.safe_load(raw)
        manifest = RehearsalManifest.model_validate(document)
    except (yaml.YAMLError, ValidationError) as error:
        detail = " ".join(str(error).split())
        raise RehearsalRefused(
            "rehearsal_manifest_invalid", f"{path}: {detail}"
        ) from error
    return LoadedManifest(
        manifest=manifest, path=path, digest=hashlib.sha256(raw).hexdigest()
    )

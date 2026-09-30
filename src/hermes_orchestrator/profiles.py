"""Opaque subscription profiles (Claude or Codex), probes, cooldowns, and leases."""

from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

import psutil
import yaml

import hermes_orchestrator.native_supervisor as _native_supervisor_module
from hermes_orchestrator.channel_names import (
    CHANNEL_SERVER_NAMES,
    control_env_names,
)
from hermes_orchestrator.native_supervisor import (
    EXIT_CHILD_FAILED,
    EXIT_COMPLETED,
    EXIT_DEADLINE_PASSED,
    EXIT_DEADLINE_UNENFORCED,
    EXIT_EXEC_FAILED,
    EXIT_NEVER_SPAWNED,
    EXIT_SNAPSHOT_FENCED,
    EXIT_SOURCE_DRIFT,
    OUTCOME_COMPLETED,
    OUTCOME_DEADLINE_KILLED,
    OUTCOME_EXEC_FAILED,
    OUTCOME_NEVER_SPAWNED,
    OUTCOME_SNAPSHOT_FENCED,
    OUTCOME_SOURCE_DRIFT,
    OUTCOME_UNENFORCED,
    POST_DEADLINE_BOUND_SECONDS,
    UNENFORCED_MARKER_NAME,
    UNKNOWN_CREATE_TIME,
    WATCHDOG_RECORD_NAME,
    directory_identity_fingerprint,
    group_is_gone,
    kill_group,
    read_lock_file_identity,
    write_unenforced_marker,
)
from hermes_orchestrator.provider_routes import MAX_ROUTE_SCRUBBED_KEYS

#: INFRA-388 correction e522c4c1: the stdlib-only supervisor script, run
#: by file path so the scrubbed native environment needs no PYTHONPATH.
NATIVE_SUPERVISOR_PATH = Path(_native_supervisor_module.__file__).resolve()

_ALIAS_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: Which subscription a ``config/profiles.yaml`` slot logs in to. An entry
#: that omits ``provider`` is ``claude`` -- every file written before
#: provider tagging existed loads unchanged. A ``claude`` slot's
#: ``config_dir`` is a ``CLAUDE_CONFIG_DIR``; a ``codex`` slot's is a
#: ``CODEX_HOME`` holding that account's own ``codex login``.
ProfileProvider = Literal["claude", "codex"]
PROFILE_PROVIDERS: tuple[ProfileProvider, ...] = ("claude", "codex")
DEFAULT_PROFILE_PROVIDER: ProfileProvider = "claude"

#: The environment variable each provider's CLI reads its account
#: directory from.
_PROVIDER_HOME_ENV: dict[str, str] = {
    "claude": "CLAUDE_CONFIG_DIR",
    "codex": "CODEX_HOME",
}

#: INFRA-388: the two credential-store families the runtime keeps apart.
#: A ``seat`` is a mutable worker profile slot (:class:`ProfileRegistry`,
#: ``config/profiles.yaml``) whose credential store the runtime may
#: rewrite (an access-only mirror, a rollback). A ``canonical`` account
#: store (:class:`AccountRegistry`, ``config/accounts.yaml``) holds an
#: enrolled account's COMPLETE, natively renewable credential and is
#: READ-ONLY for the runtime: adopted from, never written. Both families
#: may use the same alias text -- the live layout does (seat ``max-a``
#: under ``~/.claude-max-a`` and canonical ``max-a`` under
#: ``~/.claude-accounts/max-a`` are DIFFERENT accounts) -- so every
#: lookup names its kind explicitly; there is no bare-alias API.
StoreKind = Literal["canonical", "seat"]
STORE_KINDS: tuple[StoreKind, ...] = ("canonical", "seat")

#: ``ClaudeProfileProbe`` reason for a profile whose native login has
#: expired or been revoked (``loggedIn`` false). INFRA-388: distinct from
#: ``not_first_party_subscription`` (a live login on the wrong plan or
#: provider) and NEVER a capacity signal -- login expiry is a credential
#: fact and produces no ``profile_capacity_observations`` row anywhere.
NOT_LOGGED_IN_REASON = "not_logged_in"


def store_kind_of(value: object) -> StoreKind:
    """Validate a caller-supplied store kind (CLI/operator input)."""

    if value not in STORE_KINDS:
        raise ValueError(f"store kind must be one of {STORE_KINDS}, not {value!r}")
    return value  # type: ignore[return-value]


# INFRA-192: the single source of truth for what a first-party Max child
# environment must never inherit lives in provider_routes.
_SCRUBBED_ENVIRONMENT_KEYS = MAX_ROUTE_SCRUBBED_KEYS

#: INFRA-610 (correction 8364c2c5 E): fixed entries every seat and
#: child launch carries, overriding any inherited value (a respawned
#: seat keeps them through ``cmux.managed_resume_env_prefix``). Vitest
#: browser mode writes a ``__traces__`` folder per run, and those
#: folders filled the disk of live worktrees; no Harness launch needs
#: them. Vitest itself does NOT read this variable: it takes effect
#: only where a project's vitest config reads
#: ``process.env.VITEST_BROWSER_TRACE`` into ``browser.trace.mode``.
#: jo-loans' ``packages/shared-components/vitest.config.ts`` hard-codes
#: ``trace.mode`` today (a follow-up in that repo).
LAUNCH_ENV_OVERRIDES: dict[str, str] = {"VITEST_BROWSER_TRACE": "off"}


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    """Non-secret configuration for one opaque Claude profile slot."""

    alias: str
    config_dir: Path
    #: INFRA-406: the directory this slot launched from BEFORE
    #: ``config/seats.yaml`` moved it (its ``profiles.yaml`` directory),
    #: set only on a registry derived by :func:`registry_for_launch`.
    #: ``None`` = this IS the ``profiles.yaml`` directory. Its one
    #: consumer is the live-process seat-root proof, which accepts a
    #: process still running on the old directory (no forced restart).
    legacy_config_dir: Path | None = None
    #: Which subscription this slot is logged in to (``claude`` or
    #: ``codex``). Last and defaulted so every construction that
    #: predates provider tagging keeps meaning a Claude slot.
    provider: ProfileProvider = DEFAULT_PROFILE_PROVIDER


class ProfileRegistry:
    """Validated registry of one or more subscription profile slots.

    Any non-empty list of profiles is accepted, provided every alias is
    unique and every config directory is unique -- there is no fixed
    slot count and no fixed provider mix: one Claude slot, two Codex
    slots, one Codex plus two Claude, and so on. Scheduling order is
    preserved exactly as given in the configuration file.

    :attr:`profiles` returns the CLAUDE slots only. Every consumer that
    predates provider tagging -- the ``claude auth status`` probe,
    bootstrap, Keychain account switching, credential renewal, seat
    stores, the usage census -- is Claude-specific, and reading
    ``profiles`` keeps a Codex slot out of all of them by construction.
    Provider-aware consumers (the :class:`ProfilePool`, the Codex seat
    launch) read :attr:`all_profiles`. :meth:`get` resolves any alias.
    """

    def __init__(self, profiles: tuple[ProfileConfig, ...]) -> None:
        self._all_profiles = profiles
        self._profiles = tuple(
            profile for profile in profiles if profile.provider == "claude"
        )
        self._by_alias = {profile.alias: profile for profile in profiles}

    @classmethod
    def load(cls, path: Path) -> ProfileRegistry:
        """Load an identity-free YAML profile registry."""

        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        if not isinstance(document, dict) or set(document) != {"profiles"}:
            raise ValueError("profile configuration must contain only profiles")
        raw_profiles = document["profiles"]
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise ValueError("profile configuration must define at least one profile")

        profiles: list[ProfileConfig] = []
        for raw in raw_profiles:
            if (
                not isinstance(raw, dict)
                or not {"alias", "config_dir"} <= set(raw)
                or not set(raw) <= {"alias", "config_dir", "provider"}
            ):
                raise ValueError(
                    "each profile requires alias and config_dir, and may set "
                    "only provider besides"
                )
            alias = raw["alias"]
            config_dir = raw["config_dir"]
            provider = raw.get("provider", DEFAULT_PROFILE_PROVIDER)
            if not isinstance(alias, str) or not _ALIAS_PATTERN.fullmatch(alias):
                raise ValueError("profile alias must be opaque lowercase text")
            if not isinstance(config_dir, str) or not config_dir:
                raise ValueError("profile config_dir must be a non-empty path")
            if provider not in PROFILE_PROVIDERS:
                raise ValueError(
                    f"profile {alias!r} provider must be one of "
                    f"{list(PROFILE_PROVIDERS)}, not {provider!r}"
                )
            resolved_dir = Path(config_dir).expanduser()
            if not resolved_dir.is_absolute():
                resolved_dir = path.parent / resolved_dir
            profiles.append(
                ProfileConfig(
                    alias, resolved_dir.resolve(strict=False), provider=provider
                )
            )

        aliases = {profile.alias for profile in profiles}
        directories = {profile.config_dir for profile in profiles}
        if len(aliases) != len(profiles) or len(directories) != len(profiles):
            raise ValueError("profile aliases and config directories must be unique")
        return cls(tuple(profiles))

    @property
    def profiles(self) -> tuple[ProfileConfig, ...]:
        """Return the CLAUDE profiles in stable scheduling order (see the
        class docstring for why Codex slots are left out)."""

        return self._profiles

    @property
    def all_profiles(self) -> tuple[ProfileConfig, ...]:
        """Return every profile, of every provider, in scheduling order."""

        return self._all_profiles

    def profiles_for(self, provider: str) -> tuple[ProfileConfig, ...]:
        """Return one provider's profiles in stable scheduling order."""

        return tuple(
            profile for profile in self._all_profiles if profile.provider == provider
        )

    def get(self, alias: str) -> ProfileConfig:
        """Return one profile or raise for an unknown opaque alias."""

        try:
            return self._by_alias[alias]
        except KeyError as error:
            raise ValueError(f"unknown profile alias: {alias}") from error

    def launch_env(self, alias: str, base: Mapping[str, str]) -> dict[str, str]:
        """Build a first-party-only child environment for a profile."""

        profile = self.get(alias)
        environment = {
            key: value
            for key, value in base.items()
            if key not in _SCRUBBED_ENVIRONMENT_KEYS
            and key not in _PROVIDER_HOME_ENV.values()
        }
        environment.update(LAUNCH_ENV_OVERRIDES)
        environment[_PROVIDER_HOME_ENV[profile.provider]] = str(profile.config_dir)
        return environment


@dataclass(frozen=True, slots=True)
class AccountConfig:
    """Non-secret configuration for one CANONICAL account store
    (INFRA-388): the directory whose native ``claude`` login holds the
    enrolled account's complete credential. Read-only for the runtime."""

    alias: str
    config_dir: Path


def _load_alias_dir_list(path: Path, *, key: str) -> list[tuple[str, Path]]:
    """The one YAML shape both registries share: ``{<key>: [{alias,
    config_dir}, ...]}`` -- validated exactly like
    :meth:`ProfileRegistry.load` (no extra keys, opaque lowercase
    aliases, non-empty paths resolved against the file's directory)."""

    with path.open(encoding="utf-8") as stream:
        document = yaml.safe_load(stream)
    if not isinstance(document, dict) or set(document) != {key}:
        raise ValueError(f"{key} configuration must contain only {key}")
    raw_entries = document[key]
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError(f"{key} configuration must define at least one entry")
    entries: list[tuple[str, Path]] = []
    for raw in raw_entries:
        if not isinstance(raw, dict) or set(raw) != {"alias", "config_dir"}:
            raise ValueError(f"each {key} entry requires only alias and config_dir")
        alias = raw["alias"]
        config_dir = raw["config_dir"]
        if not isinstance(alias, str) or not _ALIAS_PATTERN.fullmatch(alias):
            raise ValueError(f"{key} alias must be opaque lowercase text")
        if not isinstance(config_dir, str) or not config_dir:
            raise ValueError(f"{key} config_dir must be a non-empty path")
        resolved_dir = Path(config_dir).expanduser()
        if not resolved_dir.is_absolute():
            resolved_dir = path.parent / resolved_dir
        entries.append((alias, resolved_dir.resolve(strict=False)))
    return entries


def _same_existing_directory(left: Path, right: Path) -> bool:
    """INFRA-406: two spellings of ONE existing directory (a case-variant
    path on a case-insensitive filesystem) that the string comparison in
    :func:`_same_or_nested` cannot see."""

    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _same_or_nested(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


class AccountRegistry:
    """Validated registry of CANONICAL account stores (INFRA-388), kept
    in a namespace distinct from the seat :class:`ProfileRegistry` it is
    checked against.

    Invariants (refused at construction, ``ValueError``):

    - canonical aliases are unique, canonical directories are unique;
    - with ``seats`` given, no canonical ``config_dir`` equals, contains
      or is contained in any seat ``config_dir``. A directory that a
      Builder launches from (a seat) is mutable and is NEVER a trusted
      canonical source -- the legacy layout, where ``~/.claude-max-*``
      doubled as both, is exactly the overlap this refuses. Migration
      rule: enrol each account ONCE into its own canonical directory
      (``~/.claude-accounts/<alias>``) with a native login; leave the
      legacy seat directory as a seat; never copy a seat credential into
      a canonical alias and never auto-enrol a seat's account as
      canonical.

    Aliases are NOT shared between kinds: canonical ``max-a`` and seat
    ``max-a`` are unrelated entries (on the operator's host they are
    different accounts), so every method takes an explicit ``kind``.
    """

    def __init__(
        self,
        accounts: tuple[AccountConfig, ...],
        *,
        seats: ProfileRegistry | None = None,
    ) -> None:
        aliases = {account.alias for account in accounts}
        directories = {account.config_dir for account in accounts}
        if len(aliases) != len(accounts) or len(directories) != len(accounts):
            raise ValueError("account aliases and config directories must be unique")
        if seats is not None:
            self.check_disjoint(accounts, seats)
        self._accounts = accounts
        self._by_alias = {account.alias: account for account in accounts}
        self._seats = seats

    @staticmethod
    def check_disjoint(
        accounts: tuple[AccountConfig, ...], seats: ProfileRegistry
    ) -> None:
        """The canonical/seat directory invariant, as a standalone check
        so a composition site can prove it against any seat registry."""

        for account in accounts:
            canonical = account.config_dir.resolve(strict=False)
            for profile in seats.profiles:
                seat = profile.config_dir.resolve(strict=False)
                if _same_or_nested(canonical, seat) or _same_existing_directory(
                    canonical, seat
                ):
                    raise ValueError(
                        f"canonical account {account.alias!r} config_dir "
                        f"{account.config_dir} overlaps seat profile "
                        f"{profile.alias!r} config_dir {profile.config_dir}; a "
                        "mutable seat directory is never a canonical account "
                        "store"
                    )

    @classmethod
    def load(
        cls, path: Path, *, seats: ProfileRegistry | None = None
    ) -> AccountRegistry:
        """Load ``config/accounts.yaml`` (``{accounts: [{alias,
        config_dir}, ...]}``) and prove the invariants against ``seats``."""

        entries = _load_alias_dir_list(path, key="accounts")
        return cls(
            tuple(AccountConfig(alias, directory) for alias, directory in entries),
            seats=seats,
        )

    @classmethod
    def load_optional(
        cls, path: Path, *, seats: ProfileRegistry | None = None
    ) -> AccountRegistry:
        """:meth:`load` when ``path`` exists, else an EMPTY registry (no
        canonical stores enrolled) -- the file is optional."""

        if not path.exists():
            return cls((), seats=seats)
        return cls.load(path, seats=seats)

    @property
    def accounts(self) -> tuple[AccountConfig, ...]:
        """Canonical accounts in stable configuration order."""

        return self._accounts

    @property
    def seats(self) -> ProfileRegistry | None:
        return self._seats

    def get(self, kind: StoreKind, alias: str) -> AccountConfig | ProfileConfig:
        """One canonical account or one seat profile, by explicit kind.
        Raises ``ValueError`` for an unknown kind or alias."""

        store_kind_of(kind)
        if kind == "canonical":
            try:
                return self._by_alias[alias]
            except KeyError as error:
                raise ValueError(f"unknown canonical account alias: {alias}") from error
        if self._seats is None:
            raise ValueError("no seat registry is bound to this account registry")
        return self._seats.get(alias)

    def config_dir(self, kind: StoreKind, alias: str) -> Path:
        return self.get(kind, alias).config_dir

    def launch_env(
        self, kind: StoreKind, alias: str, base: Mapping[str, str]
    ) -> dict[str, str]:
        """A first-party-only child environment for ``(kind, alias)`` --
        the same scrub :meth:`ProfileRegistry.launch_env` applies."""

        environment = {
            key: value
            for key, value in base.items()
            if key not in _SCRUBBED_ENVIRONMENT_KEYS
        }
        environment["CLAUDE_CONFIG_DIR"] = str(self.config_dir(kind, alias))
        return environment

    def kind_of(self, config_dir: Path) -> StoreKind | None:
        """Which family ``config_dir`` belongs to: ``"canonical"`` when it
        equals or lies inside a registered canonical directory (checked
        FIRST -- protection wins over any overlap), ``"seat"`` when it is
        exactly a registered seat directory, else ``None`` (unregistered:
        never writable by the runtime)."""

        target = Path(os.path.realpath(config_dir))
        for account in self._accounts:
            canonical = Path(os.path.realpath(account.config_dir))
            if target == canonical or target.is_relative_to(canonical):
                return "canonical"
        if self._seats is not None:
            for profile in self._seats.profiles:
                if target == Path(os.path.realpath(profile.config_dir)):
                    return "seat"
        return None

    def alias_of(self, kind: StoreKind, config_dir: Path) -> str | None:
        """The alias registered for ``config_dir`` under ``kind``."""

        target = Path(os.path.realpath(config_dir))
        entries: tuple[AccountConfig | ProfileConfig, ...] = (
            self._accounts
            if kind == "canonical"
            else (self._seats.profiles if self._seats is not None else ())
        )
        for entry in entries:
            if Path(os.path.realpath(entry.config_dir)) == target:
                return entry.alias
        return None


#: INFRA-406: a seat-private store is NOT a third store family. It is a
#: config directory (and the Keychain item Claude Code derives from it)
#: that a managed seat LAUNCHES from once ``config/seats.yaml`` enables
#: the model: one directory per pool slot alias under a configured seat
#: root, disjoint from every account directory, and registered as that
#: slot's ``seat`` directory by :func:`registry_for_launch`. So
#: :data:`STORE_KINDS` keeps its two INFRA-388 members, the stored login
#: stays ``canonical`` and unwritable, and the seat directory stays
#: ``seat`` and writable -- with no new kind, no new refusal and no
#: change to :class:`AccountRegistry`.

#: Where ``config/seats.yaml`` says an account's STORED login lives:
#: ``profiles`` = the alias's ``config/profiles.yaml`` directory (the
#: live layout: ``~/.claude-max-<x>``), ``accounts`` = the alias's
#: ``config/accounts.yaml`` canonical directory.
StoredLoginSource = Literal["profiles", "accounts"]
STORED_LOGIN_SOURCES: tuple[StoredLoginSource, ...] = ("profiles", "accounts")

DEFAULT_SEAT_ROOT = "~/.claude-seats"

#: The one layout refusal. Cleared by editing ``config/seats.yaml`` so
#: ``seat_root`` is outside every ``profiles.yaml``/``accounts.yaml``
#: directory (or by deleting the file: model disabled).
SEAT_ROOT_OVERLAPS_ACCOUNT_DIR = "seat_root_overlaps_account_dir"

#: NON-GATING: ``stored_logins: accounts`` names a stored-login source
#: that ``config/accounts.yaml`` does not register for every slot alias.
#: Those aliases keep launching from their ``profiles.yaml`` directories
#: -- never from a private directory nothing can seed. Cleared by adding
#: them to ``config/accounts.yaml`` or by ``stored_logins: profiles``.
SEATS_STORED_LOGIN_UNRESOLVED = "seats_stored_login_unresolved"


def claude_keychain_service(config_dir: Path) -> str:
    """The Keychain service name Claude Code derives for a launch
    directory: ``Claude Code-credentials-`` + the first 8 hex of
    ``sha256(str(config_dir))``. The same derivation as
    ``account_switch.SecurityCommandCredentialStore._service`` (a test
    pins the two together); it lives here because this module cannot
    import ``account_switch``. A NAME only -- no Keychain access."""

    digest = hashlib.sha256(str(config_dir).encode("utf-8")).hexdigest()[:8]
    return "Claude Code-credentials-" + digest


class SeatLayoutError(ValueError):
    """A seat-store path was requested from a layout that cannot give
    one. ``reason`` is the typed refusal (today only
    :data:`SEAT_ROOT_OVERLAPS_ACCOUNT_DIR`); the message names the
    configuration edit that clears it and never a credential value."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class SeatStorePaths:
    """Where one pool slot's seat-private store lives. Non-secret."""

    slot_alias: str
    #: The seat's launch-time ``CLAUDE_CONFIG_DIR``.
    config_dir: Path
    #: The Keychain service name Claude Code derives for ``config_dir``
    #: (:func:`claude_keychain_service`).
    keychain_service: str
    #: The slot's existing ``profiles.yaml`` directory: the target of the
    #: seat's ``projects``/``plugins``/``skills`` symlinks.
    slot_dir: Path


class SeatStoreLayout:
    """INFRA-406: maps a pool slot alias to its seat-private config
    directory, ``<seat_root>/<slot alias>``.

    ``config/seats.yaml`` (optional) enables the model::

        enabled: true
        seat_root: ~/.claude-seats      # optional, this is the default
        stored_logins: profiles         # optional: profiles | accounts

    Absent file, or ``enabled: false`` = model DISABLED = the legacy
    layout exactly as before this class existed (:attr:`enabled` is
    false, :meth:`launch_dir` answers the ``profiles.yaml`` directory).
    Deleting the file is the rollback.

    The ONE layout invariant: the seat root neither equals, contains nor
    lies inside any ``profiles.yaml`` or ``accounts.yaml`` directory.
    A violating layout still CONSTRUCTS (the daemon keeps running) but
    hands out no path: :attr:`refusal` names
    :data:`SEAT_ROOT_OVERLAPS_ACCOUNT_DIR`, :meth:`for_slot` raises
    :class:`SeatLayoutError`, and a seed refuses with zero writes. It is
    cleared by fixing ``seat_root`` in ``config/seats.yaml``.
    """

    def __init__(
        self,
        slots: ProfileRegistry,
        *,
        enabled: bool = False,
        seat_root: Path | None = None,
        stored_logins: StoredLoginSource = "profiles",
        accounts: AccountRegistry | None = None,
    ) -> None:
        if stored_logins not in STORED_LOGIN_SOURCES:
            raise ValueError(
                f"stored_logins must be one of {STORED_LOGIN_SOURCES}, "
                f"not {stored_logins!r}"
            )
        root = seat_root if seat_root is not None else Path(DEFAULT_SEAT_ROOT)
        self._slots = slots
        self._accounts = accounts
        self._enabled = enabled
        self._seat_root = Path(os.path.realpath(root.expanduser()))
        self._stored_logins: StoredLoginSource = stored_logins
        self._overlap = self._find_overlap() if enabled else None
        self._unresolved = self._find_unresolved() if enabled else ()

    @classmethod
    def disabled(cls, slots: ProfileRegistry) -> SeatStoreLayout:
        """The legacy model: what an absent ``config/seats.yaml`` means."""

        return cls(slots, enabled=False)

    @classmethod
    def load_optional(
        cls,
        path: Path,
        *,
        slots: ProfileRegistry,
        accounts: AccountRegistry | None = None,
    ) -> SeatStoreLayout:
        """Load ``config/seats.yaml``; an absent file is the DISABLED
        layout. A malformed file (unknown keys, wrong types) raises
        ``ValueError`` like every other configuration loader; an
        overlapping ``seat_root`` does NOT raise (class docstring)."""

        if not path.exists():
            return cls.disabled(slots)
        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        allowed = {"enabled", "seat_root", "stored_logins"}
        if (
            not isinstance(document, dict)
            or "enabled" not in document
            or not set(document) <= allowed
        ):
            raise ValueError(
                "seats configuration requires enabled and allows only "
                "seat_root and stored_logins"
            )
        enabled = document["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("seats enabled must be true or false")
        raw_root = document.get("seat_root", DEFAULT_SEAT_ROOT)
        if not isinstance(raw_root, str) or not raw_root:
            raise ValueError("seats seat_root must be a non-empty path")
        seat_root = Path(raw_root).expanduser()
        if not seat_root.is_absolute():
            seat_root = path.parent / seat_root
        return cls(
            slots,
            enabled=enabled,
            seat_root=seat_root,
            stored_logins=document.get("stored_logins", "profiles"),
            accounts=accounts,
        )

    def _account_dirs(self) -> list[tuple[str, Path]]:
        entries = [
            (f"profiles.yaml {profile.alias!r}", profile.config_dir)
            for profile in self._slots.profiles
        ]
        if self._accounts is not None:
            entries.extend(
                (f"accounts.yaml {account.alias!r}", account.config_dir)
                for account in self._accounts.accounts
            )
        return entries

    def _find_unresolved(self) -> tuple[str, ...]:
        """Slot aliases whose STORED login this layout cannot resolve --
        only possible with ``stored_logins: accounts``, when
        ``config/accounts.yaml`` registers no canonical directory for
        the alias. Such an alias keeps launching from its
        ``profiles.yaml`` directory (:meth:`launch_dir`): a private
        directory nothing can ever seed would be strictly worse."""

        if self._overlap is not None or self._stored_logins != "accounts":
            return ()
        unresolved = []
        for profile in self._slots.profiles:
            try:
                self.account_dir(profile.alias)
            except ValueError:
                unresolved.append(profile.alias)
        return tuple(unresolved)

    def _find_overlap(self) -> str | None:
        for label, directory in self._account_dirs():
            if _same_or_nested(self._seat_root, Path(os.path.realpath(directory))):
                return (
                    f"seat_root {self._seat_root} overlaps {label} directory "
                    f"{directory}; set seat_root in config/seats.yaml to a "
                    "directory outside every account directory"
                )
        return None

    @property
    def enabled(self) -> bool:
        """Whether seats launch from seat-private directories."""

        return self._enabled

    @property
    def seat_root(self) -> Path:
        return self._seat_root

    @property
    def stored_logins(self) -> StoredLoginSource:
        return self._stored_logins

    @property
    def stored_login_unresolved(self) -> tuple[str, ...]:
        """See :meth:`_find_unresolved`. Empty for every usable layout."""

        return self._unresolved

    @property
    def refusal(self) -> SeatLayoutError | None:
        """The layout refusal, or ``None`` for a usable (or disabled)
        layout. Never raised by construction -- see the class docstring."""

        if self._overlap is None:
            return None
        return SeatLayoutError(SEAT_ROOT_OVERLAPS_ACCOUNT_DIR, self._overlap)

    def for_slot(self, alias: str) -> SeatStorePaths:
        """The seat-private paths of pool slot ``alias``. Pure: touches
        no file and no Keychain. Raises ``ValueError`` for an alias that
        is not a ``profiles.yaml`` slot and :class:`SeatLayoutError` for
        an overlapping layout. Valid on a DISABLED layout too (it answers
        where the store WOULD live); ask :attr:`enabled` /
        :meth:`launch_dir` for what a launch uses."""

        slot = self._slots.get(alias)
        refusal = self.refusal
        if refusal is not None:
            raise refusal
        config_dir = self._seat_root / slot.alias
        return SeatStorePaths(
            slot_alias=slot.alias,
            config_dir=config_dir,
            keychain_service=claude_keychain_service(config_dir),
            slot_dir=slot.config_dir,
        )

    def launch_dir(self, alias: str) -> Path:
        """The ``CLAUDE_CONFIG_DIR`` a NEW launch of slot ``alias`` uses:
        the seat-private directory when enabled, else the legacy
        ``profiles.yaml`` directory (today's behaviour).

        An alias in :attr:`stored_login_unresolved` also keeps the legacy
        directory: it has a login there, and a private directory no seed
        can fill would only launch it logged out."""

        if not self._enabled or alias in self._unresolved:
            return self.legacy_dir(alias)
        return self.for_slot(alias).config_dir

    def legacy_dir(self, alias: str) -> Path:
        """Slot ``alias``'s own ``profiles.yaml`` directory: what it
        launches from today, and what a launch falls back to. Answers on
        EVERY layout, a refusing one included. Raises ``ValueError`` for
        an unknown alias."""

        return self._slots.get(alias).config_dir

    def account_dir(self, account_alias: str) -> Path:
        """The directory holding ``account_alias``'s STORED login, per
        ``stored_logins``. READ-ONLY for every INFRA-406 operation.
        Raises ``ValueError`` for an unknown alias."""

        if self._stored_logins == "accounts":
            if self._accounts is None:
                raise ValueError(
                    "stored_logins is 'accounts' but no account registry is bound"
                )
            return self._accounts.config_dir("canonical", account_alias)
        return self._slots.get(account_alias).config_dir

    def is_private(self, config_dir: Path) -> bool:
        """True when ``config_dir`` is a seat-private directory of this
        layout: enabled, usable, and exactly ``<seat_root>/<slot alias>``
        (symlinks resolved). False for every account directory."""

        if not self._enabled or self._overlap is not None:
            return False
        target = Path(os.path.realpath(config_dir))
        return any(
            target == self._seat_root / profile.alias
            for profile in self._slots.profiles
        )


ACCOUNTS_CONFIG_ABSENT = "accounts_config_absent"
ACCOUNTS_CONFIG_INVALID = "accounts_config_invalid"


def stored_login_config_finding(config_root: Path) -> dict[str, str] | None:
    """INFRA-406: the ONE non-gating diagnostic about the stored-login
    configuration under ``config_root`` (``<repo_root>/config``).

    ``config/accounts.yaml`` is authoritative when present. Two states
    leave every stored login unprotected or the account tooling unable
    to compose, and both used to be silent:

    - ``accounts_config_absent``: no ``accounts.yaml`` -- no directory is
      canonical, so every ``profiles.yaml`` directory is a writable seat
      and the INFRA-388 write guard protects nothing;
    - ``accounts_config_invalid``: the file does not load against
      ``profiles.yaml`` -- most importantly a launch directory that is
      ALSO registered canonical (the loader refuses the overlap), which
      makes the watchdog, renewal and ``account_switch`` compositions
      raise instead of running.

    Returns ``None`` when the configuration loads. Never raises, never
    gates anything: callers journal/print it and carry on. The detail
    names file paths and aliases only."""

    accounts_path = config_root / "accounts.yaml"
    if not accounts_path.exists():
        return {
            "finding": ACCOUNTS_CONFIG_ABSENT,
            "detail": (
                f"{accounts_path} is absent: no stored login is registered "
                "canonical, so every profiles.yaml directory is a writable seat"
            ),
            "clears_with": f"create {accounts_path} (config/accounts.example.yaml)",
        }
    try:
        seats = ProfileRegistry.load(config_root / "profiles.yaml")
        AccountRegistry.load(accounts_path, seats=seats)
    except (ValueError, OSError, yaml.YAMLError) as error:
        return {
            "finding": ACCOUNTS_CONFIG_INVALID,
            "detail": f"{type(error).__name__}: {error}",
            "clears_with": (
                f"fix {accounts_path} (no canonical config_dir may be, contain "
                "or lie inside a profiles.yaml launch directory) or delete it"
            ),
        }
    return None


SEATS_CONFIG_INVALID = "seats_config_invalid"


def registry_for_launch(
    slots: ProfileRegistry, layout: SeatStoreLayout
) -> ProfileRegistry:
    """INFRA-406: the registry EVERY launch and every composition is
    given -- ``slots`` with each ``config_dir`` replaced by the slot's
    seat-private launch directory (:meth:`SeatStoreLayout.launch_dir`)
    and the original kept as
    :attr:`ProfileConfig.legacy_config_dir`.

    Derived ONCE where the registry is loaded, so every consumer of a
    profile directory -- the launch env, the cmux seater, restart
    recovery, ``account_switch._config_dir``/``_store_kind``, hook
    installation, profile bootstrap, transcript globs, the dashboard --
    follows with no edit of its own. A disabled layout, and a layout
    whose ``seat_root`` refuses, return ``slots`` unchanged: absent
    ``config/seats.yaml`` is byte-identical to the behaviour before this
    function existed, and deleting the file is the rollback."""

    if not layout.enabled or layout.refusal is not None:
        return slots
    # Seat stores are Claude-only: a Codex slot keeps its own CODEX_HOME.
    return ProfileRegistry(
        tuple(
            ProfileConfig(
                profile.alias,
                layout.launch_dir(profile.alias),
                legacy_config_dir=profile.config_dir,
            )
            if profile.provider == "claude"
            else profile
            for profile in slots.all_profiles
        )
    )


def registry_for_stored_logins(
    slots: ProfileRegistry, layout: SeatStoreLayout
) -> ProfileRegistry:
    """INFRA-406: ``slots`` with each ``config_dir`` replaced by the
    directory holding that alias's STORED login
    (:meth:`SeatStoreLayout.account_dir`).

    This is what the OPERATOR's own ``claude`` / ``claude-<alias>``
    shell functions resolve once the layout is enabled. They forward to
    the same ``claude-launch --route`` wrapper a managed seat uses, so
    without this an ad-hoc pane would run in the SAME seat-private
    directory as the running seat, and a ``/login`` there would leave a
    complete credential the seed then honors forever -- silently
    pinning that seat to whatever identity the operator chose. Pointed
    at the stored login instead, that ``/login`` refreshes the stored
    login, which is also the documented way to clear an expired one.

    A disabled or refusing layout returns ``slots`` unchanged, and so
    does an alias whose stored login the layout cannot resolve.
    """

    if not layout.enabled or layout.refusal is not None:
        return slots
    entries = []
    for profile in slots.all_profiles:
        if profile.provider != "claude":
            entries.append(profile)
            continue
        try:
            directory = layout.account_dir(profile.alias)
        except ValueError:
            directory = profile.config_dir
        entries.append(ProfileConfig(profile.alias, directory))
    return ProfileRegistry(tuple(entries))


@dataclass(frozen=True, slots=True)
class LaunchProfiles:
    """What one composition needs to know about where seats launch."""

    #: ``config/profiles.yaml`` exactly as written: the slot directories.
    slots: ProfileRegistry
    #: The seat-store layout ``config/seats.yaml`` asked for (disabled
    #: when the file is absent, invalid or refuses).
    layout: SeatStoreLayout
    #: The registry to compose everything with (:func:`registry_for_launch`).
    registry: ProfileRegistry
    #: A NON-GATING diagnostic, same shape as
    #: :func:`stored_login_config_finding`, or ``None``.
    finding: dict[str, str] | None = None


def load_launch_profiles(
    profiles_path: Path, *, accounts: AccountRegistry | None = None
) -> LaunchProfiles:
    """Load ``config/profiles.yaml`` and, beside it, the optional
    ``config/seats.yaml``, and answer the registry every composition
    uses (:func:`registry_for_launch`).

    ``profiles.yaml`` is authoritative and still raises when it is
    unusable. ``seats.yaml`` never is: an unreadable, malformed or
    overlapping file leaves seats launching from their ``profiles.yaml``
    directories exactly as before and reports one finding the caller
    journals and carries on with. There is nothing to refuse, because
    the state it describes IS the previous, working behaviour."""

    slots = ProfileRegistry.load(profiles_path)
    seats_path = profiles_path.parent / "seats.yaml"
    if accounts is None:
        # For the seat_root overlap check only, and only when the caller
        # has not already loaded them: an unloadable accounts.yaml is
        # main's own non-gating finding, never this loader's problem.
        with contextlib.suppress(ValueError, OSError, yaml.YAMLError):
            accounts = AccountRegistry.load_optional(
                profiles_path.parent / "accounts.yaml", seats=slots
            )
    try:
        layout = SeatStoreLayout.load_optional(
            seats_path, slots=slots, accounts=accounts
        )
    except (ValueError, OSError, yaml.YAMLError) as error:
        return LaunchProfiles(
            slots,
            SeatStoreLayout.disabled(slots),
            slots,
            finding={
                "finding": SEATS_CONFIG_INVALID,
                "detail": f"{type(error).__name__}: {error}",
                "clears_with": (
                    f"fix {seats_path} (config/seats.example.yaml) or delete "
                    "it; seats launch from their profiles.yaml directories "
                    "meanwhile"
                ),
            },
        )
    refusal = layout.refusal
    finding: dict[str, str] | None = None
    if refusal is not None:
        finding = {
            "finding": refusal.reason,
            "detail": refusal.detail,
            "clears_with": (
                f"fix seat_root in {seats_path} or delete the file; seats "
                "launch from their profiles.yaml directories meanwhile"
            ),
        }
    elif layout.stored_login_unresolved:
        # NON-GATING and per-alias: the layout stays enabled and every
        # resolvable alias still launches private. The named ones keep
        # their profiles.yaml directory rather than a private directory
        # no seed could ever fill.
        named = ", ".join(layout.stored_login_unresolved)
        finding = {
            "finding": SEATS_STORED_LOGIN_UNRESOLVED,
            "detail": (
                f"{seats_path} sets stored_logins: accounts, but "
                "config/accounts.yaml registers no canonical directory for "
                f"slot alias(es) {named}; they keep launching from their "
                "profiles.yaml directories"
            ),
            "clears_with": (
                f"add {named} to config/accounts.yaml, or set "
                f"stored_logins: profiles in {seats_path}"
            ),
        }
    return LaunchProfiles(slots, layout, registry_for_launch(slots, layout), finding)


def seats_config_finding(config_root: Path) -> dict[str, str] | None:
    """The NON-GATING diagnostic about ``config/seats.yaml`` under
    ``config_root``, or ``None`` when seats.yaml is absent or usable."""

    return load_launch_profiles(config_root / "profiles.yaml").finding


class JsonCommand(Protocol):
    """A subprocess boundary that returns a decoded JSON object.

    INFRA-388 correction 92bae938 (the durable invocation window):
    ``timeout_seconds``, when given, is the bound for THIS run -- a
    runner carrying its own bound applies the SMALLER of the two, never
    the larger -- so a caller holding an absolute deadline (the renewal
    owner's ``invocation_window_ends_at`` minus its margin) can make the
    child die by that deadline whatever the runner's default. Omitted,
    the runner's own bound applies."""

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]: ...


#: INFRA-388 correction 71a462c7 packet 6: every native probe/trigger a
#: maintenance tick runs through :class:`SubprocessJsonCommand` is
#: killed after this many seconds. One ``claude auth status --json`` is
#: a 1-3 s call; the bound is generous for it and still far below the
#: watchdog's own recovery window (``RESPONSE_WATCHDOG_DEADLINE_SECONDS``
#: 180 s) and the renewal claim TTL (600 s).
DEFAULT_PROBE_TIMEOUT_SECONDS = 30.0

#: The typed outcome a timed-out probe surfaces as -- a
#: :class:`ProfileHealth.reason`, never an eligibility.
PROBE_TIMED_OUT_REASON = "probe_timed_out"


class ProbeTimedOut(TimeoutError):
    """A bounded :class:`SubprocessJsonCommand` run exceeded its timeout:
    the child was killed and NOTHING it printed is carried here (the
    ``subprocess.TimeoutExpired`` it replaces holds partial output, so
    it is never chained). Callers classify this by type (or by
    :attr:`reason`), never by message."""

    reason = PROBE_TIMED_OUT_REASON

    def __init__(self, timeout_seconds: float) -> None:
        super().__init__(
            f"native probe exceeded its {timeout_seconds:g}s bound and was killed"
        )
        self.timeout_seconds = timeout_seconds


#: The typed outcome an unexpected (non-timeout) probe failure
#: surfaces as -- a :class:`ProfileHealth.reason`, never an
#: eligibility. Distinct from :data:`NOT_LOGGED_IN_REASON`, which is
#: a real, parsed verdict (``loggedIn: false``): this covers a probe
#: whose subprocess boundary produced no verdict to parse at all.
PROBE_FAILED_REASON = "probe_failed"


#: Sol correction c506a423 packet 1: :class:`ProbeFailed`'s ``kind``
#: values, one per raise site in :meth:`SubprocessJsonCommand.run_json`
#: below -- named to match the untyped exception each one replaces
#: (``OSError``, ``CalledProcessError``, ``ValueError``) so
#: :meth:`hermes_orchestrator.account_switch.ClaudePromptTurnIdentity.turn`
#: can still produce its existing ``IdentityTurn.failure`` names
#: (predating this exception; not renamed here) from this one type.
PROBE_FAILED_KIND_SPAWN = "spawn_failed"
PROBE_FAILED_KIND_PROCESS = "process_failed"
PROBE_FAILED_KIND_MALFORMED = "malformed_output"


class ProbeFailed(Exception):
    """INFRA-390 (live incident 2026-09-19): the probe subprocess
    boundary failed in a way that carries no parseable verdict -- a
    non-zero exit whose stdout is missing or is not a JSON object, a
    zero-exit body that is not a JSON object, or the executable itself
    could not be started (missing from ``PATH``, permission denied,
    ...). Never chained: the child's stdout/stderr may carry account
    identity and nothing from it is attached here.

    Distinct from a genuine logged-out verdict -- ``claude auth
    status --json`` exits 1 for an ordinary logged-out profile while
    still printing a valid ``{"loggedIn": false}`` body, and
    :meth:`SubprocessJsonCommand.run_json` returns that body normally
    instead of raising -- and from :class:`ProbeTimedOut` (a killed
    child, never a failed one). Callers that only need "the probe
    failed" (:meth:`ClaudeProfileProbe.check`) classify this by type
    and read the fixed, redacted :attr:`reason`; a caller that used to
    classify the three untyped exceptions this replaces separately
    (:meth:`hermes_orchestrator.account_switch.ClaudePromptTurnIdentity.
    turn`) reads :attr:`kind` instead -- one of :data:`PROBE_FAILED_KIND_
    SPAWN`, :data:`PROBE_FAILED_KIND_PROCESS`, or
    :data:`PROBE_FAILED_KIND_MALFORMED`."""

    reason = PROBE_FAILED_REASON

    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def _parsed_json_object(payload: str | None) -> dict[str, object] | None:
    """Best-effort parse of a probe's captured stdout as a JSON object.

    Returns ``None`` (never raises) when ``payload`` is missing,
    malformed JSON, or valid JSON that is not an object -- the caller
    decides what a failed parse means, so nothing here escalates."""

    if not payload:
        return None
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


class SubprocessJsonCommand:
    """Run a command without exposing its captured output, bounded.

    Packet 6: ``subprocess.run`` carries ``timeout`` -- on expiry the
    child is killed and :class:`ProbeTimedOut` (no output attached)
    is raised, so a stuck ``claude`` process can never hang a
    maintenance tick; the next tick simply probes again. Correction
    92bae938: a per-run ``timeout_seconds`` TIGHTENS that bound for one
    run (``min(own bound, per-run bound)``; a non-positive per-run
    bound is a ``ValueError`` -- nothing is spawned) so the renewal
    owner's child is killed by the absolute deadline its durable
    invocation window promised, not merely ``timeout_seconds`` after
    whenever the spawn happened to occur.

    Packet 5 (live evidence 2026-09-19,
    ``docs/infra-388-credential-renewal.md``, "Verified behaviour"):
    ``command`` is executed exactly as given, ``argv[0]`` first --
    ``shell`` is never set to ``True``, so the callable is the binary
    itself, resolved through ``PATH`` like any other ``execve`` (a
    PATH-resolved ``claude`` is acceptable; a login SHELL is not, since
    the seat's shell defines a ``claude`` FUNCTION that rewrites
    ``CLAUDE_CONFIG_DIR`` by ``$PWD``). ``env`` is passed through
    unmodified: building the scrubbed-and-explicit environment (every
    ``CLAUDE*`` key removed, one ``CLAUDE_CONFIG_DIR`` set) is the
    caller's job (``credential_renewal._JsonCommandTrigger._environment``,
    ``profiles.ProfileRegistry.launch_env`` /
    ``AccountRegistry.launch_env``); this runner never mutates it and
    never falls back to the ambient ``os.environ`` or an emptied
    ``env -i`` (which makes the Keychain unreadable, per the same live
    evidence).

    INFRA-390 (live incident 2026-09-19): a non-zero exit is not by
    itself a failure -- ``claude auth status --json`` exits 1 for an
    ordinary logged-out profile while still printing a valid JSON
    body, so ``run_json`` returns that body exactly as it would for a
    zero exit; the JSON shape on stdout is the verdict, never the exit
    code. Only a non-zero exit with no parseable JSON body, a
    zero-exit body that is not a JSON object, or a failure to start
    the executable at all raises the typed, redacted
    :class:`ProbeFailed` -- distinct from a killed :class:`ProbeTimedOut`
    and from a real ``loggedIn: false`` verdict, neither of which this
    class classifies (that is :class:`ClaudeProfileProbe.check`'s job)."""

    def __init__(
        self, *, timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("probe timeout must be positive")
        self._timeout_seconds = float(timeout_seconds)

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        bound = self._timeout_seconds
        if timeout_seconds is not None:
            if timeout_seconds <= 0:
                raise ValueError("per-run probe timeout must be positive")
            bound = min(bound, float(timeout_seconds))
        try:
            completed = subprocess.run(
                command,
                env=env,
                shell=False,
                capture_output=True,
                check=True,
                text=True,
                timeout=bound,
            )
        except subprocess.TimeoutExpired:
            # ``from None``: the replaced exception carries the child's
            # partial stdout/stderr, which must never travel further.
            raise ProbeTimedOut(bound) from None
        except subprocess.CalledProcessError as error:
            # INFRA-390 (live incident 2026-09-19): ``claude auth
            # status --json`` exits 1 for an ordinary logged-out
            # profile while still printing a valid JSON body -- the
            # shape on stdout is the verdict here, never the exit
            # code, so that body is returned exactly as a zero-exit
            # run's would be. A non-zero exit whose stdout carries no
            # parseable JSON object is a genuine probe failure with no
            # verdict to extract; ``from None`` because ``error``
            # (and its stderr) may carry account identity and must
            # never travel further.
            parsed = _parsed_json_object(error.stdout)
            if parsed is not None:
                return parsed
            raise ProbeFailed(
                f"probe exited {error.returncode} with no parseable JSON body",
                kind=PROBE_FAILED_KIND_PROCESS,
            ) from None
        except OSError as error:
            # The executable itself could not be started (missing from
            # PATH, permission denied, ...) -- same redaction reasoning
            # as above.
            raise ProbeFailed(
                f"probe executable could not be started ({type(error).__name__})",
                kind=PROBE_FAILED_KIND_SPAWN,
            ) from None
        value = _parsed_json_object(completed.stdout)
        if value is None:
            raise ProbeFailed(
                "probe returned a non-object JSON value",
                kind=PROBE_FAILED_KIND_MALFORMED,
            )
        return value


class InvocationDeadlinePassed(Exception):
    """INFRA-388 correction 92bae938 packet 2 / e522c4c1 packet 2: raised
    immediately before a native refresh trigger would spawn anything,
    on whatever clock is enforcing the caller's absolute deadline, when
    that deadline has already passed -- NOTHING was invoked. Defined
    here (not in :mod:`hermes_orchestrator.credential_renewal`, which
    imports and re-exports this exact object) so both the in-process
    check (:meth:`_JsonCommandTrigger._run_bounded` in that module) and
    :class:`SupervisedJsonCommand` below -- which raises it when the
    native supervisor reports it killed the child at the deadline --
    are the SAME exception type: a caller need catch only one name
    however the deadline was actually enforced. The owner treats this
    exactly like a lost claim (no settlement write -- a successor's
    reconciliation of the durable start decides the intent)."""


class SnapshotFenced(TimeoutError):
    """INFRA-388 correction e522c4c1 packet 2(c)/(d), corrected by Sol
    correction 7d27115f packet 2: raised by :class:`SupervisedJsonCommand`
    -- the last statement before it hands the command to
    :mod:`hermes_orchestrator.native_supervisor` -- when
    ``env["CLAUDE_CONFIG_DIR"]`` (the credential snapshot the trigger is
    about to run against) no longer carries its owner-fence marker: a
    successor has already renamed or removed that snapshot directory,
    which is exactly how it fences a predecessor that resumes AFTER a
    scheduler pause long enough to reach this final check. ALSO raised
    when the native supervisor itself -- under its own exclusive lock on
    ``.owner.lock`` -- re-checked the SAME marker and found it gone: this
    is the closed gap between THIS in-process check passing and the
    supervisor process actually starting (correction 7d27115f packet
    2(b)), so a predecessor paused in that exact window still refuses,
    never merely a predecessor that resumes before this check. Nothing
    is spawned either way. :class:`~hermes_orchestrator.credential_renewal.
    CredentialRenewal` treats this identically to
    :class:`~hermes_orchestrator.credential_renewal.
    InvocationDeadlinePassed` -- a lost claim, no settlement write by
    this owner."""


class SourceDriftAtLaunch(TimeoutError):
    """Sol correction 7d27115f packet 1: raised by
    :class:`SupervisedJsonCommand` when the native supervisor's OWN
    re-read of the LIVE source (``--source-config-dir``), taken
    IMMEDIATELY BEFORE it would release the go-gated gate, no longer
    matches the ``--expect-grant-version``/``--expect-account`` the caller bound the
    invocation to: a credential, login-artifact, alias-binding, or
    config-directory reassignment landed on the live source after the
    owner's snapshot copy was taken (the exact gap
    :meth:`~hermes_orchestrator.credential_renewal.CredentialRenewal.
    _create_snapshot`'s own docstring names as closed only "regardless of
    when a competing reauthentication lands" -- THIS class is what makes
    that true even across a scheduler pause or this owning process's own
    death between its in-process re-check and the actual OS spawn).
    Nothing was spawned, the live source was never touched.
    :class:`~hermes_orchestrator.credential_renewal.CredentialRenewal`
    maps this to the typed ``source_identity_changed`` refusal (cause
    ``source_drift_before_trigger``) -- the SAME refusal its own
    in-process fence produces for the smaller-window case."""


class DeadlineEnforcementUnproven(TimeoutError):
    """The UNCLASSIFIED / unenforced outcome of a supervised launch
    (correction 0f0fd0fc; widened by its second pass, critique C2/I-3):
    raised by :class:`SupervisedJsonCommand` whenever it holds no
    verdict proving the native child's recorded process group dead --

    * the supervisor reported ``unenforced`` (:data:`~hermes_orchestrator.
      native_supervisor.EXIT_DEADLINE_UNENFORCED`: the group survived its
      kill and the bounded proof wait);
    * the supervisor exited WITHOUT an out-of-band verdict for this
      launch's nonce, or with one that disagrees with its exit code (it
      was ``SIGKILL``ed, crashed, ...);
    * this owner's own wait (deadline + margin) expired.

    In every case "an effect may still land". This is deliberately NEVER
    treated like :class:`ProbeTimedOut` (a journaled kill the owner may
    settle) nor like a plain failure: :class:`~hermes_orchestrator.
    credential_renewal.CredentialRenewal` makes no adoption and no
    settlement, RETAINS the snapshot and its launch records, and leaves
    the intent -- plus the durable :data:`SNAPSHOT_UNENFORCED_FILE`
    marker written before this is raised -- for a successor's
    fail-closed :func:`recover_predecessor_launch`."""


#: The owner-fence marker :meth:`SupervisedJsonCommand.run_json_until`
#: requires to exist directly under ``CLAUDE_CONFIG_DIR`` before it will
#: spawn anything, and the durable spawn record a successor reads.
SNAPSHOT_OWNER_FILE = ".owner"
SNAPSHOT_SPAWN_FILE = "spawn.json"
#: Sol correction 7d27115f packet 2: the exclusive-lock fence file the
#: supervisor holds from before its own marker/identity checks until the
#: child's spawn record is written, and a successor's own recovery pass
#: takes BEFORE it removes :data:`SNAPSHOT_OWNER_FILE`.
SNAPSHOT_LOCK_FILE = ".owner.lock"
#: Sol correction 7d27115f packet 2(a): written by the OWNER (THIS
#: process, never the supervisor) immediately before it starts the
#: supervisor -- durable evidence a successor can read even if this
#: process is paused or dies before the supervisor itself ever writes
#: :data:`SNAPSHOT_SUPERVISOR_FILE`.
SNAPSHOT_LAUNCH_FILE = "launch.json"
#: Sol correction 7d27115f packet 2: written by the supervisor as its
#: FIRST action, before any check -- durable evidence (``pid``, ``pgid``,
#: ``create_time``) a successor kills by, covering a child that exists
#: before its OWN :data:`SNAPSHOT_SPAWN_FILE` record does.
SNAPSHOT_SUPERVISOR_FILE = "supervisor.json"
#: Correction 0f0fd0fc, second pass: the independent deadline watchdog's
#: own record (same shape as :data:`SNAPSHOT_SUPERVISOR_FILE`), the
#: supervisor's OUT-OF-BAND verdict for one launch (``outcome``,
#: ``nonce``, ``child_returncode`` -- a child's exit code is never
#: carried by the supervisor's), and the durable "the deadline may NOT
#: have been enforced" marker a successor's recovery blocks on.
SNAPSHOT_WATCHDOG_FILE = WATCHDOG_RECORD_NAME
SNAPSHOT_OUTCOME_FILE = "outcome.json"
SNAPSHOT_UNENFORCED_FILE = UNENFORCED_MARKER_NAME


class EvidenceMalformed(Exception):
    """Sol correction c7fe139d packet 2(iii): the record file at
    :attr:`path` EXISTS but its content is not a valid record -- truncated
    JSON, a non-object value, or missing/wrong-typed fields. Distinct
    from absence (no file at all, or an ``OSError`` reading it), which
    the three ``read_*_record`` functions still report as plain ``None``:
    "nothing durably known was written yet" is a normal, expected state
    every takeover-window rule already covers, but a record that EXISTS
    and fails to parse is never "nothing was spawned" -- it is honestly
    ambiguous evidence a caller must fail closed on
    (:func:`~hermes_orchestrator.profiles.recover_predecessor_launch`),
    never silently collapsed into the same bucket as "not written yet"."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"malformed evidence record at {path}")
        self.path = path


@dataclass(frozen=True, slots=True)
class SpawnRecord:
    """The durable record ``native_supervisor`` writes ONCE, before go,
    naming the go-gated gate it has spawned in its own session
    (``pgid == pid``): the gate ``execvp``s the native command in place,
    so this one record names the native child's whole process group for
    as long as anything native can run. This file IS the record
    (correction e522c4c1 packet 2b) -- a successor reads it directly
    rather than waiting on any journal write from a possibly-dead
    predecessor. ``create_time`` is :data:`~hermes_orchestrator.
    native_supervisor.UNKNOWN_CREATE_TIME` when it could not be read
    (unverifiable: a killer then kills unconditionally)."""

    pid: int
    pgid: int
    create_time: float
    deadline: str
    argv: tuple[str, ...]


def read_spawn_record(path: Path) -> SpawnRecord | None:
    """The spawn record at ``path``, or ``None`` when it does not exist
    at all -- "nothing durably known was spawned yet", a normal state
    every takeover-window rule already covers. Sol correction c7fe139d
    packet 2(iii): a file that EXISTS but fails to parse raises
    :class:`EvidenceMalformed` instead -- collapsing that into ``None``
    let a successor's dead-owner fallback authorize progress while an
    orphan named by the (unparsed) record was still alive."""

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("spawn record is not a JSON object")
        return SpawnRecord(
            pid=int(value["pid"]),
            pgid=int(value["pgid"]),
            create_time=float(value["create_time"]),
            deadline=str(value["deadline"]),
            argv=tuple(str(token) for token in value.get("argv") or ()),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise EvidenceMalformed(path) from error


@dataclass(frozen=True, slots=True)
class SupervisorRecord:
    """Sol correction 7d27115f packet 2: the durable record the
    supervisor writes as its OWN first action, before any check --
    proof (``pid``, ``pgid``, ``create_time``) that a supervisor may
    still be alive. It names ONLY the supervisor: the gate/native child
    and the watchdog lead their own groups. Killing it is what makes a
    gate that predates its OWN :class:`SpawnRecord` harmless -- go is
    written only after that record, and only by this process. (The same
    shape records the watchdog at :data:`SNAPSHOT_WATCHDOG_FILE`.)"""

    pid: int
    pgid: int
    create_time: float


def read_supervisor_record(path: Path) -> SupervisorRecord | None:
    """Mirrors :func:`read_spawn_record`: ``None`` only on absence;
    :class:`EvidenceMalformed` on a file that exists but does not parse
    (Sol correction c7fe139d packet 2(iii))."""

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("supervisor record is not a JSON object")
        return SupervisorRecord(
            pid=int(value["pid"]),
            pgid=int(value["pgid"]),
            create_time=float(value["create_time"]),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise EvidenceMalformed(path) from error


@dataclass(frozen=True, slots=True)
class LaunchRecord:
    """Sol correction 7d27115f packet 2(a): the durable record the
    OWNER (never the supervisor) writes immediately before it starts
    the supervisor process -- the earliest possible launch evidence, so
    a successor never has to treat "nothing on disk yet" as proof that
    nothing can still be spawned."""

    pid: int
    create_time: float
    intent_id: str
    deadline: str


def read_launch_record(path: Path) -> LaunchRecord | None:
    """Mirrors :func:`read_spawn_record`: ``None`` only on absence;
    :class:`EvidenceMalformed` on a file that exists but does not parse
    (Sol correction c7fe139d packet 2(iii))."""

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("launch record is not a JSON object")
        return LaunchRecord(
            pid=int(value["pid"]),
            create_time=float(value["create_time"]),
            intent_id=str(value["intent_id"]),
            deadline=str(value["deadline"]),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise EvidenceMalformed(path) from error


def _write_launch_record(
    path: Path, *, pid: int, create_time: float, intent_id: str, deadline: str
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "pid": pid,
        "create_time": create_time,
        "intent_id": intent_id,
        "deadline": deadline,
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    os.replace(tmp, path)


#: How long :func:`kill_recorded_process_group`/:func:`recover_predecessor_
#: launch` wait, polling, for a killed process GROUP to be proven gone
#: before giving up -- a ``SIGKILL`` cannot be blocked, so this only ever
#: covers ordinary kernel reap latency, never a hung handler.
_RECORD_KILL_WAIT_SECONDS = 5.0
_RECORD_KILL_POLL_SECONDS = 0.05
#: Sol correction 7d27115f, post-submission fix (CRITICAL 2): the short
#: SECOND ``LOCK_NB`` polling window :func:`recover_predecessor_launch`
#: gives itself after killing whatever ``supervisor.json`` verifiably
#: names as the current lock holder -- never a second unbounded wait,
#: just enough for the kernel to actually release the flock once that
#: process exits.
_LOCK_RETRY_WAIT_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class _KillTarget:
    """One recorded identity a recovery pass must kill and PROVE dead.
    ``whole_group`` is ``False`` only for a supervisor record whose
    ``pgid`` is not its own ``pid`` (a supervisor someone launched
    WITHOUT its own session shares its launcher's group -- which may be
    this very daemon's): then only the pid itself is signalled. The
    gate/native child and the watchdog always lead their own groups."""

    label: str
    pid: int
    pgid: int
    create_time: float
    whole_group: bool = True

    def kill(self) -> None:
        if self.whole_group:
            kill_group(self.pid, self.pgid, self.create_time)
            return
        if _pid_reused(self.pid, self.create_time):
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(self.pid, signal.SIGKILL)

    def gone(self) -> bool:
        if self.whole_group:
            return group_is_gone(self.pid, self.pgid, self.create_time)
        return _pid_reused(self.pid, self.create_time) or not _pid_alive(self.pid)


def _pid_reused(pid: int, create_time: float) -> bool:
    """Alive AND verifiably another process than the recorded one (an
    unknown recorded creation time is never "reused": fail toward
    killing)."""

    if create_time <= UNKNOWN_CREATE_TIME:
        return False
    return _pid_alive(pid) and not _pid_matches(pid, create_time)


def _pid_matches(pid: int, create_time: float) -> bool:
    try:
        process = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    try:
        if not process.is_running():
            return False
        live_create_time = process.create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    # An exact create_time match rules out pid reuse; a small floating
    # skew is honest slop between two reads of the same kernel value.
    return abs(live_create_time - create_time) < 2.0


def _pid_alive(pid: int) -> bool:
    """Liveness only (a zombie is not alive), no ``create_time``
    comparison."""

    try:
        process = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    try:
        return (
            process.is_running() and process.status() != psutil.STATUS_ZOMBIE
        )
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def _supervisor_target(record: SupervisorRecord) -> _KillTarget:
    return _KillTarget(
        "supervisor",
        record.pid,
        record.pgid,
        record.create_time,
        whole_group=record.pgid == record.pid,
    )


def _spawn_target(record: SpawnRecord) -> _KillTarget:
    return _KillTarget("spawn", record.pid, record.pgid, record.create_time)


def _prove_targets_dead(
    targets: Iterable[_KillTarget], wait_seconds: float
) -> list[_KillTarget]:
    """Kill every target and poll (re-sending the kill) until each is
    PROVEN gone or ``wait_seconds`` elapses. Returns the survivors --
    empty means proven."""

    remaining = list(targets)
    end = time.monotonic() + wait_seconds
    while True:
        for target in remaining:
            target.kill()
        remaining = [target for target in remaining if not target.gone()]
        if not remaining or time.monotonic() >= end:
            return remaining
        time.sleep(_RECORD_KILL_POLL_SECONDS)


def kill_recorded_process_group(
    spawn_file: Path, *, wait_seconds: float = _RECORD_KILL_WAIT_SECONDS
) -> bool:
    """Kill the WHOLE process group ``spawn_file`` records -- leader
    alive or not (critique I-1: a same-group descendant outlives its
    leader) -- unless the leader pid has verifiably been reused, and
    poll until the GROUP is proven gone. Returns ``True`` when a live
    group was found and is now proven dead, ``False`` when there was
    nothing to do (no record, or the group was already gone). Raises
    :class:`PredecessorStillAlive` when the group survives the bounded
    wait -- a caller must never proceed on a kill that did not take."""

    record = read_spawn_record(spawn_file)
    if record is None:
        return False
    target = _spawn_target(record)
    if target.gone():
        return False
    survivors = _prove_targets_dead([target], wait_seconds)
    if survivors:
        raise PredecessorStillAlive(survivors)
    return True


def _acquire_snapshot_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release_snapshot_lock(fd: int) -> None:
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


def _poll_lock_nb(fd: int, bound_seconds: float) -> bool:
    """Non-blocking ``LOCK_EX`` attempts, polled until ``fd`` is
    acquired or ``bound_seconds`` elapses. Never blocks past the
    bound -- the caller decides what "still held" means."""

    deadline = time.monotonic() + bound_seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(_RECORD_KILL_POLL_SECONDS)


class PredecessorEvidenceMalformed(Exception):
    """Sol correction c7fe139d packet 2(iii): raised by
    :func:`recover_predecessor_launch` when ANY of
    :data:`SNAPSHOT_LAUNCH_FILE`/:data:`SNAPSHOT_SUPERVISOR_FILE`/
    :data:`SNAPSHOT_SPAWN_FILE` exists but fails to parse
    (:class:`EvidenceMalformed`) AND recovery could not converge from
    whatever else was parseable. Never collapsed into "no evidence": a
    record that exists and does not parse is honestly ambiguous, so this
    is typed and fail closed. The owner-fence marker is NEVER removed on
    this path."""

    def __init__(self, malformed: Iterable[Path]) -> None:
        paths = ", ".join(str(path) for path in malformed)
        super().__init__(f"malformed evidence at: {paths}")
        self.malformed_paths = tuple(malformed)


class PredecessorStillAlive(Exception):
    """Critique C3: something a WELL-FORMED record names -- the
    supervisor, the recorded spawn group, the watchdog -- is still alive
    after a kill and the bounded wait. A successor must not be
    authorized while any predecessor process that could still produce
    the effect may be alive: typed, fail closed, the owner-fence marker
    RETAINED."""

    def __init__(self, survivors: Iterable[_KillTarget]) -> None:
        self.survivors = tuple(survivors)
        names = ", ".join(
            f"{target.label}(pid={target.pid}, pgid={target.pgid})"
            for target in self.survivors
        )
        super().__init__(f"recorded predecessor process(es) survived the kill: {names}")


class PredecessorEnforcementUnproven(Exception):
    """Critique C3: the durable :data:`SNAPSHOT_UNENFORCED_FILE` marker
    says the predecessor's deadline may NOT have been enforced, and this
    recovery pass has no usable identity to prove the spawned group dead
    from (no parseable ``spawn.json``, none embedded in the marker) --
    or the recorded deadline has not even passed yet. The successor
    stays refused, the owner-fence marker RETAINED, until a later pass
    can produce the proof or an operator resolves it (verifies no
    native process remains, then removes the marker file)."""


def _pgid_alive(pgid: int) -> bool:
    """Whether ANY live process is still in group ``pgid``."""

    return not group_is_gone(pgid, pgid, UNKNOWN_CREATE_TIME)


def _read_unenforced_marker(
    path: Path,
) -> tuple[bool, _KillTarget | None, datetime | None, bool]:
    """``(present, embedded identity or None, recorded deadline or
    None, never released)``. A marker that exists but does not parse is
    still PRESENT: it can only ever make recovery stricter. "Never
    released" is the OWNER's durable statement that no ``spawn.json``
    existed once it had reaped its supervisor (see
    :func:`~hermes_orchestrator.native_supervisor.
    write_unenforced_marker`); it is only ever ``True`` on a marker the
    owner wrote WITHOUT an identity."""

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None, None, False
    except OSError:
        return True, None, None, False
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            return True, None, None, False
        deadline: datetime | None = None
        if value.get("deadline"):
            deadline = datetime.fromisoformat(str(value["deadline"]))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
        if value.get("pid") is None or value.get("pgid") is None:
            never_released = (
                value.get("spawn_record_absent") is True
                and value.get("written_by") == "owner"
            )
            return True, None, deadline, never_released
        target = _KillTarget(
            "unenforced-marker",
            int(value["pid"]),
            int(value["pgid"]),
            float(value.get("create_time") or UNKNOWN_CREATE_TIME),
        )
        return True, target, deadline, False
    except (json.JSONDecodeError, TypeError, ValueError):
        return True, None, None, False


class PredecessorLockHeld(Exception):
    """Sol correction 7d27115f, post-submission fix (CRITICAL 2): raised
    by :func:`recover_predecessor_launch` when ``.owner.lock`` is STILL
    held after its complete bounded strategy -- an initial ``LOCK_NB``
    poll (``wait_seconds``), a verified kill of whatever
    ``supervisor.json`` names as the current holder, and a second, short
    ``LOCK_NB`` poll (``retry_wait_seconds``) -- has all been exhausted.

    This function NEVER falls back to an unbounded blocking
    ``fcntl.flock``. The caller (:meth:`~hermes_orchestrator.
    credential_renewal.CredentialRenewal._recover_predecessor_effect`)
    treats this as a typed, fail-closed refusal: skip this tick's grant,
    leave the intent for the next successor to re-check."""


def recover_predecessor_launch(
    snapshot_dir: Path,
    *,
    wait_seconds: float = _RECORD_KILL_WAIT_SECONDS,
    retry_wait_seconds: float = _LOCK_RETRY_WAIT_SECONDS,
    on_malformed_evidence: Callable[[Path], None] | None = None,
) -> bool:
    """Before a successor removes :data:`SNAPSHOT_OWNER_FILE` (the
    owner-fence marker) or decides anything about a predecessor's
    STARTED invocation, this takes the SAME exclusive ``.owner.lock``
    the supervisor holds from before its marker re-check until go is
    written and, once held, KILLS AND PROVES DEAD everything the durable
    records name -- in the ORDINARY (well-formed) path exactly as in the
    malformed one (critique C3; the kills had silently moved under
    ``if malformed:``):

    * :data:`SNAPSHOT_SUPERVISOR_FILE` -- the supervisor (killed first:
      a supervisor that can no longer write go leaves an unreleased gate
      able only to read EOF and exit, so a gate that predates its own
      record can never execute);
    * :data:`SNAPSHOT_SPAWN_FILE` (and any identity embedded in
      :data:`SNAPSHOT_UNENFORCED_FILE`) -- the ONE recorded group of the
      gate/native child, ``killpg``'d whether or not its leader is
      alive, proven gone at GROUP level
      (:func:`~hermes_orchestrator.native_supervisor.group_is_gone`);
    * :data:`SNAPSHOT_WATCHDOG_FILE` -- last, once the group it guards
      is proven dead (best-effort tidy-up: it only ever kills that same
      group).

    Every kill is verified against the recorded ``create_time`` (a
    leader pid verifiably reused by another process is never signalled
    -- and proves the original group gone). Anything still alive after
    ``wait_seconds``: :class:`PredecessorStillAlive` (or, when a record
    was malformed, :class:`PredecessorEvidenceMalformed`), marker
    RETAINED. With :data:`SNAPSHOT_UNENFORCED_FILE` present the proof
    additionally needs a usable spawn identity and an elapsed recorded
    deadline, else :class:`PredecessorEnforcementUnproven`, marker
    RETAINED. The one exception needs no operator: the OWNER's marker
    stating that no ``spawn.json`` existed once it had reaped its
    supervisor, with still none (absent, not unparseable) under this
    lock -- go is written only after that record, so nothing native was
    ever released and there is no group to prove dead.

    The owner-fence marker is removed UNDER THE LOCK, never after it is
    released (a predecessor blocked in its own ``_acquire_lock`` is
    released the instant this lock drops and immediately re-checks the
    marker). The lock wait is bounded: a ``LOCK_NB`` poll, a verified
    kill of the recorded holder, one short retry poll, then
    :class:`PredecessorLockHeld` -- never an unbounded block.

    Returns ``True`` when ANY of :data:`SNAPSHOT_LAUNCH_FILE`,
    :data:`SNAPSHOT_SUPERVISOR_FILE` or :data:`SNAPSHOT_SPAWN_FILE`
    existed (evidence a predecessor at least reached the launcher) and
    ``False`` when NONE did -- the caller must never read ``False`` as
    "no predecessor effect can begin or land": only its OWN
    durable-window plus journaled-owner-liveness check may then
    proceed."""

    lock_path = snapshot_dir / SNAPSHOT_LOCK_FILE
    fd: int | None = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        fd = None

    acquired = False
    if fd is not None:
        acquired = _poll_lock_nb(fd, wait_seconds)
        if not acquired:
            # Unsynchronized (the lock is not held yet) and best-effort
            # only: dislodge whatever ``supervisor.json`` verifiably
            # names as the holder; the authoritative pass is below.
            try:
                stuck = read_supervisor_record(snapshot_dir / SNAPSHOT_SUPERVISOR_FILE)
            except EvidenceMalformed:
                stuck = None
            if stuck is not None:
                _supervisor_target(stuck).kill()
            acquired = _poll_lock_nb(fd, retry_wait_seconds)
        if not acquired:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise PredecessorLockHeld(
                f"{lock_path} still held after an initial {wait_seconds:g}s "
                f"poll, a verified kill of any recorded holder, and a "
                f"{retry_wait_seconds:g}s retry -- refusing to block "
                "the caller further"
            )
    try:
        found = False
        malformed: list[Path] = []
        supervisor: SupervisorRecord | None = None
        spawn: SpawnRecord | None = None

        def _note_malformed(path: Path) -> None:
            # A malformed record still EXISTS: the same proof a
            # predecessor reached the launcher that a valid one is.
            nonlocal found
            found = True
            malformed.append(path)
            if on_malformed_evidence is not None:
                on_malformed_evidence(path)

        try:
            supervisor = read_supervisor_record(
                snapshot_dir / SNAPSHOT_SUPERVISOR_FILE
            )
        except EvidenceMalformed:
            _note_malformed(snapshot_dir / SNAPSHOT_SUPERVISOR_FILE)
        else:
            if supervisor is not None:
                found = True
        try:
            spawn = read_spawn_record(snapshot_dir / SNAPSHOT_SPAWN_FILE)
        except EvidenceMalformed:
            _note_malformed(snapshot_dir / SNAPSHOT_SPAWN_FILE)
        else:
            if spawn is not None:
                found = True
        try:
            if read_launch_record(snapshot_dir / SNAPSHOT_LAUNCH_FILE) is not None:
                found = True
        except EvidenceMalformed:
            _note_malformed(snapshot_dir / SNAPSHOT_LAUNCH_FILE)
        watchdog: SupervisorRecord | None = None
        with contextlib.suppress(EvidenceMalformed):
            # Best effort only: the watchdog can do nothing but kill the
            # recorded group, so an unreadable record of it blocks
            # nothing.
            watchdog = read_supervisor_record(snapshot_dir / SNAPSHOT_WATCHDOG_FILE)
        unenforced, marker_target, marker_deadline, never_released = (
            _read_unenforced_marker(snapshot_dir / SNAPSHOT_UNENFORCED_FILE)
        )
        if unenforced:
            found = True

        # Kill order matters: the supervisor FIRST (it can then never
        # write go), the recorded spawn group next.
        targets: list[_KillTarget] = []
        if supervisor is not None:
            targets.append(_supervisor_target(supervisor))
        if spawn is not None:
            targets.append(_spawn_target(spawn))
        if marker_target is not None:
            targets.append(marker_target)
        if malformed:
            # Honestly ambiguous evidence: also try the lock file's own
            # plain-text identity (the supervisor's, written under this
            # same lock before go) -- a third source when the structured
            # records cannot be trusted.
            lock_identity = read_lock_file_identity(lock_path)
            if lock_identity is not None:
                lock_pgid, lock_create_time = lock_identity
                targets.append(
                    _KillTarget("lock-file", lock_pgid, lock_pgid, lock_create_time)
                )
            if not targets:
                # Nothing parseable at all: stay refused, operator-
                # visible -- never authorize on unparseable evidence.
                raise PredecessorEvidenceMalformed(malformed)

        survivors = _prove_targets_dead(targets, wait_seconds)
        if survivors:
            # The durable window has already elapsed (the caller never
            # reaches this function otherwise) and something a record
            # names is STILL alive: never authorize a successor beside
            # it, never remove the marker.
            if malformed:
                raise PredecessorEvidenceMalformed(malformed)
            raise PredecessorStillAlive(survivors)

        if (
            unenforced
            and never_released
            and spawn is None
            and snapshot_dir / SNAPSHOT_SPAWN_FILE not in malformed
        ):
            # The owner reaped its supervisor and found NO spawn record,
            # and there is still none (absent, not unparseable) under
            # this lock: go is only ever written after ``spawn.json``,
            # by that one supervisor, so nothing native was released and
            # nothing ever can be -- an unrecorded gate reads EOF. Any
            # supervisor a record does name was proven dead just above.
            # There is no group to prove dead and no window to wait out.
            pass
        elif unenforced:
            # The predecessor's deadline may not have been enforced:
            # "everything I could name is dead" is only proof when the
            # spawned group itself was among the names, and only once
            # its recorded deadline has passed.
            if spawn is None and marker_target is None:
                raise PredecessorEnforcementUnproven(
                    f"{snapshot_dir / SNAPSHOT_UNENFORCED_FILE} is present and no "
                    "usable record names the spawned process group"
                )
            recorded_deadline = marker_deadline
            if recorded_deadline is None and spawn is not None:
                with contextlib.suppress(ValueError):
                    recorded_deadline = datetime.fromisoformat(spawn.deadline)
                    if recorded_deadline.tzinfo is None:
                        recorded_deadline = recorded_deadline.replace(tzinfo=UTC)
            if recorded_deadline is None or datetime.now(UTC) < recorded_deadline:
                raise PredecessorEnforcementUnproven(
                    "the unenforced predecessor's recorded deadline has not "
                    "provably passed"
                )

        if watchdog is not None:
            _prove_targets_dead(
                [
                    _KillTarget(
                        "watchdog", watchdog.pid, watchdog.pgid, watchdog.create_time
                    )
                ],
                min(wait_seconds, 1.0),
            )

        # Remove the owner-fence marker HERE, while STILL HOLDING the
        # lock -- see the docstring above.
        with contextlib.suppress(OSError):
            (snapshot_dir / SNAPSHOT_OWNER_FILE).unlink()

        return found
    finally:
        if fd is not None:
            _release_snapshot_lock(fd)


class SupervisedJsonCommand:
    """INFRA-388 correction e522c4c1 packet 2: a :class:`JsonCommand`
    whose OS child is launched by :mod:`hermes_orchestrator.
    native_supervisor` -- a SEPARATE process, in its own session, that
    (together with its independent watchdog) enforces the absolute
    deadline whether or not THIS process stays alive or scheduled.

    ``run_json_until`` takes the caller's ABSOLUTE ``deadline`` directly
    -- never recomputed from "now" a second time inside this class.
    ``env["CLAUDE_CONFIG_DIR"]`` names the credential snapshot directory
    the trigger runs against; this class refuses to spawn anything
    (:class:`SnapshotFenced`) unless that directory still carries its
    owner-fence marker.

    Correction 0f0fd0fc, second pass (critique C2/I-2/I-3): the
    supervisor's verdict is read OUT OF BAND from
    :data:`SNAPSHOT_OUTCOME_FILE`, bound to this launch by a nonce. An
    exit with no verdict for this nonce, a verdict that disagrees with
    the exit code, or this object's own wait expiring are all
    UNCLASSIFIED: the durable :data:`SNAPSHOT_UNENFORCED_FILE` marker is
    written and :class:`DeadlineEnforcementUnproven` raised -- never a
    plain failure and never a journaled kill (``ProbeTimedOut``), since
    neither is known to be true. ``own_margin_seconds`` must exceed the
    supervisor's own worst-case post-deadline time
    (:data:`~hermes_orchestrator.native_supervisor.
    POST_DEADLINE_BOUND_SECONDS`) so this wait can never pre-empt the
    verdict it exists to collect."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        python_executable: str | None = None,
        own_margin_seconds: float = 15.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("probe timeout must be positive")
        if own_margin_seconds <= POST_DEADLINE_BOUND_SECONDS:
            raise ValueError(
                "own margin must exceed the native supervisor's post-deadline "
                f"bound ({POST_DEADLINE_BOUND_SECONDS:g}s)"
            )
        self._timeout_seconds = float(timeout_seconds)
        self._python = python_executable or sys.executable
        self._own_margin_seconds = float(own_margin_seconds)

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    @staticmethod
    def _mark_unenforced(config_dir: Path, reason: str) -> None:
        """The owner-side half of critique C3's durable marker: embed
        whatever ``spawn.json`` names right now (so the identity
        survives even if that record is later lost)."""

        record: SpawnRecord | None = None
        spawn_record_absent = False
        try:
            record = read_spawn_record(config_dir / SNAPSHOT_SPAWN_FILE)
            # Every caller has REAPED the supervisor by now (``subprocess.
            # run`` returned, or killed and waited for it on its timeout),
            # and only that supervisor ever writes ``spawn.json`` -- always
            # before go. No record at all (never an unparseable one)
            # therefore means go was never written.
            spawn_record_absent = (
                record is None and not (config_dir / SNAPSHOT_SPAWN_FILE).exists()
            )
        except EvidenceMalformed:
            record = None
        with contextlib.suppress(OSError):
            write_unenforced_marker(
                config_dir,
                reason=reason,
                written_by="owner",
                pid=record.pid if record is not None else None,
                pgid=record.pgid if record is not None else None,
                create_time=record.create_time if record is not None else None,
                deadline=record.deadline if record is not None else None,
                spawn_record_absent=spawn_record_absent,
            )

    def run_json_until(
        self,
        command: list[str],
        env: dict[str, str],
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
        on_before_supervisor_launch: Callable[[], None] | None = None,
        pause_before_check: Path | None = None,
        pause_after_spawn: Path | None = None,
    ) -> dict[str, object]:
        """``source_config_dir``/``expect_grant_version``/
        ``expect_account_fingerprint`` -- when given -- are handed to the
        supervisor for its FINAL live identity check before go; a
        durable :data:`SNAPSHOT_LAUNCH_FILE` is written HERE, in the
        owner's process, before the supervisor is even started; the
        supervisor is launched with ``start_new_session=True``.
        ``on_before_supervisor_launch``, ``pause_before_check`` and
        ``pause_after_spawn`` are TEST-ONLY seams (``None`` in every
        real invocation).

        Sol correction c506a423 packet 2 (M3): unlike
        :class:`SubprocessJsonCommand`, this still RAISES on a
        non-zero exit (it never wraps failures as a typed
        ``ProbeFailed``) -- correct for today's renewal-trigger
        callers, which need the exception. Nobody should build a login
        verdict on this method without first giving it the same typed
        failure handling ``ClaudePromptTurnIdentity.turn()`` has for
        ``ProbeFailed``."""

        config_dir = Path(env.get("CLAUDE_CONFIG_DIR", ""))
        if not (config_dir / SNAPSHOT_OWNER_FILE).is_file():
            raise SnapshotFenced(
                "credential snapshot directory is missing its owner-fence "
                "marker; a successor has already reclaimed it"
            )
        now = datetime.now(UTC)
        # This object's OWN bound only ever TIGHTENS the caller's
        # absolute ``deadline``, never loosens it.
        own_deadline = now + timedelta(seconds=self._timeout_seconds)
        effective_deadline = min(deadline, own_deadline)
        spawn_file = config_dir / SNAPSHOT_SPAWN_FILE
        status_file = config_dir / SNAPSHOT_OUTCOME_FILE
        nonce = uuid.uuid4().hex
        with contextlib.suppress(OSError):
            status_file.unlink()

        own_create_time: float
        try:
            own_create_time = psutil.Process(os.getpid()).create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            own_create_time = UNKNOWN_CREATE_TIME
        _write_launch_record(
            config_dir / SNAPSHOT_LAUNCH_FILE,
            pid=os.getpid(),
            create_time=own_create_time,
            intent_id=config_dir.name,
            deadline=effective_deadline.isoformat(),
        )

        if on_before_supervisor_launch is not None:
            on_before_supervisor_launch()

        argv = [
            self._python,
            # The supervisor is a stdlib-only script run by FILE PATH,
            # never by ``-m``: the native turn's environment is scrubbed
            # (no PYTHONPATH), so a module lookup would depend on how
            # the parent happened to import this package.
            str(NATIVE_SUPERVISOR_PATH),
            "--deadline",
            effective_deadline.isoformat(),
            "--spawn-file",
            str(spawn_file),
            "--status-file",
            str(status_file),
            "--status-nonce",
            nonce,
            "--owner-fence-dir",
            str(config_dir),
        ]
        if source_config_dir is not None:
            argv += ["--source-config-dir", str(source_config_dir)]
            # The source directory's OWN physical identity (realpath +
            # device/inode), re-verified by the supervisor immediately
            # before go.
            argv += [
                "--expect-directory-identity",
                directory_identity_fingerprint(source_config_dir),
            ]
        if expect_grant_version is not None:
            argv += ["--expect-grant-version", expect_grant_version]
        if expect_account_fingerprint is not None:
            argv += ["--expect-account", expect_account_fingerprint]
        if pause_before_check is not None:
            argv += ["--pause-before-check", str(pause_before_check)]
        if pause_after_spawn is not None:
            argv += ["--pause-after-spawn", str(pause_after_spawn)]
        argv += ["--", *command]
        bound = max((effective_deadline - now).total_seconds(), 0.0)
        own_timeout = bound + self._own_margin_seconds
        try:
            completed = subprocess.run(
                argv,
                env=env,
                shell=False,
                capture_output=True,
                text=True,
                timeout=own_timeout,
                # Its OWN session: a successor's verified kill of the
                # recorded supervisor can never reach this process.
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            # Critique I-3: the supervisor did not deliver a verdict
            # inside deadline + margin (``subprocess.run`` has killed
            # it; the independent watchdog is unaffected). NOTHING is
            # known about the native child: this is the unproven
            # outcome, never a journaled kill.
            self._mark_unenforced(config_dir, "owner_wait_expired")
            raise DeadlineEnforcementUnproven(
                "the native supervisor delivered no verdict within the "
                "deadline plus margin; the deadline may not have been enforced"
            ) from None

        outcome = self._read_outcome(status_file, nonce, completed.returncode)
        if outcome is None or outcome[0] == OUTCOME_UNENFORCED:
            # Critique C2: ANY exit this launcher cannot classify --
            # the supervisor SIGKILLed, crashed, or reporting that it
            # could not prove the group dead -- means "an effect may
            # still land": evidence retained, a durable marker for the
            # successor, no settlement by the caller.
            self._mark_unenforced(
                config_dir,
                "supervisor_unenforced"
                if outcome is not None
                else "supervisor_exit_unclassified",
            )
            raise DeadlineEnforcementUnproven(
                "the native supervisor exited without a classified, enforced "
                f"verdict (exit {completed.returncode}); the deadline may not "
                "have been enforced"
            )
        name, child_returncode = outcome
        if name == OUTCOME_SOURCE_DRIFT:
            raise SourceDriftAtLaunch(
                "the live source no longer matches the invocation's "
                "expected grant version/account fingerprint"
            )
        if name == OUTCOME_SNAPSHOT_FENCED:
            raise SnapshotFenced(
                "the native supervisor found the owner-fence marker gone "
                "under its own lock; a successor has already reclaimed it"
            )
        if name == OUTCOME_NEVER_SPAWNED:
            # Nothing native ever executed (reported out of band by the
            # launcher itself, never inferred from an exit code).
            raise InvocationDeadlinePassed()
        if name == OUTCOME_DEADLINE_KILLED:
            # Spawned; the recorded group is PROVEN dead at the
            # deadline -- a legitimate, journaled timeout (no output
            # attached; the caller's re-read decides what landed).
            raise ProbeTimedOut(bound)
        if name == OUTCOME_EXEC_FAILED:
            raise RuntimeError("the native command could not be executed")
        if child_returncode != 0:
            # The child ran and exited by itself; its group is proven
            # dead. Its code is reported, never interpreted as control.
            raise RuntimeError(f"native command exited {child_returncode}")
        value = json.loads(completed.stdout)
        if not isinstance(value, dict):
            raise ValueError("supervised probe returned a non-object JSON value")
        return value

    @staticmethod
    def _read_outcome(
        status_file: Path, nonce: str, returncode: int
    ) -> tuple[str, int | None] | None:
        """The supervisor's out-of-band verdict for THIS launch, or
        ``None`` when there is none to trust: no file, not JSON, another
        launch's nonce, an unknown outcome, or an exit code that does
        not match what that outcome exits with."""

        try:
            value = json.loads(status_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or value.get("nonce") != nonce:
            return None
        name = value.get("outcome")
        child_returncode = value.get("child_returncode")
        if name == OUTCOME_COMPLETED:
            if not isinstance(child_returncode, int) or isinstance(
                child_returncode, bool
            ):
                return None
            expected = EXIT_COMPLETED if child_returncode == 0 else EXIT_CHILD_FAILED
        else:
            expected = _OUTCOME_EXIT_CODES.get(str(name), -1)
            child_returncode = None
        if expected != returncode or value.get("exit_code") != returncode:
            return None
        return str(name), child_returncode


_OUTCOME_EXIT_CODES = {
    OUTCOME_EXEC_FAILED: EXIT_EXEC_FAILED,
    OUTCOME_DEADLINE_KILLED: EXIT_DEADLINE_PASSED,
    OUTCOME_NEVER_SPAWNED: EXIT_NEVER_SPAWNED,
    OUTCOME_SOURCE_DRIFT: EXIT_SOURCE_DRIFT,
    OUTCOME_SNAPSHOT_FENCED: EXIT_SNAPSHOT_FENCED,
    OUTCOME_UNENFORCED: EXIT_DEADLINE_UNENFORCED,
}


@dataclass(frozen=True, slots=True)
class ProfileHealth:
    """Redacted eligibility state safe for persistence and display."""

    profile_alias: str
    eligible: bool
    reason: str
    last_checked_at: datetime
    cooldown_until: datetime | None = None
    active_project_count: int = 0

    def as_record(self) -> dict[str, Any]:
        """Return the intentionally identity-free persistence record."""

        return {
            "profile_alias": self.profile_alias,
            "eligible": self.eligible,
            "reason": self.reason,
            "last_checked_at": self.last_checked_at.isoformat(),
            "cooldown_until": (
                self.cooldown_until.isoformat()
                if self.cooldown_until is not None
                else None
            ),
            "active_project_count": self.active_project_count,
        }


#: The MCP server names a session's own channel config may carry:
#: what Harness generates today (``harness-control``) and the
#: pre-INFRA-394 spelling a profile written earlier still holds. A
#: static entry under EITHER name pins the same identity, so both are
#: inspected (``channel_hub.ChannelLauncher.generate``).
_CHANNEL_SERVER_NAMES = CHANNEL_SERVER_NAMES


_LOGGER = logging.getLogger(__name__)


#: The one environment variable that PINS a session identity in a
#: channel MCP entry -- ``ChannelLauncher.generate`` writes it into
#: ``mcpServers["harness-control"].env`` beside the socket, project,
#: cell, profile, generation and capability file (``channel_hub.py``,
#: ``<state>/channels/<session>.mcp.json``). The session id is the
#: identity the sidecar speaks with; the others are context. Both
#: accepted spellings pin it, so both are looked for (INFRA-394).
_SESSION_IDENTITY_ENV_NAMES = control_env_names("SESSION")

#: The typed name of the one finding Harness reports about a session
#: identity frozen into a profile's own ``.claude.json`` (INFRA-430,
#: lead decision 2026-09-22). Harness REPORTS such an entry; it never
#: removes it, and never rewrites a live profile config to do so.
PINNED_CHANNEL_ENTRY_FINDING = "pinned_channel_entry"

def _pinned_channel_clears_with(keys: Iterable[str]) -> str:
    """What clears the finding for the exact server keys found.

    Removal is a HAND step today; the audited command that could do it
    under Harness's own trace is a later ticket's (operator decision
    ``555a22e3`` was about rewriting the file, and not rewriting it
    needs no decision). INFRA-394: an entry frozen into a profile before
    the rename is keyed ``hermes-control``, one written after it
    ``harness-control``; the hand step names the EXACT key it found, so
    the command an operator copies removes the entry that is actually
    there."""

    commands = " and ".join(
        f"`CLAUDE_CONFIG_DIR=<profile config dir> claude mcp remove {key}`"
        for key in dict.fromkeys(keys)
    )
    return (
        f"remove the entry by hand -- {commands}, run for the top-level "
        "mcpServers map as well as for every project entry that holds one, "
        "so `-s local` alone is not enough -- or wait for the audited "
        "removal command a later ticket owns"
    )


#: The clearing step when the key is not yet known: both accepted
#: spellings of the control-channel server key.
PINNED_CHANNEL_ENTRY_CLEARS_WITH = _pinned_channel_clears_with(CHANNEL_SERVER_NAMES)


def _pins_a_session(server: Any) -> bool:
    """Whether this MCP server entry carries a session identity.

    Coordinator decision (2026-09-21): what makes a static entry
    dangerous is that it pins a session identity, not that it is named
    ``harness-control``. Identity is read wherever it is carried -- in
    ``env`` (how Harness writes it) or in ``args`` (how a hand-written
    entry might) -- so an entry with neither speaks for no seat.
    """

    if not isinstance(server, Mapping):
        return False
    env = server.get("env")
    if isinstance(env, Mapping) and any(
        name in env for name in _SESSION_IDENTITY_ENV_NAMES
    ):
        return True
    args = server.get("args")
    if isinstance(args, (list, tuple)):
        return any(
            isinstance(argument, str)
            and any(name in argument for name in _SESSION_IDENTITY_ENV_NAMES)
            for argument in args
        )
    return False


def _pinned_channel_keys(holder: Mapping[str, Any]) -> list[str]:
    """Every control-channel server name ``holder`` carries that pins a
    session identity -- the only kind bootstrap removes. Both accepted
    spellings are inspected (INFRA-394), in canonical-first order."""

    servers = holder.get("mcpServers")
    if not isinstance(servers, dict):
        return []
    return [
        name
        for name in _CHANNEL_SERVER_NAMES
        if name in servers and _pins_a_session(servers[name])
    ]


def _has_pinned_channel_server(holder: Mapping[str, Any]) -> bool:
    """Whether ``holder`` carries a control-channel entry that pins a
    session identity -- the only kind bootstrap removes."""

    return bool(_pinned_channel_keys(holder))


def _announce_pinned_channel_finding(line: str) -> None:
    """One line on stderr, where an agent or operator sees it.

    The daemon log is not where the person running a command looks, and
    the entry this line is about is operator-authored configuration
    Harness deliberately does not touch. Never carries a value the entry
    held -- only the alias, the key and the holder.
    """

    with contextlib.suppress(OSError, ValueError):
        print(line, file=sys.stderr, flush=True)


def _pinned_channel_holders(
    document: Mapping[str, Any], projects: Mapping[str, Any]
) -> list[tuple[str | None, str, Any]]:
    """Every holder of a session-pinning control-channel entry, as
    ``(project path, server key, entry)`` with ``None`` for the document
    root and the key exactly as the file spells it.

    One pass, in write order, so the verbatim copy, the stderr lines,
    the warnings and the removal all speak about exactly the same set.
    """

    holders: list[tuple[str | None, str, Any]] = []
    for name in _pinned_channel_keys(document):
        holders.append((None, name, document["mcpServers"][name]))
    for project_path, entry in projects.items():
        if not isinstance(entry, Mapping):
            continue
        for name in _pinned_channel_keys(entry):
            holders.append((project_path, name, entry["mcpServers"][name]))
    return holders


def _pinned_channel_holder(project_path: str | None) -> str:
    """How one holder is named on every surface: a path, or the root."""

    return "the top level" if project_path is None else f"project {project_path}"


def pinned_channel_entry_finding(config_dir: Path) -> dict[str, str] | None:
    """INFRA-430: the ONE diagnostic about a profile's own
    ``<config_dir>/.claude.json`` -- whether it carries an
    ``mcpServers["harness-control"]`` entry (or its accepted legacy
    spelling) that PINS A SESSION IDENTITY,
    at the top level or in any ``projects[<path>]`` entry.

    Such an entry freezes one seat's cell/session/generation and hands
    it to every session a plain ``claude --resume`` starts in that
    project (cmux's own post-restart restore does exactly that), so the
    sidecar it starts always speaks for another seat and the hub refuses
    it. An entry of that name carrying no identity speaks for no seat
    and is not reported.

    Reads and reports only: not one byte of the file is written, here or
    anywhere else in Harness (lead decision 2026-09-22 -- rewriting an
    operator-owned live profile config needs an explicit operator yes,
    which ``555a22e3`` has not given; reporting needs none). Returns
    ``None`` when the file is absent, unreadable, unparseable or carries
    no such entry, and never raises: callers print/log it and carry on.
    The detail names the config path, the key and the holders -- never a
    value the entry carried.
    """

    path = config_dir / ".claude.json"
    try:
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        return None
    try:
        document: Any = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    projects = document.get("projects")
    holders = _pinned_channel_holders(
        document, projects if isinstance(projects, Mapping) else {}
    )
    if not holders:
        return None
    return _pinned_channel_finding(path, holders)


def _pinned_channel_finding(
    path: Path, holders: Iterable[tuple[str | None, str, Any]]
) -> dict[str, str]:
    """The finding dict for an already-located set of holders, in the
    same ``finding``/``detail``/``clears_with`` shape as
    :func:`stored_login_config_finding`."""

    holders = list(holders)
    where = ", ".join(
        f"mcpServers[{key!r}] in {_pinned_channel_holder(project)}"
        for project, key, _entry in holders
    )
    return {
        "finding": PINNED_CHANNEL_ENTRY_FINDING,
        "detail": (
            f"{path} carries a session-pinning control-channel entry: "
            f"{where}; "
            "Harness LEFT it exactly as found and never rewrites a live "
            "profile config. A profile carrying another seat's frozen "
            "identity is not a safe rotation destination, so it is "
            "reported bootstrap_incomplete until the entry is gone"
        ),
        "clears_with": _pinned_channel_clears_with(
            key for _project, key, _entry in holders
        ),
    }


class ProfileBootstrap:
    """Deterministically establish pre-flight state before a profile seats.

    Sol correction a06cbce0: Hermes selected an authenticated profile
    (max-a) and Claude stopped first on the theme chooser and then on
    repository trust, because authentication alone said nothing about
    onboarding/theme/trust state. A profile admitted for managed
    rotation must reach only the hermes-control trust gate (when
    required) and then the restored session — never a first-run dialog.

    ``ensure`` reads ``<config_dir>/.claude.json`` (treating a missing
    file as ``{}``) and establishes exactly four non-secret keys when
    absent or not already satisfied: ``hasCompletedOnboarding`` (true),
    ``theme`` (left untouched when already set, otherwise ``"dark"``),
    ``bypassPermissionsModeAccepted`` (true — every managed launch uses
    ``--dangerously-skip-permissions``, so its one-time warning dialog
    must never appear either), and a trust entry for exactly the
    managed repository path(s) this instance was given. It also REPORTS
    -- and never touches -- any ``hermes-control`` MCP server entry that
    PINS A SESSION IDENTITY (INFRA-430: that identity is per session and
    only ever comes from ``--mcp-config``; an entry of that name
    carrying no identity is left alone, and neither kind is ever
    removed or copied aside). A profile carrying one is reported NOT
    bootstrapped, which makes it ineligible for rotation until a human
    removes the entry.
    Every other key
    — including all credential/identity fields — is preserved
    untouched. Any read, parse, or write failure fails closed: the file
    is left exactly as found and the profile is reported not
    bootstrapped, never a crash.

    ``registry`` may be a CALLABLE returning one, resolved on every
    :meth:`ensure` (INFRA-406 final critique, A-5; the same pattern as
    ``cmux_surfaces.RegistryProfileDirectory``): the daemon's launch
    directories are resolved at use time, so trust must land in the
    directory the seat is about to launch from, not the one composed at
    start-up. A plain registry behaves exactly as before.

    INFRA-413 (gaps G1/G2): once ``config/seats.yaml`` has moved a slot
    (its profile carries ``legacy_config_dir``) the launch seeder may
    still answer EITHER of two directories -- the seat-private one, or
    the slot's ``profiles.yaml`` directory for every unhealthy seed --
    and it decides after this class has run. So the managed keys are
    established in both (the same pair
    ``cmux_surfaces.RegistryProfileDirectory.launch_dirs`` answers),
    except that the seat directory is written ONLY when ``layout`` (a
    :class:`SeatStoreLayout` or a callable returning one, resolved per
    call) says it is private by the realpath predicate the seed itself
    uses, :meth:`SeatStoreLayout.is_private`: a symlinked
    ``<seat_root>/<alias>`` would otherwise receive ``.claude.json``
    THROUGH the link, inside an account directory. No ``layout`` = not
    proven private = the legacy directory only. Beside a private
    directory the legacy one is written only when it already exists (it
    is the slot's login directory; a missing one is never created as a
    second directory). A profile with no
    ``legacy_config_dir`` (layout absent) is one directory, exactly as
    before.
    """

    def __init__(
        self,
        registry: ProfileRegistry | Callable[[], ProfileRegistry],
        *,
        repo_paths: Iterable[Path],
        layout: SeatStoreLayout | Callable[[], SeatStoreLayout] | None = None,
    ) -> None:
        self._registry = registry
        self._repo_paths = tuple(str(path) for path in repo_paths)
        self._layout = layout

    def ensure(self, alias: str) -> bool:
        """Idempotently establish onboarding/theme/trust state for alias.

        Returns whether ``.claude.json`` now satisfies every managed key
        in every directory the alias may launch from (class docstring).
        A missing file starts from ``{}``; unparseable JSON or any I/O
        failure fails closed without modifying the file.
        """

        registry = self._registry() if callable(self._registry) else self._registry
        try:
            profile = registry.get(alias)
        except ValueError:
            # The registry is resolved per call, so an alias removed from
            # ``profiles.yaml`` mid-run reaches here: not bootstrapped.
            return False
        legacy = profile.legacy_config_dir
        if legacy is None or legacy == profile.config_dir:
            return self._ensure_dir(alias, profile.config_dir)
        layout = self._layout() if callable(self._layout) else self._layout
        if layout is None or not layout.is_private(profile.config_dir):
            return self._ensure_dir(alias, legacy)
        private_ok = self._ensure_dir(alias, profile.config_dir, private=True)
        # The fallback is the slot's existing login directory: written
        # when it is there, never created as a second directory.
        legacy_ok = not legacy.is_dir() or self._ensure_dir(alias, legacy)
        return private_ok and legacy_ok

    def _ensure_dir(
        self, alias: str, config_dir: Path, *, private: bool = False
    ) -> bool:
        """``ensure`` for ONE of the directories ``alias`` may launch
        from. ``alias`` is carried for the INFRA-430 report only --
        that warning names the PROFILE whose config still pins another
        seat's identity, and this method is where INFRA-406 split
        ``ensure`` per directory."""

        if private and not self._ensure_private_dir(config_dir):
            return False
        path = config_dir / ".claude.json"
        try:
            raw = path.read_text(encoding="utf-8") if path.exists() else ""
        except OSError:
            return False
        try:
            original: Any = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return False
        if not isinstance(original, dict):
            return False

        document = dict(original)
        if document.get("hasCompletedOnboarding") is not True:
            document["hasCompletedOnboarding"] = True
        if "theme" not in document:
            document["theme"] = "dark"
        if document.get("bypassPermissionsModeAccepted") is not True:
            document["bypassPermissionsModeAccepted"] = True

        existing_projects = original.get("projects")
        projects = (
            dict(existing_projects) if isinstance(existing_projects, dict) else {}
        )
        for repo_path in self._repo_paths:
            existing_entry = projects.get(repo_path)
            entry = dict(existing_entry) if isinstance(existing_entry, dict) else {}
            entry["hasTrustDialogAccepted"] = True
            projects[repo_path] = entry
        # INFRA-430: a static channel entry that PINS A SESSION
        # IDENTITY freezes one seat's cell/session/generation and hands
        # it to every session a plain ``claude --resume`` starts in that
        # project (cmux's own post-restart restore does exactly that),
        # so it is always another seat's identity. Harness delivers that
        # identity ONLY through the per-session ``--mcp-config`` file.
        #
        # Lead decision (2026-09-22): Harness REPORTS such an entry and
        # NEVER REWRITES THE FILE. The earlier candidate removed the
        # entry (after copying it aside verbatim); the review held that
        # rewriting an operator-owned live ``.claude.json`` needs an
        # explicit operator yes -- INFRA-430's out-of-scope list names
        # "rewriting the MCP config generator" and operator decision
        # ``555a22e3`` is still pending. Not rewriting needs no yes, so
        # detection is unchanged (top level and every project entry,
        # identity-carrying only) and nothing follows it: no removal, no
        # backup copy, not one byte written on account of the entry.
        #
        # Coordinator decision (2026-09-21), still scoping detection: an
        # entry named ``hermes-control`` that pins no session speaks for
        # no seat and is not reported at all -- another lane may own it.
        #
        # The report uses the surfaces that already existed: one warning
        # per holder plus one stderr line (where an agent looks), naming
        # the profile alias, the holder and the key -- never any value
        # the entry carried -- and ``ensure`` returns ``False``, which
        # ``ClaudeProfileProbe`` reports as ``bootstrap_incomplete``.
        # ``account_switch.audit_stores`` reports the same finding per
        # store, with zero writes.
        #
        # That ineligibility is deliberate, and it is a CHANGE from the
        # removing candidate, which reported the profile eligible once
        # the entry was gone (only a FAILED copy left it ineligible). A
        # profile that still presents another seat's identity to every
        # session started in it is not a safe rotation destination, so
        # it stays out of rotation until the entry is removed by hand or
        # by the audited command a later ticket owns.
        satisfied = True
        holders = _pinned_channel_holders(document, projects)
        if holders:
            satisfied = False
            for project_path, key, _entry in holders:
                where = _pinned_channel_holder(project_path)
                _LOGGER.warning(
                    "profile %s: LEFT the session-pinning mcpServers[%r] "
                    "entry in %s of %s in place; remove it by hand or "
                    "through a later audited command (%s). Harness never "
                    "rewrites a live profile config, so this profile stays "
                    "bootstrap_incomplete -- and out of rotation -- until "
                    "the entry is gone.",
                    alias,
                    key,
                    where,
                    path,
                    _pinned_channel_clears_with((key,)),
                )
                _announce_pinned_channel_finding(
                    f"harness: profile {alias}: LEFT the session-pinning "
                    f"mcpServers[{key!r}] entry in {where} "
                    f"of {path} in place; remove it by hand or through a "
                    "later audited command"
                )
        document["projects"] = projects

        if document == original:
            return satisfied
        try:
            if not private:
                config_dir.mkdir(parents=True, exist_ok=True)
            self._write_atomic(path, document)
        except OSError:
            return False
        return satisfied

    def _ensure_private_dir(self, config_dir: Path) -> bool:
        """``<seat_root>`` and the seat directory, owner-only.

        Run BEFORE the document is read, so the steady state -- every
        managed key already satisfied, nothing to write -- still tightens
        the modes (second critique). ``mkdir(mode=)`` applies only to a
        directory THIS call creates and is masked by the umask besides, so
        each directory is chmodded after the fact, exactly as the seed
        does it for the seat directory (``seat_store._ensure_directory``);
        the seed never touched ``<seat_root>``, which is what leaked the
        list of seat aliases on a machine whose directories predate this.

        Returns False only when the directories cannot be made at all --
        a chmod that fails (someone else's directory, a read-only mount)
        leaves the keys landing as before rather than turning a loose mode
        into a bootstrap that can never complete.
        """

        try:
            config_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The parent is tightened BEFORE the seat directory is made
            # inside it: a umask carrying owner bits leaves the fresh
            # ``<seat_root>`` at 0000, and the mkdir below would then fail
            # on a directory only a hand chmod could ever repair.
            self._tighten(config_dir.parent)
            config_dir.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            return False
        self._tighten(config_dir)
        return True

    @staticmethod
    def _tighten(directory: Path) -> None:
        """chmod ``directory`` to 0700 when this user owns it and its mode
        is not already that. Never through a symlink (the seat directory
        the bootstrap writes is proven private by realpath before this
        runs, and the parent is checked here for the same reason), and
        never raising: a chmod failure is not a reason to withhold the
        managed keys."""

        with contextlib.suppress(OSError):
            if directory.is_symlink():
                return
            info = directory.stat()
            if info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) != 0o700:
                directory.chmod(0o700)

    @staticmethod
    def _write_atomic(path: Path, document: dict[str, Any]) -> None:
        """Validated temp file, fsync, atomic replace, directory fsync.

        Mirrors ``hook_install.ProfileHookInstaller._write_atomic``: the
        original ``.claude.json`` stays complete and parseable through
        any interruption, and its permissions survive the replacement.
        """

        payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
        json.loads(payload)  # the document must round-trip before it lands
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
        descriptor, temporary = tempfile.mkstemp(
            prefix=".claude-", suffix=".tmp", dir=str(path.parent)
        )
        try:
            os.write(descriptor, payload.encode("utf-8"))
            os.fsync(descriptor)
            os.fchmod(descriptor, mode)
        finally:
            os.close(descriptor)
        try:
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class ClaudeProfileProbe:
    """Verify that Claude CLI resolves to first-party subscription auth."""

    def __init__(
        self,
        registry: ProfileRegistry,
        command: JsonCommand | None = None,
        *,
        base_env: Mapping[str, str],
        now: Callable[[], datetime] | None = None,
        bootstrap: ProfileBootstrap | None = None,
    ) -> None:
        self._registry = registry
        self._command = command or SubprocessJsonCommand()
        self._base_env = base_env
        self._now = now or (lambda: datetime.now(UTC))
        self._bootstrap = bootstrap

    def check(self, alias: str) -> ProfileHealth:
        """Probe one profile and discard all account identity fields.

        Authentication alone is not enough to admit a profile for
        managed rotation (Sol correction a06cbce0): when this probe
        carries a :class:`ProfileBootstrap`, an authenticated profile is
        eligible only once its onboarding/theme/trust state is
        deterministically established, so no first-run dialog can ever
        surface in a restored session.

        INFRA-390 (live incident 2026-09-19): the probe boundary for
        THIS ONE profile is fully isolated here -- a killed probe, a
        genuinely failed one, or anything else :attr:`_command` raises
        becomes THIS profile's typed, ineligible outcome, never an
        exception a caller (``open_runtime``'s startup loop, the
        maintenance tick) has to catch to keep checking every other
        profile.
        """

        # Sol correction c506a423 packet 2 (M2): computed BEFORE the
        # try, so a registry/alias error (never a probe boundary
        # failure) is never misclassified as ``probe_failed`` by the
        # catches below.
        launch_env = self._registry.launch_env(alias, self._base_env)
        try:
            result = self._command.run_json(
                ["claude", "auth", "status", "--json"], launch_env
            )
        except ProbeTimedOut:
            # Packet 6: a killed probe is its own typed, ineligible
            # outcome -- never a login verdict, never a capacity fact;
            # the next tick probes again.
            return ProfileHealth(
                profile_alias=alias,
                eligible=False,
                reason=PROBE_TIMED_OUT_REASON,
                last_checked_at=self._now(),
            )
        except ProbeFailed as error:
            # The production runner's own typed, redacted probe
            # failure -- a missing executable, a non-zero exit with no
            # parseable body, or a body that is not a JSON object.
            _LOGGER.warning(
                "profile %s: probe failed (%s); treating as unavailable "
                "-- no other profile is affected",
                alias,
                error.kind,
            )
            return ProfileHealth(
                profile_alias=alias,
                eligible=False,
                reason=PROBE_FAILED_REASON,
                last_checked_at=self._now(),
            )
        except Exception as error:
            # Narrower catch-all kept ONLY for a ``JsonCommand``
            # implementation other than the production
            # ``SubprocessJsonCommand`` -- this method's own docstring
            # contract (above) isolates THIS profile from "anything
            # else :attr:`_command` raises", and ``JsonCommand`` is a
            # structural Protocol any test double or future
            # implementation can satisfy without ever raising
            # ``ProbeFailed``. Against the production runner this can
            # no longer trigger from ``run_json`` (wrapped as
            # ``ProbeFailed`` above) or from ``launch_env`` (moved
            # above the ``try``). Redacted: only the exception's TYPE
            # is logged, never its message (a raw probe body or an
            # injected double's message can carry account identity);
            # no other profile, and no caller of ``check``, is
            # affected.
            _LOGGER.warning(
                "profile %s: probe failed unexpectedly (%s); treating as "
                "unavailable -- no other profile is affected",
                alias,
                type(error).__name__,
            )
            return ProfileHealth(
                profile_alias=alias,
                eligible=False,
                reason=PROBE_FAILED_REASON,
                last_checked_at=self._now(),
            )
        logged_in = result.get("loggedIn") is True
        eligible = (
            logged_in
            and result.get("authMethod") == "claude.ai"
            and result.get("apiProvider") == "firstParty"
            and result.get("subscriptionType") == "max"
        )
        # INFRA-388: an expired/revoked login is reported as its own
        # reason, distinct from a live login on the wrong plan/provider.
        # Neither is a capacity fact: this probe never records (and no
        # caller derives from it) a ``profile_capacity_observations`` row.
        if eligible:
            reason = "eligible"
        elif not logged_in:
            reason = NOT_LOGGED_IN_REASON
        else:
            reason = "not_first_party_subscription"
        if eligible and self._bootstrap is not None:
            if self._bootstrap.ensure(alias):
                reason = "eligible"
            else:
                eligible = False
                reason = "bootstrap_incomplete"
        return ProfileHealth(
            profile_alias=alias,
            eligible=eligible,
            reason=reason,
            last_checked_at=self._now(),
        )


_DEVELOPMENT_LANE = "development"


@dataclass(frozen=True, slots=True)
class ProfileLease:
    """One (project, lane)-to-profile affinity lease.

    INFRA-219 L4: ``lane_role`` defaults to ``"development"`` so every
    call site that predates the dual-lane model keeps constructing (and
    reading) exactly the lease it always did.
    """

    project_key: str
    profile_alias: str
    acquired_at: datetime
    lane_role: str = _DEVELOPMENT_LANE


# Fable budgets cycle weekly. A non-capped attestation older than one
# full cycle predates the budget window running now, so it says nothing
# about remaining capacity and no longer counts as current evidence.
CAPACITY_EVIDENCE_FRESHNESS = timedelta(days=7)

# INFRA-382 (Sol correction 64d8dfec packet 2): the response watchdog's
# native session-limit family (``limit_kind == "session"``). A session
# cap is independently active alongside a still-live weekly-Fable or
# monthly-spend cap on the SAME real model -- unlike those two families,
# it is never recorded because it "clears" the other; it is its own,
# much shorter-lived fact. It must never share the base family's
# (profile_alias, model) newest-row slot, or a session observation
# would silently replace -- and, on its own short expiry, silently
# un-refuse -- an independently active account-level cap.
SESSION_LIMIT_KIND = "session"
_SESSION_MODEL_SUFFIX = ":session"


def capacity_model_for_provider(provider: str) -> str:
    """The base capacity dimension a profile of ``provider`` is admitted
    on: ``fable`` (the weekly Claude budget every Claude-only caller has
    always read) or ``codex`` (the ChatGPT Codex rate-limit window)."""

    return "codex" if provider == "codex" else "fable"


def capacity_model_for_limit_kind(model: str, limit_kind: str | None) -> str:
    """The durable ``(profile_alias, model)`` dimension key one capacity
    observation is written to and read from, derived from ``limit_kind``.

    Every family except ``session`` keeps writing/reading under
    ``model`` unchanged -- the pre-INFRA-382 weekly-Fable and
    monthly-spend families' single-slot, newest-observation-wins
    contract (a newer authoritative ``available`` observation clears
    either) is untouched. A ``session`` observation gets its OWN slot
    (``f"{model}:session"``) so it is evaluated as a distinct,
    independently active capacity dimension instead of overwriting
    whichever of those two families most recently wrote the plain
    ``model`` slot.
    """

    if limit_kind == SESSION_LIMIT_KIND:
        return f"{model}{_SESSION_MODEL_SUFFIX}"
    return model


@dataclass(frozen=True, slots=True)
class CapacityObservation:
    """One durable, model-specific capacity fact about a profile.

    ``state`` is ``available`` (an operator attested remaining budget) or
    ``capped`` (the provider reported the budget exhausted). A capped
    observation with a ``resets_at`` horizon evidences availability again
    once that horizon passes; one without a horizon fails closed until a
    newer observation supersedes it.
    """

    profile_alias: str
    model: str
    state: str
    source: str
    observed_at: datetime
    resets_at: datetime | None = None
    detail: str | None = None
    # INFRA-180: NULL/omitted means the pre-existing weekly-Fable family;
    # "monthly_spend" marks a hard, account-level cap that only clears
    # via a newer authoritative provider observation, never a horizon.
    # Defaulted last so every existing construction site keeps working.
    limit_kind: str | None = None


class CapacityEvidencePort(Protocol):
    """Read-side boundary for durable capacity observations."""

    def latest(
        self,
        profile_alias: str,
        model: str,
    ) -> CapacityObservation | None: ...


@dataclass(frozen=True, slots=True)
class CapacityRefusal:
    """One typed capacity-admission refusal from
    :func:`capacity_admission_refusal` (INFRA-370, Sol correction
    da84180a packet 1b).

    ``kind`` is ``"missing"`` (no fable observation at all), ``"stale"``
    (the newest admitting evidence is older than
    :data:`CAPACITY_EVIDENCE_FRESHNESS`) or ``"capped"`` (a live durable
    cap). ``refused_alias`` is the alias whose OWN evidence refused --
    equal to ``requested_alias`` unless the refusal came through an
    alias->account link, in which case it names the linked alias whose
    cap applies to every alias of that account. ``text`` is the exact
    human refusal line ``ProfilePool.last_refusal`` has always carried.
    """

    requested_alias: str
    refused_alias: str
    kind: str
    text: str


def own_capacity_refusal(
    alias: str,
    now: datetime,
    evidence: CapacityEvidencePort | None,
    *,
    model: str = "fable",
) -> CapacityRefusal | None:
    """The one-alias half of :func:`capacity_admission_refusal`: fail
    closed unless ``alias``'s OWN current fable-capacity evidence admits
    it AND ``alias`` carries no still-active session cap (INFRA-382).

    The elapsed-reset rule is the durable one :class:`CapacityObservation`
    documents: a capped observation whose ``resets_at`` horizon has
    passed evidences availability again AS OF that horizon (the budget
    cycled), and is then subject to the same freshness bar as any other
    admitting evidence; a cap with no horizon, or a monthly-spend cap,
    clears only through a newer observation. ``None`` with no evidence
    port wired, so un-ported callers keep their historical behavior.

    The base (weekly-Fable/monthly-spend) check above is entirely
    unchanged and always takes priority: a session cap never supersedes
    it, and once it refuses, the session dimension is never even read.
    Only when the base evidence itself would ADMIT does a still-active
    session cap (:func:`session_capacity_refusal`, its own independent
    ``(profile_alias, model)`` dimension -- see
    :func:`capacity_model_for_limit_kind`) additionally refuse, and only
    until its own exact ``resets_at``. Unlike the base family, a
    profile with no session-cap history at all is not "unproven": a
    missing or already-reset session observation is simply not a
    refusal.
    """

    if evidence is None:
        return None
    observation = evidence.latest(alias, model)
    if observation is None:
        return CapacityRefusal(
            requested_alias=alias,
            refused_alias=alias,
            kind="missing",
            text=f"{alias}: no current {model} capacity evidence",
        )
    if observation.state == "capped":
        monthly = _monthly_spend_refusal_of(alias, observation)
        if monthly is not None:
            return monthly
        if observation.resets_at is None:
            return CapacityRefusal(
                requested_alias=alias,
                refused_alias=alias,
                kind="capped",
                text=(
                    f"{alias}: {model}-capped with no reset horizon; only a "
                    "newer capacity observation (operator attestation) "
                    "clears it"
                ),
            )
        if observation.resets_at > now:
            return CapacityRefusal(
                requested_alias=alias,
                refused_alias=alias,
                kind="capped",
                text=(
                    f"{alias}: {model}-capped until {observation.resets_at.isoformat()}"
                ),
            )
        # The horizon passed: the budget cycled, so the observation
        # now evidences availability as of its reset time.
        effective_at = observation.resets_at
    else:
        effective_at = observation.observed_at
    if now - effective_at > CAPACITY_EVIDENCE_FRESHNESS:
        return CapacityRefusal(
            requested_alias=alias,
            refused_alias=alias,
            kind="stale",
            text=(
                f"{alias}: {model} capacity evidence is stale "
                f"(observed {effective_at.isoformat()})"
            ),
        )
    return session_capacity_refusal(alias, now, evidence, model=model)


def _monthly_spend_refusal_of(
    alias: str, observation: CapacityObservation | None
) -> CapacityRefusal | None:
    if (
        observation is None
        or observation.state != "capped"
        or observation.limit_kind != "monthly_spend"
    ):
        return None
    return CapacityRefusal(
        requested_alias=alias,
        refused_alias=alias,
        kind="capped",
        text=(
            f"{alias}: monthly-spend capped; operator/account "
            "action required; only a newer authoritative provider "
            "observation clears it"
        ),
    )


def monthly_spend_refusal(
    alias: str, evidence: CapacityEvidencePort | None
) -> CapacityRefusal | None:
    """The live monthly-spend cap half of :func:`own_capacity_refusal`
    on its own: ``alias``'s newest base-slot observation is a
    ``monthly_spend`` cap. A hard, account-level cap with no reset
    horizon, cleared only by a newer authoritative observation -- it is
    not one of the usage meters, so INFRA-510's all-models destination
    admission checks it separately."""

    if evidence is None:
        return None
    return _monthly_spend_refusal_of(alias, evidence.latest(alias, "fable"))


def session_capacity_refusal(
    alias: str,
    now: datetime,
    evidence: CapacityEvidencePort | None,
    *,
    model: str = "fable",
) -> CapacityRefusal | None:
    """The additive INFRA-382 half of :func:`own_capacity_refusal`:
    refuse ``alias`` only for a LIVE, unexpired native session cap, read
    from its own independent ``(profile_alias, model)`` slot (see
    :func:`capacity_model_for_limit_kind`) -- never the base weekly-
    Fable/monthly-spend slot :func:`own_capacity_refusal` already
    checked.

    Deliberately narrower than the base check: no observation at all,
    or one whose ``resets_at`` has already passed, is simply not a
    refusal (``None``) -- a session cap is a short-lived fact with its
    own exact clock, not a "must be proven fresh" requirement like the
    base family's missing/stale bar. Restart/replay/competing writers
    all read this same durable row, so the result never depends on
    insertion order -- only on which row is newest BY OBSERVATION ID
    for this one dimension, exactly like every other capacity family.
    """

    if evidence is None:
        return None
    observation = evidence.latest(
        alias, capacity_model_for_limit_kind(model, SESSION_LIMIT_KIND)
    )
    if observation is None or observation.state != "capped":
        return None
    if observation.resets_at is None:
        return CapacityRefusal(
            requested_alias=alias,
            refused_alias=alias,
            kind="capped",
            text=(
                f"{alias}: session-capped with no reset horizon; only a "
                "newer capacity observation clears it"
            ),
        )
    if observation.resets_at > now:
        return CapacityRefusal(
            requested_alias=alias,
            refused_alias=alias,
            kind="capped",
            text=f"{alias}: session-capped until {observation.resets_at.isoformat()}",
        )
    return None


def linked_aliases_of(evidence: object, alias: str) -> frozenset[str]:
    """Every OTHER alias ``evidence`` (duck-typed: the base
    :class:`CapacityEvidencePort` declares only ``latest``) records as
    sharing ``alias``'s real underlying account -- INFRA-370's durable
    alias->account link. Empty with no port, no ``linked_aliases``
    attribute, or no link."""

    if evidence is None:
        return frozenset()
    linker = getattr(evidence, "linked_aliases", None)
    if linker is None:
        return frozenset()
    return frozenset(a for a in linker(alias) if a != alias)


def capacity_admission_refusal(
    alias: str,
    now: datetime,
    *,
    evidence: CapacityEvidencePort | None,
    model: str = "fable",
) -> CapacityRefusal | None:
    """THE one shared capacity-admission predicate (INFRA-370, Sol
    correction da84180a packet 1b): used identically by
    ``ProfilePool.acquire``/``reserve_replacement``/
    ``eligible_replacements``/``eligible_switch_destinations`` and by
    ``account_switch.AccountSwitch`` (``_begin``'s zero-write pre-check
    and ``_verify_destination``), so the account-switch operation and
    the selector can never disagree about a candidate.

    Rule: ``alias``'s own evidence must admit it (:func:`own_capacity_refusal`
    -- missing, stale, or capped refuses; an elapsed reset horizon
    admits as of the horizon, subject to freshness) AND every alias the
    durable alias->account link groups with it must admit too -- a live
    cap recorded on any alias of the underlying account applies to
    every alias of that account (``refused_alias`` names which one).
    """

    own = own_capacity_refusal(alias, now, evidence, model=model)
    if own is not None:
        return own
    for linked in sorted(linked_aliases_of(evidence, alias)):
        linked_refusal = own_capacity_refusal(linked, now, evidence, model=model)
        if linked_refusal is not None:
            return CapacityRefusal(
                requested_alias=alias,
                refused_alias=linked,
                kind=linked_refusal.kind,
                text=(
                    f"{alias}: linked account {linked!r} is capped (shared "
                    f"budget): {linked_refusal.text}"
                ),
            )
    return None


class ReservationPort(Protocol):
    """Read-side boundary for aliases reserved by a LIVE failed-launch
    reseat (INFRA-302 P2, Sol correction f43f4cad).

    A failed-launch reseat's durable authority is one row in
    ``failed_launch_reseats``; while that row is ``staged`` or
    ``transferred`` its ``replacement_profile_alias`` is spoken for and
    must never be handed to an unrelated ordinary allocation. This port
    is the read-only boundary ``ProfilePool`` consults for that -- the
    reseat module's own selection already excludes leased/reserved
    aliases through :meth:`ProfilePool.eligible_replacements`, but
    Sol's correction is that the SAME exclusion must also hold at every
    other authoritative profile-acquisition boundary, not only there.
    """

    def reserved_aliases(self) -> frozenset[str]: ...


class AccountIdentityRecordPort(Protocol):
    """Read-side boundary for the latest durable INFRA-370 account-switch
    alias->account binding. Implemented, DB-backed, by
    ``cells.ProfileCapacityEvidence.account_fingerprint`` -- this module
    stays a leaf (never imports ``cells`` or ``sqlite3``)."""

    def account_fingerprint(self, profile_alias: str) -> str | None: ...


def profile_account_identity(
    alias: str,
    *,
    records: AccountIdentityRecordPort | None,
    prober: Callable[[str], str | None] | None = None,
) -> str | None:
    """Resolve ``alias``'s current real-account fingerprint (INFRA-370):
    the latest durable ``account_switch.bound`` record when one exists,
    else ``prober(alias)`` -- a fresh ``claude auth status --json``
    probe's account-identity port, wired by the caller (mirrors
    ``account_switch.AccountIdentityPort.resolve(...).fingerprint()``).
    ``None`` when neither source resolves anything.

    Durable-record-first is a deliberate efficiency/availability choice
    for this GENERAL-PURPOSE reader (used by capacity/occupancy code
    grouping aliases by account) -- it is NOT what
    ``account_switch.AccountSwitch``'s own ``same_account`` safety check
    uses, which always re-probes fresh rather than trusting a durable
    record that could have gone stale.
    """

    if records is not None:
        recorded = records.account_fingerprint(alias)
        if recorded is not None:
            return recorded
    if prober is None:
        return None
    return prober(alias)


@dataclass(frozen=True, slots=True)
class AccountRequirement:
    """Which accounts one (project, lane) may be seated on: those whose
    ``provider`` is the subscription the lane's runtime logs in to
    (``claude`` for a ``claude-code`` seat, ``codex`` for a ``codex``
    seat). The default -- any Claude account -- is the pool's behavior
    from before provider tagging existed.

    Provider is this requirement's only filter. A template's
    ``profile_constraint`` narrows the candidates separately
    (INFRA-579: :meth:`ProfilePool.acquire`'s ``profile_constraint``),
    after the provider match.
    """

    provider: str = DEFAULT_PROFILE_PROVIDER

    def admits(self, profile: ProfileConfig) -> bool:
        return profile.provider == self.provider

    def describe(self) -> str:
        return f"a {self.provider} account"


class AccountRequirementPort(Protocol):
    """Read-side boundary naming each (project, lane)'s
    :class:`AccountRequirement`. Implemented from the role topology
    (``role_topology.LaneAccountRequirements``); this module stays a
    leaf and never reads the topology itself."""

    def requirement(self, project_key: str, lane_role: str) -> AccountRequirement: ...


_ANY_CLAUDE_ACCOUNT = AccountRequirement()


class ProfileConstraintRefused(RuntimeError):
    """INFRA-579: no alias in the registry satisfies the resolved role
    template's ``profile_constraint`` glob (``fnmatch.fnmatchcase``; an
    exact alias is an exact match).

    Raised by :meth:`ProfilePool.acquire` and
    :meth:`ProfilePool.reserve_replacement` instead of their ordinary
    ``None``-plus-``last_refusal`` capacity contract: a constraint no
    registered alias could EVER satisfy is a durable configuration
    mismatch (the wrong glob, or a profile removed from ``config/
    profiles.yaml``) an operator must fix, never something the existing
    ``waiting_for_profile`` "retry once capacity frees up" status
    describes. ``status`` is the exact typed refusal code the caller
    reports (``profile_constraint_unsatisfied``).
    """

    def __init__(self, status: str) -> None:
        self.status = status
        super().__init__(status)


@dataclass(slots=True)
class _PoolState:
    eligible: bool = False
    cooldown_until: datetime | None = None
    active_project_count: int = 0


class ProfilePool:
    """Lease healthy profile slots while preserving (project, lane) affinity.

    INFRA-219 L4: leases were keyed by ``project_key`` alone, so a
    harness cell dispatched alongside an active development cell for
    the same project could never hold its own lease -- ``acquire``
    returned the development lane's existing affinity verbatim, and the
    harness cell's durable insert then collided with it on
    ``profile_alias``. Every lease operation below is now keyed by
    ``(project_key, lane_role)``, with ``lane_role`` defaulting to
    ``"development"`` so every zero-argument call site that predates the
    dual-lane model keeps today's exact behavior. The profile-slot
    states (``_states``, keyed by alias) stay untouched: they are the
    shared, global resource limit -- one profile serves one lease at a
    time, across every project and lane -- while only the lease KEY
    gained a lane dimension.
    """

    def __init__(
        self,
        registry: ProfileRegistry,
        *,
        now: Callable[[], datetime] | None = None,
        capacity_evidence: CapacityEvidencePort | None = None,
        reservations: ReservationPort | None = None,
        requirements: AccountRequirementPort | None = None,
    ) -> None:
        self._registry = registry
        self._now = now or (lambda: datetime.now(UTC))
        # Without a requirement port every lane takes any Claude account,
        # exactly the selection from before provider tagging existed.
        self._requirements = requirements
        # Without a capacity-evidence port the pool keeps its historical
        # auth-health-only selection, so construction sites that predate
        # the INFRA-197-C2 wiring keep working unchanged.
        self._capacity_evidence = capacity_evidence
        # INFRA-302 P2 (Sol correction f43f4cad): without a reservation
        # port wired, every existing construction site keeps its exact
        # historical selection -- no alias is ever skipped for this
        # reason unless a caller opts in.
        self._reservations = reservations
        self._states = {
            profile.alias: _PoolState() for profile in registry.all_profiles
        }
        self._leases: dict[tuple[str, str], ProfileLease] = {}
        self._replacement_reservations: dict[tuple[str, str], ProfileLease] = {}
        self._last_refusal: str | None = None

    @property
    def last_refusal(self) -> str | None:
        """Why the latest seating attempt refused its candidates.

        INFRA-205: written by first seating (:meth:`acquire`) as well as
        by :meth:`reserve_replacement`, since both now apply the same
        capacity rule and both owe the caller the evidence gap by name.
        INFRA-302: also written by :meth:`eligible_replacements`, the
        read-only survey of that same rule.
        """

        return self._last_refusal

    def note_refusal(self, text: str | None) -> None:
        """Publicly record a refusal reason (INFRA-302 P2, Sol correction
        f43f4cad).

        Lets a caller that refuses a candidate AFTER pool selection --
        e.g. ``cells.ProjectCellService._create_cell``'s lease-insert
        guard, which re-checks a chosen alias against a live
        failed-launch reseat on the SAME connection right before the
        ``profile_leases`` insert -- record the reason on
        ``last_refusal`` without reaching into the private
        ``_last_refusal`` attribute.
        """

        self._last_refusal = text

    def _reserved_aliases(self) -> frozenset[str]:
        """Aliases a wired :class:`ReservationPort` currently reserves.

        Empty (never skips anything) with no port wired, so every
        construction site that predates INFRA-302 P2 keeps its exact
        historical selection.
        """

        if self._reservations is None:
            return frozenset()
        return self._reservations.reserved_aliases()

    def requirement(self, project_key: str, lane_role: str) -> AccountRequirement:
        """The :class:`AccountRequirement` (project, lane) is seated under."""

        if self._requirements is None:
            return _ANY_CLAUDE_ACCOUNT
        return self._requirements.requirement(project_key, lane_role)

    def _candidates(
        self, project_key: str, lane_role: str, refusals: list[str]
    ) -> tuple[ProfileConfig, ...]:
        """Every profile the lane's requirement admits, in scheduling
        order. When it admits none at all, says so on ``refusals`` --
        the operator's next step is a ``config/profiles.yaml`` or
        ``config/roles.yaml`` edit, not a wait."""

        requirement = self.requirement(project_key, lane_role)
        candidates = tuple(
            profile
            for profile in self._registry.all_profiles
            if requirement.admits(profile)
        )
        if not candidates:
            refusals.append(
                f"no profile in config/profiles.yaml is {requirement.describe()} "
                f"(the {lane_role} lane of project {project_key})"
            )
        return candidates

    def acquire(
        self,
        project_key: str,
        lane_role: str = _DEVELOPMENT_LANE,
        *,
        exclude_aliases: Collection[str] = (),
        profile_constraint: str | None = None,
    ) -> ProfileLease | None:
        """Return the existing affinity or lease the first available slot.

        INFRA-219 L4: keyed by ``(project_key, lane_role)`` -- a harness
        lane never inherits, and never blocks on, the development lane's
        existing affinity for the same project; it competes for a slot
        exactly as a distinct project would.

        INFRA-302 (reopened, operator correction 2026-09-13): first
        seating now applies the SAME strict ``_capacity_refusal`` that
        ``reserve_replacement`` already applies -- one rule governs both
        paths. INFRA-205's narrower ``_durable_cap_refusal`` (refuse
        only a live durable cap; treat "no observation" as
        eligible-to-probe) is superseded here: live incident INFRA-323
        seated a brand-new Builder on max-a before capacity was proven,
        and the account turned out capped for a week. A profile with no
        fresh fable-capacity evidence is not seatable for a first
        launch; it must be probed first (``provider-probe
        --fable-capacity`` records the observation). Without a
        capacity-evidence port wired, ``_capacity_refusal`` returns None
        for every candidate, so an un-ported pool keeps its exact
        historical auth-health-only behavior.

        ``last_refusal`` is reset to None at the start of every attempt
        that gets past the existing-lease short-circuit, then set to
        every refused candidate's evidence gap, joined with "; ",
        exactly as ``reserve_replacement`` reports it.

        INFRA-396: ``exclude_aliases`` names aliases this lane may never
        be seated on, skipped before any other check with their own
        refusal text. Empty by default, so every caller that predates it
        keeps its exact historical selection. Its one caller is the
        review lane (``review_seat_lane.ReviewSeatRecovery``), which
        passes the project's Builder aliases: a project's Reviewer must
        not run on its Builder's account, and ``ReviewerSeatRegistry.
        register`` already REFUSES one that does -- without this the
        pool would hand back the Builder's alias and the register would
        refuse it every tick, a loop rather than a wait.

        INFRA-302 P2 (Sol correction f43f4cad): with a
        :class:`ReservationPort` wired, an alias currently reserved by
        a LIVE failed-launch reseat is skipped before the capacity
        check, with its own refusal text joined in the same way -- the
        durable authoritative boundary this correction closes, not
        only the reseat module's own selection.

        INFRA-579: ``profile_constraint``, when given, is the resolved
        lane template's ``profile_constraint`` glob -- every alias NOT
        matching it (``fnmatch.fnmatchcase``; an exact alias is an exact
        match) is never a candidate for this lane at all, silently, the
        same way an alias belonging to a different lane never was.
        ``None`` (every caller that predates this parameter) keeps
        today's exact behavior. When NO alias in the whole registry
        matches, this raises :class:`ProfileConstraintRefused` rather
        than falling through to the ordinary ``None``/``last_refusal``
        contract -- a constraint no alias could EVER satisfy is a
        configuration mismatch, not a capacity gap a retry clears.
        """

        key = (project_key, lane_role)
        existing = self._leases.get(key)
        if existing is not None:
            return existing

        if profile_constraint is not None and not any(
            fnmatch.fnmatchcase(profile.alias, profile_constraint)
            for profile in self._registry.all_profiles
        ):
            raise ProfileConstraintRefused("profile_constraint_unsatisfied")

        now = self._now()
        reserved = self._reserved_aliases()
        excluded = frozenset(exclude_aliases)
        self._last_refusal = None
        refusals: list[str] = []
        for profile in self._candidates(project_key, lane_role, refusals):
            if profile_constraint is not None and not fnmatch.fnmatchcase(
                profile.alias, profile_constraint
            ):
                continue
            state = self._states[profile.alias]
            cooling_down = (
                state.cooldown_until is not None and state.cooldown_until > now
            )
            if state.eligible and not cooling_down and state.active_project_count == 0:
                if profile.alias in excluded:
                    refusals.append(
                        f"{profile.alias}: excluded from the {lane_role} lane "
                        f"of project {project_key}"
                    )
                    continue
                if profile.alias in reserved:
                    refusals.append(
                        f"{profile.alias}: reserved by a live failed-launch reseat"
                    )
                    continue
                refusal = self._capacity_refusal(profile.alias, now)
                if refusal is not None:
                    refusals.append(refusal)
                    continue
                lease = ProfileLease(project_key, profile.alias, now, lane_role)
                self._leases[key] = lease
                state.active_project_count += 1
                return lease
        if refusals:
            self._last_refusal = "; ".join(refusals)
        return None

    def restore(
        self,
        project_key: str,
        profile_alias: str,
        acquired_at: datetime,
        *,
        lane_role: str = _DEVELOPMENT_LANE,
        cooldown_until: datetime | None = None,
    ) -> ProfileLease:
        """Rehydrate one durable affinity before new admission begins.

        INFRA-302 P2 (Sol correction f43f4cad): deliberately does NOT
        consult a wired :class:`ReservationPort`. A reservation guards
        NEW allocation onto a live failed-launch reseat's replacement
        alias; restoring a lease row that already durably exists is
        not an allocation at all, and a reseat can never reserve an
        alias another project's durable lease already holds (both
        ``reserve_replacement`` and ``eligible_replacements`` exclude
        every leased alias before a reseat ever stages). Refusing
        restoration here would only make an already-durable, already-
        legitimate lease unrehydratable.
        """

        self._registry.get(profile_alias)
        key = (project_key, lane_role)
        existing = self._leases.get(key)
        if existing is not None:
            if existing.profile_alias == profile_alias:
                return existing
            raise ValueError("project lane has conflicting durable profile leases")
        state = self._states[profile_alias]
        if state.active_project_count != 0:
            raise ValueError("profile has conflicting durable project leases")
        lease = ProfileLease(project_key, profile_alias, acquired_at, lane_role)
        self._leases[key] = lease
        state.active_project_count = 1
        state.cooldown_until = cooldown_until
        return lease

    def release(
        self, project_key: str, reason: str, *, lane_role: str = _DEVELOPMENT_LANE
    ) -> None:
        """Release a project lane's affinity with a reason for the journal."""

        if not reason:
            raise ValueError("profile release reason is required")
        lease = self._leases.pop((project_key, lane_role), None)
        if lease is not None:
            self._states[lease.profile_alias].active_project_count -= 1

    def reserve_replacement(
        self,
        project_key: str,
        exclude_alias: str,
        *,
        lane_role: str = _DEVELOPMENT_LANE,
        profile_constraint: str | None = None,
    ) -> ProfileLease | None:
        """Reserve another healthy slot while preserving the current lease.

        With a capacity-evidence port injected, a candidate is refused
        unless it holds current, non-capped fable-capacity evidence: auth
        health alone once seated a profile whose weekly Fable budget was
        already exhausted. Each refusal is recorded on ``last_refusal``
        so the caller's failure message can name the evidence gap.

        INFRA-302 P2 (Sol correction f43f4cad): with a
        :class:`ReservationPort` wired, an alias currently reserved by a
        LIVE failed-launch reseat is likewise skipped before the
        capacity check -- an ORDINARY rotation must never select the
        alias a reseat is mid-flight staging or transferring onto,
        exactly as first seating (:meth:`acquire`) now refuses it.

        INFRA-579: ``profile_constraint``, exactly as :meth:`acquire`
        applies it -- every non-matching alias is never a replacement
        candidate, and :class:`ProfileConstraintRefused` is raised
        (instead of the ordinary ``None``/``last_refusal`` contract)
        when NO alias other than ``exclude_alias`` could ever satisfy
        it, so a rotation can never hand a constrained lane's lease to
        an alias its template forbids.
        """

        key = (project_key, lane_role)
        existing = self._leases.get(key)
        if existing is None or existing.profile_alias != exclude_alias:
            raise ValueError("project lane does not hold the excluded profile lease")
        reserved_reservation = self._replacement_reservations.get(key)
        if reserved_reservation is not None:
            return reserved_reservation
        if profile_constraint is not None and not any(
            fnmatch.fnmatchcase(profile.alias, profile_constraint)
            for profile in self._registry.all_profiles
            if profile.alias != exclude_alias
        ):
            raise ProfileConstraintRefused("profile_constraint_unsatisfied")
        now = self._now()
        reserved = self._reserved_aliases()
        self._last_refusal = None
        refusals: list[str] = []
        replacement_alias = None
        for profile in self._candidates(project_key, lane_role, refusals):
            if profile_constraint is not None and not fnmatch.fnmatchcase(
                profile.alias, profile_constraint
            ):
                continue
            state = self._states[profile.alias]
            cooling_down = (
                state.cooldown_until is not None and state.cooldown_until > now
            )
            if (
                profile.alias != exclude_alias
                and state.eligible
                and not cooling_down
                and state.active_project_count == 0
            ):
                if profile.alias in reserved:
                    refusals.append(
                        f"{profile.alias}: reserved by a live failed-launch reseat"
                    )
                    continue
                refusal = self._capacity_refusal(profile.alias, now)
                if refusal is not None:
                    refusals.append(refusal)
                    continue
                replacement_alias = profile.alias
                break
        if replacement_alias is None:
            if refusals:
                self._last_refusal = "; ".join(refusals)
            return None

        self._states[replacement_alias].active_project_count += 1
        replacement = ProfileLease(project_key, replacement_alias, now, lane_role)
        self._replacement_reservations[key] = replacement
        return replacement

    def eligible_replacements(
        self,
        project_key: str,
        exclude_alias: str,
        *,
        lane_role: str = _DEVELOPMENT_LANE,
        own_reservations: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        """Read-only survey of every alias ``reserve_replacement`` would
        accept right now.

        ``own_reservations`` names aliases the CALLER itself holds a live
        failed-launch reseat reservation for: a reseat re-proving its own
        recorded replacement on retry or at transfer must not be refused by
        its own row (it separately proves no OTHER live reseat names it);
        every other reserved alias is still excluded.

        INFRA-302: lets a caller (the reseat transition) weigh
        candidates before committing to a reservation. Mutates nothing
        -- no reservation, no ``active_project_count`` change, no
        ``last_refusal``-affecting side effect beyond ``last_refusal``
        itself -- so a following ``reserve_replacement`` or another
        project's ``acquire`` still sees every alias exactly as before
        this call. Unlike ``reserve_replacement``, this does NOT
        require that ``(project_key, lane_role)`` currently hold
        ``exclude_alias``; the caller proves that separately.
        ``project_key``/``lane_role`` are accepted for call-site
        symmetry with ``reserve_replacement`` -- the occupancy state
        they would otherwise key into is already global per alias.

        Candidates are alias != ``exclude_alias``, ``state.eligible``,
        not cooling down, ``active_project_count == 0``, and admitted
        by ``_capacity_refusal``. Refusals for every candidate that
        reached (and failed) the capacity check are joined onto
        ``last_refusal`` exactly as ``reserve_replacement`` reports
        them, or reset to None when none were refused. Registry order
        is preserved.

        INFRA-302 P2 (Sol correction f43f4cad): with a
        :class:`ReservationPort` wired, an alias reserved by another
        LIVE failed-launch reseat is likewise excluded before the
        capacity check, with its own refusal text joined in.
        """

        now = self._now()
        reserved = self._reserved_aliases()
        self._last_refusal = None
        refusals: list[str] = []
        eligible: list[str] = []
        for profile in self._candidates(project_key, lane_role, refusals):
            state = self._states[profile.alias]
            cooling_down = (
                state.cooldown_until is not None and state.cooldown_until > now
            )
            if (
                profile.alias != exclude_alias
                and state.eligible
                and not cooling_down
                and state.active_project_count == 0
            ):
                if profile.alias in reserved and profile.alias not in own_reservations:
                    refusals.append(
                        f"{profile.alias}: reserved by a live failed-launch reseat"
                    )
                    continue
                refusal = self._capacity_refusal(profile.alias, now)
                if refusal is not None:
                    refusals.append(refusal)
                    continue
                eligible.append(profile.alias)
        if refusals:
            self._last_refusal = "; ".join(refusals)
        return tuple(eligible)

    def durable_cap_refusal(
        self, alias: str, now: datetime | None = None
    ) -> str | None:
        """Public wrapper for :meth:`_durable_cap_refusal`.

        INFRA-302: exposes the narrower "durably capped" check so
        other code -- e.g. the reseat transition proving its CURRENT
        profile is durably fable-capped before it hands off -- can call
        it without reaching into the private helper. ``now`` defaults
        to the pool's own clock.
        """

        return self._durable_cap_refusal(alias, now if now is not None else self._now())

    def _linked_aliases(self, alias: str) -> frozenset[str]:
        """INFRA-370: every OTHER alias an ``AccountSwitch`` proved
        shares ``alias``'s real underlying account, when the wired
        capacity-evidence port exposes ``linked_aliases`` (duck-typed --
        the base ``CapacityEvidencePort`` Protocol declares only
        ``latest``, so every pre-INFRA-370 construction site is
        unaffected). Empty with no port wired, no link, or a port that
        predates this method."""

        return linked_aliases_of(self._capacity_evidence, alias)

    def _durable_cap_refusal(self, alias: str, now: datetime) -> str | None:
        """A capped LINKED alias (INFRA-370: aliases an ``AccountSwitch``
        proved share one underlying real account) durably caps ``alias``
        too -- checked after ``alias``'s own evidence so an alias's own
        cap is always reported in its own terms first."""

        own = self._own_durable_cap_refusal(alias, now)
        if own is not None:
            return own
        for linked in self._linked_aliases(alias):
            refusal = self._own_durable_cap_refusal(linked, now)
            if refusal is not None:
                return refusal
        return None

    def _own_durable_cap_refusal(self, alias: str, now: datetime) -> str | None:
        """Refuse ONLY a live durable fable cap -- the narrower legacy rule.

        INFRA-205 argued this narrower bar (vs. :meth:`_capacity_refusal`,
        which additionally refuses missing and stale evidence) was right
        for first seating: a profile with no recent observation is
        eligible-to-probe, not known-bad, so refusing it would make an
        un-observed pool unseatable rather than merely cap-aware.

        INFRA-302 (reopened, operator correction 2026-09-13) supersedes
        that rationale for first seating: live incident INFRA-323 seated
        a brand-new Builder on max-a before its capacity was proven, and
        the account was capped for a week. The operator's durable
        instruction is "before first seat launch, require fresh
        real-inference capacity for the selected alias" -- a profile
        with no fresh evidence is NOT seatable for a first launch; it
        must be probed first (``provider-probe --fable-capacity``
        records the observation). :meth:`acquire` now applies the
        strict :meth:`_capacity_refusal` instead of this method.

        This method stays in place -- public via
        :meth:`durable_cap_refusal` -- for callers that need exactly
        "is this alias durably capped right now" (not the full
        freshness bar): a profile whose newest fable observation says
        ``capped`` and whose horizon has NOT passed (or which carries
        no horizon at all, clearable only by a newer attestation) is
        never treated as durably capped-clear, however healthy its
        authentication looks. A passed ``resets_at`` means the budget
        cycled -- unknown again, not known-bad.

        INFRA-382 (lead decision D2, critique of 75c6fe15): a live
        native session cap is deliberately NOT reported here, although
        :func:`capacity_admission_refusal` does refuse one. The two
        predicates answer different questions and this one is a
        PERMISSION GATE, not a description:
        ``failed_launch_reseat`` (``:1043``) refuses a reseat unless
        this method reports the incumbent capped, so counting a session
        cap as "durable" would ADMIT a full lead replacement --
        retiring the incumbent, staging a new seat, transferring the
        worktree lease -- for an outage that clears on its own within
        at most five hours, and as little as one. A lead replacement is
        the wrong action at that horizon; waiting is the right one.
        "Durable" therefore keeps meaning "will not clear on its own
        within the decision's horizon".

        The session cap stays in :func:`capacity_admission_refusal`
        (``acquire``/``reserve_replacement``/switch destination), where
        it belongs: a session-capped alias genuinely cannot serve a
        switch right now, and that decision is re-taken every tick at
        no cost.
        """

        if self._capacity_evidence is None:
            return None
        model = self._capacity_model(alias)
        observation = self._capacity_evidence.latest(alias, model)
        if observation is None or observation.state != "capped":
            return None
        if observation.limit_kind == "monthly_spend":
            return (
                f"{alias}: monthly-spend capped; operator/account action "
                "required; only a newer authoritative provider observation "
                "clears it"
            )
        if observation.resets_at is None:
            return (
                f"{alias}: {model}-capped with no reset horizon; only a "
                "newer capacity observation (operator attestation) clears it"
            )
        if observation.resets_at > now:
            return f"{alias}: {model}-capped until {observation.resets_at.isoformat()}"
        return None

    def _capacity_model(self, alias: str) -> str:
        """The capacity dimension ``alias`` is admitted on: the weekly
        ``fable`` budget for a Claude slot, the ``codex`` rate-limit
        window (``codex_accounts.CODEX_CAPACITY_MODEL``) for a Codex slot."""

        return capacity_model_for_provider(self._registry.get(alias).provider)

    def _capacity_refusal(self, alias: str, now: datetime) -> str | None:
        """Fail closed unless current capacity evidence (on the slot's
        provider's dimension) admits ``alias`` AND every alias the
        durable INFRA-370 alias->account link groups with it. This is
        exactly :func:`capacity_admission_refusal` -- the ONE predicate
        ``account_switch.AccountSwitch`` applies too -- rendered as the
        ``last_refusal`` text."""

        refusal = capacity_admission_refusal(
            alias,
            now,
            evidence=self._capacity_evidence,
            model=self._capacity_model(alias),
        )
        return None if refusal is None else refusal.text

    def eligible_switch_destinations(
        self, source_alias: str, *, now: datetime | None = None
    ) -> tuple[str, ...]:
        """INFRA-370: every OTHER configured alias this pool's own
        capacity evidence considers switchable to right now -- read-
        only, consults no lease state.

        A candidate is excluded when: it IS ``source_alias``; it is
        already :meth:`_linked_aliases` of ``source_alias`` (an
        ``AccountSwitch`` already proved it the SAME real underlying
        account -- switching onto it would be ``same_account`` all
        over again); or the SAME strict :meth:`_capacity_refusal`
        :meth:`acquire` applies (missing, stale, or capped fable-
        capacity evidence, own or linked) refuses it. Order follows
        ``registry.profiles``'s stable scheduling order, so callers
        that try candidates in order get a deterministic sequence.
        """

        when = now if now is not None else self._now()
        excluded = self._linked_aliases(source_alias) | {source_alias}
        eligible: list[str] = []
        for profile in self._registry.profiles:
            if profile.alias in excluded:
                continue
            if self._capacity_refusal(profile.alias, when) is not None:
                continue
            eligible.append(profile.alias)
        return tuple(eligible)

    def reserve_context_only(
        self, project_key: str, *, lane_role: str = _DEVELOPMENT_LANE
    ) -> ProfileLease:
        """Permit a context-only (session-only) rotation on the same profile.

        Retaining the incumbent consumes no other profile's occupancy and
        needs no fresh capacity evidence: the seat is already paid for,
        only the session's context is being renewed.
        """

        existing = self._leases.get((project_key, lane_role))
        if existing is None:
            raise ValueError("project lane holds no profile lease to retain")
        return existing

    def cancel_replacement(
        self, project_key: str, *, lane_role: str = _DEVELOPMENT_LANE
    ) -> None:
        """Release an uncommitted replacement reservation."""

        reserved = self._replacement_reservations.pop((project_key, lane_role), None)
        if reserved is not None:
            self._states[reserved.profile_alias].active_project_count -= 1

    def commit_rotation(
        self,
        project_key: str,
        exclude_alias: str,
        *,
        lane_role: str = _DEVELOPMENT_LANE,
    ) -> ProfileLease:
        """Transfer affinity to the acknowledged reserved replacement."""

        key = (project_key, lane_role)
        existing = self._leases.get(key)
        reserved = self._replacement_reservations.get(key)
        if existing is None or existing.profile_alias != exclude_alias:
            raise ValueError("project lane does not hold the excluded profile lease")
        if reserved is None:
            raise ValueError("project lane has no replacement reservation")
        self._states[exclude_alias].active_project_count -= 1
        self._leases[key] = reserved
        del self._replacement_reservations[key]
        return reserved

    def rotate(
        self,
        project_key: str,
        exclude_alias: str,
        *,
        lane_role: str = _DEVELOPMENT_LANE,
    ) -> ProfileLease | None:
        """Reserve and immediately commit a replacement lease."""

        replacement = self.reserve_replacement(
            project_key, exclude_alias, lane_role=lane_role
        )
        if replacement is None:
            return None
        return self.commit_rotation(project_key, exclude_alias, lane_role=lane_role)

    def set_cooldown(self, alias: str, cooldown_until: datetime | None) -> None:
        """Prevent new leases on a capped profile until the supplied time."""

        self._registry.get(alias)
        self._states[alias].cooldown_until = cooldown_until

    def record_health(self, health: ProfileHealth) -> None:
        """Update scheduling eligibility from a redacted probe result."""

        self._registry.get(health.profile_alias)
        state = self._states[health.profile_alias]
        state.eligible = health.eligible
        state.cooldown_until = health.cooldown_until

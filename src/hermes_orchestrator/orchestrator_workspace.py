"""Recoverable console+coordinator Orchestrator workspace lifecycle.

INFRA-191 W3 (Hermes directive channel.blocked 2833d6d0, Sol packets
575fe76c and a6bc7ca2): the Orchestrator becomes one real cmux
workspace with two panes side by side.

INFRA-209: the layout direction is horizontal, so "upper" is the
first layout child — the LEFT pane — and "lower" is the second layout
child — the RIGHT Hermes chat pane. The ``LOWER_ROLE``/``CONSOLE_ROLE``
identifiers and every durable binding/evidence key built on the
former "upper" vocabulary (``upper_surface_uuid``, ``state.upper``,
etc.) are kept unchanged as durable vocabulary across renames — only
what "upper" describes has moved (INFRA-209: stacked -> side by side;
INFRA-341: terminal dashboard -> browser console).

INFRA-341: the LEFT pane is no longer a terminal running
``hermes-orchestrator dashboard``. It is a cmux BROWSER surface
showing the operations console at its loopback URL
(:func:`default_console_url`). ``CONSOLE_ROLE`` replaces the retired
``UPPER_ROLE`` ("dashboard"): its "role proof" is surface existence —
a browser surface in the workspace whose URL origin equals the
configured console origin — never process lineage (a browser has no
meaningful process tree of its own). Recovery understands three
shapes for the bound surface: present and proven (nothing to do), the
old two-terminal layout (a legacy terminal is migrated to the browser
console once, closing it only when it is a bare shell or the retired
dashboard lineage), or genuinely missing (an operator closed the pane
— reopened in place). Extra unrelated/operator panes in the workspace
are tolerated; the strict "exactly two surfaces" invariant is dropped.

Ownership topology (Sol K1, explicit): production has exactly one
effective supervisor of the durable state — the single lock-holding
``hermes-orchestrator daemon`` process (launchd), which is never
inside a pane. It composes the one
:class:`OrchestratorWorkspaceOwner` and drives this lifecycle from
startup and its bounded maintenance slot. The right (lower) pane runs
the installed Nous Hermes classic durable session (``hermes chat
--continue <name> --create-if-missing``: the same named session is
reattached on every recovery, never duplicated).

Durable recovery identity needs no schema change: the workspace and
its bound console surface are journaled through the existing
``cmux_surface_bindings`` orchestrator role (INFRA-185 migration 0025)
— :meth:`CmuxSurfaceBindings.bind_orchestrator` /
:meth:`~CmuxSurfaceBindings.replace` / :meth:`~CmuxSurfaceBindings.
rebind_surface` — and the workspace title carries an exact-token
marker (the established ``[hermes:...]`` idiom) so a crash between the
external create and the durable bind still leaves the orphan
correlatable and closeable (or, INFRA-341, recoverable in place — see
:meth:`OrchestratorWorkspaceLifecycle._recover_unbound_marker_workspace`).
The lower (Hermes) surface is never stored durably: it is found among
the workspace's remaining surfaces by lineage proof.

``ensure`` is idempotent: a live workspace with both roles proven is
adopted unchanged; a dead coordinator process is respawned into the
exact same surface (no duplication); a missing/legacy console surface
is restored/migrated in place; a dead or genuinely unrecoverable
workspace is closed and rebuilt under the binding's successor
generation.

Role proof (Sol K2) for the LOWER (hermes) role combines two typed
observations and no screen content: the exact expected command
lineage must be observed running via local process argv (``ps``),
which carries the full command line through legitimate wrappers —
``…/hermes-agent/venv/bin/python …/hermes-agent/hermes chat
--continue <session> --create-if-missing``. A bare interpreter name
proves nothing; a wrong session name fails the role and fails closed.
INFRA-216 W1: a live durable Hermes session legitimately launches its
own tool children (the reproduced defect: a chat-launched ``uv run
hermes-orchestrator dashboard``), which a name-only shape check cannot
distinguish from an occupied pane, so the exact live lineage on the
surface's own correlated tree is sufficient by itself; absent lineage,
and a failed or ambiguous correlation, still fail closed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shlex
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from hermes_orchestrator import command_names
from hermes_orchestrator.attribution_source import (
    ORDINARY_EXPERIMENT_ID,
    ORDINARY_VARIANT_ID,
)
from hermes_orchestrator.cmux import (
    AUTO_COMPACT_WINDOW_ENV,
    SKIP_PERMISSIONS_FLAG,
    CmuxError,
    CmuxSurfaceKind,
    CmuxSurfaceProcesses,
    CmuxSurfaceRef,
    ConsoleUrlRefused,
    RespawnCommandRefused,
    auto_compact_window_token,
    validate_console_url,
    validate_respawn_command,
)
from hermes_orchestrator.cmux_surfaces import (
    CmuxBinding,
    CmuxBindingConflict,
    CmuxSurfaceBindings,
)
from hermes_orchestrator.coordinator_restart import (
    CoordinatorRestartRequests,
    RestartRequest,
)
from hermes_orchestrator.launch_packages import LaunchPackage
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts

#: The only geometry this lifecycle creates: two normal panes side by
#: side — the operations console (a browser surface) on the left,
#: Hermes on the right.
STACK_DIRECTION = "horizontal"

#: INFRA-341: the former UPPER_ROLE ("dashboard", a terminal running
#: ``hermes-orchestrator dashboard``) is retired. The left pane is now
#: a cmux BROWSER surface showing the operations console at its
#: loopback URL; its "role proof" is surface existence at the right
#: origin, never process lineage (a browser has no meaningful process
#: tree of its own).
CONSOLE_ROLE = "console"
LOWER_ROLE = "hermes"

#: The console's own default loopback port when no more specific
#: configuration exists (mirrors ``deploy/lifecycle.py``'s
#: ``_CANONICAL_CONSOLE_PORT``, kept as an independent constant here so
#: this module never imports slice C's deploy package).
DEFAULT_CONSOLE_PORT = 8787


def default_console_url(*, port: int = DEFAULT_CONSOLE_PORT) -> str:
    """The canonical loopback console URL a lifecycle points its
    console browser surface at, absent any more specific
    configuration: ``http://127.0.0.1:<port>/``."""

    return f"http://127.0.0.1:{port}/"


def _url_origin(url: str | None) -> str | None:
    """``scheme://host:port`` for ``url``, or ``None`` when it cannot
    be parsed. Never compares paths: the console's own login flow
    redirects to ``/login``, so only the origin identifies it."""

    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    port = parts.port
    return f"{parts.scheme}://{parts.hostname}:{port}" if port else None

#: Pane marker (Sol K1 repurposed the former seated-adopt marker):
#: every workspace this lifecycle creates stamps this environment
#: variable on both panes. No daemon behavior branches on it any more
#: — the supervising daemon is never inside a pane — it survives as a
#: fail-closed operator-error guard: a lifecycle told it is running
#: inside a marked pane refuses every operation outright, because the
#: only process that may own this lifecycle is the outside daemon.
#: INFRA-394 stage 3: the marker is WRITTEN under both spellings
#: (:data:`SEAT_ENV_NAMES`) and READ under either
#: (``command_names.env(SEAT_ENV_SUFFIX)``), so a pane created before
#: this stage and one created after are both recognized as marked. The
#: Hermes spelling stays the canonical one for the marker a pane that is
#: already running carries.
SEAT_ENV_SUFFIX = "ORCH_SEAT"
SEAT_ENV = f"{command_names.LEGACY_ENV_PREFIX}{SEAT_ENV_SUFFIX}"
SEAT_ENV_NAMES = command_names.env_names(SEAT_ENV_SUFFIX)

#: Version tag of the live-smoke evidence document schema.
EVIDENCE_SCHEMA = "infra-191-live-smoke/v1"

# One bounded name serves as workspace marker token and Hermes session
# name: no whitespace, quotes, or metacharacters, so it is inert in a
# workspace title, a marker search, and a pane command line.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Paths embedded in the supervisor pane command may hold nothing a
# shell or argv parser could reinterpret (same rule as the classic
# channel-config path in cmux_surfaces.py).
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")

# Bounded-token grammar for a bound role package's model/provider
# values, once they ride the hermes pane's own argv -- identical shape
# to ``launch_packages.MODEL_PATTERN`` (a bare CLI argument: no
# spaces, quotes, or shell/argv metacharacters, and -- since it must
# start with an alnum -- never option-like). Re-validated HERE,
# independent of the materializer's own check, the same defense-in-
# depth pattern ``cmux_surfaces.classic_resume_command`` uses for a
# classic seat's model.
_MODEL_OR_PROVIDER_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Bounded-token grammar for one skill name: the same shape, plus ':'
# since every skill in this deployment is namespaced (e.g.
# "superpowers:testing") -- still starts with an alnum (never
# option-like) and carries nothing a shell or argv parser could
# reinterpret.
_SKILL_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# Processes that may appear in any pane's typed tree without carrying
# role identity: login shells, and the sleep helpers both launchers
# park. Everything else must belong to the pane's expected launch
# identity or the pane is not that role.
_WRAPPER_NAMES = frozenset(
    {"zsh", "bash", "sh", "fish", "tcsh", "login", "sleep"}
)


# INFRA-215 Slice A: the PRODUCTION provider-session acknowledgement window.
# The Hermes agent writes its durable session row shortly after the pane
# command is typed; the two production compositions (runtime.open_runtime and
# the orchestrator-workspace command) pass these explicitly so the lifecycle
# re-asks the provider store this many times, this far apart, before
# concluding "not acknowledged". The lifecycle's own defaults stay immediate.
ACKNOWLEDGE_ATTEMPTS = 10
ACKNOWLEDGE_DELAY_SECONDS = 2.0

class WorkspaceRefused(RuntimeError):
    """The lifecycle refused an invalid or unsafe composition.

    ``reason`` (INFRA-215 integration fix): an optional, stable
    machine-readable identifier for the refusal cause --
    ``resolve_orchestrator_package``'s conflict/unbound/materializer
    failures set it -- so a caller such as the ``orchestrator-workspace``
    CLI boundary can surface the same specific error code it always
    has, without parsing this exception's free-text message. ``None``
    (the default) preserves every existing raise site's behavior
    exactly -- only ``str(error)`` (the message) is required there.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def hermes_pane_command(
    session_name: str, *, package: LaunchPackage | None = None
) -> str:
    """The exact lower-pane command: the installed Nous Hermes classic
    durable session, optionally extended with a bound role package's
    model, provider, ordered skills, and instructions.

    ``hermes chat --continue <name> --create-if-missing`` (verified
    against the installed Hermes Agent CLI) reattaches the named
    durable session, creating it exactly once if it does not exist yet
    — so every recovery reaches the same session and duplication is
    structurally impossible. The name is grammar-bound; nothing else
    can ride the command line. ``package=None`` composes exactly that
    command, byte-identical to every legacy/unmanaged orchestrator
    seat.

    A bound ``package`` (INFRA-215, role-packages plan Task 3/4 —
    orchestrator launch consumption) extends it, in this fixed order:
    ``--model <package.model>``; ``--provider <package.provider>`` if
    the package/binding declares one, else omitted entirely (the
    legacy default for every role -- a ``hermes``-runtime role binding
    is the only one whose input schema accepts an explicit ``provider``
    at all, see ``role_bindings.RoleBinding.provider``);
    one repeated ``--skills <name>`` per bound skill, required skills
    first then optional, in their exact bound order (the installed
    ``hermes``/``hermes chat`` CLI's own ``-s/--skills`` documents
    accepting a repeated flag exactly this way); and finally
    ``--in <dir>``, where ``dir`` is the package's own materialized
    directory (``agents_path.parent``) — the hermes CLI's documented,
    supported instructions mechanism. Verified against the installed
    Hermes Agent CLI: neither ``hermes chat --help`` nor
    ``hermes --help`` has a system-prompt/instructions flag;
    ``--ignore-rules``'s own help text documents that an ``AGENTS.md``
    in the session's working directory is auto-injected otherwise, and
    ``--in DIR`` changes into ``DIR`` before the session starts or
    resumes — so pointing it at the package's own materialized
    directory (which carries the rendered instructions/goal/skills
    document under exactly that filename —
    :class:`~hermes_orchestrator.launch_packages.LaunchPackageMaterializer`
    only ever writes an ``AGENTS.md`` there for a "hermes" runtime
    package) reaches the provider without a second launcher or any
    caller-supplied path.

    Every value is re-validated here against the same bounded-token
    grammar the materializer itself already checked the model against
    — defense in depth, independent of that check — and only a
    "hermes" runtime package may extend this command at all (this
    launch boundary's own defense-in-depth refusal, independent of the
    materializer's own ``unsupported_runtime_adapter`` check). A value
    that is option-like or carries a shell/argv metacharacter refuses
    the whole composition before any command exists.
    """

    if _NAME.fullmatch(session_name) is None:
        raise WorkspaceRefused(
            "a Hermes session name must be one bounded token"
        )
    base = f"hermes chat --continue {session_name} --create-if-missing"
    if package is None:
        return base
    if package.runtime != "hermes":
        raise WorkspaceRefused(
            "only a hermes-runtime role package may extend the hermes "
            "pane command"
        )
    if _MODEL_OR_PROVIDER_TOKEN.fullmatch(package.model) is None:
        raise WorkspaceRefused(
            "a bound package's model must be one bounded token"
        )
    tokens = [base, "--model", package.model]
    if package.provider is not None:
        if _MODEL_OR_PROVIDER_TOKEN.fullmatch(package.provider) is None:
            raise WorkspaceRefused(
                "a bound package's provider must be one bounded token"
            )
        tokens += ["--provider", package.provider]
    for skill in (*package.required_skills, *package.optional_skills):
        if _SKILL_TOKEN.fullmatch(skill) is None:
            raise WorkspaceRefused(
                "a bound package's skill name must be one bounded token"
            )
        tokens += ["--skills", skill]
    if package.agents_path is None:
        raise WorkspaceRefused(
            "a hermes-runtime role package must materialize its "
            "AGENTS.md instructions document"
        )
    directory = str(package.agents_path.parent)
    if _SAFE_PATH.fullmatch(directory) is None:
        raise WorkspaceRefused(
            "a bound package's materialized directory must be an "
            "absolute metacharacter-free path"
        )
    tokens += ["--in", directory]
    return " ".join(tokens)


@dataclass(frozen=True, slots=True)
class ComposedPaneCommand:
    """A pane-command composer's complete output: the exact shell text
    typed into the lower pane, plus any environment this runtime's
    command needs layered onto the pane's own base environment (e.g.
    ``CLAUDE_CONFIG_DIR`` for a claude-code Coordinator -- an ordinary
    hermes pane needs none, so ``env`` defaults empty).

    ``env`` is layered UNDER the caller's own required overrides (see
    ``SEAT_ENV`` in ``_create``) -- a composer's env can never mask the
    pane-ownership marker.
    """

    command: str
    env: Mapping[str, str] = field(default_factory=dict)


#: INFRA-393 "Coordinator on the claude-code runtime": the claude-code
#: pane's own ``--name`` grammar -- verified against the installed
#: Claude Code CLI, the same bounded-token shape every other durable
#: identity in this module rides (``_NAME``/``_MODEL_OR_PROVIDER_TOKEN``).
_CLAUDE_NAME_PATTERN = _NAME

#: INFRA-395 (critique C2): the positional first message a claude-code
#: Coordinator pane's launch requires -- a Claude Code session only acts
#: on a first message, and this seat's own prompt
#: (``prompts/claude-coordinator.md``) documents the "standing loop"
#: this kicks off. A fixed, reviewed constant (never free text riding a
#: config file into a launched pane's argv), and deliberately free of
#: quotes, apostrophes and every shell metacharacter: ``ps`` prints a
#: process's argv RAW (no quoting), so a kickoff carrying an apostrophe
#: would make the observed line untokenizable for any shlex-based
#: reader. :data:`_KICKOFF_PATTERN` enforces that for every kickoff a
#: caller could pass.
DEFAULT_COORDINATOR_KICKOFF = (
    "Begin your standing loop: read pending operator decisions, "
    "instructions, and wakes through the launcher read commands, "
    "then act through hermes-command intents exactly as your system "
    "prompt describes."
)

#: The kickoff grammar: one bounded printable line of words and plain
#: punctuation. It starts with an alphanumeric (never option-like) and
#: admits no quote, apostrophe, backslash, or shell metacharacter.
_KICKOFF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,:_/-]{0,511}$")

#: INFRA-571: the claude-code Coordinator's handoff file, relative to the
#: harness state directory. It is the seat's progress log: the Coordinator
#: rewrites it at every boundary, and every launch this lifecycle composes
#: names it in the kickoff, so a relaunched session resumes from it. It
#: sits beside the dated ``handoffs/coordinator-*.md`` files the
#: Coordinator already writes.
COORDINATOR_PROGRESS_LOG = Path("handoffs") / "coordinator.md"

def coordinator_kickoff(progress_log: Path) -> str:
    """The claude-code Coordinator's first message: the reviewed
    :data:`DEFAULT_COORDINATOR_KICKOFF` plus the exact progress-log path
    to resume from (INFRA-571). A state directory whose path does not
    fit the kickoff grammar (a quote, ``~``, ``+``...) falls back to the
    bare reviewed constant rather than making the seat unlaunchable
    (``coordinator_kickoff_invalid``); the command card still names
    ``handoffs/coordinator.md`` under the state directory."""

    kickoff = (
        f"{DEFAULT_COORDINATOR_KICKOFF} First read your progress log "
        f"{progress_log} if it exists and resume from it."
    )
    if _KICKOFF_PATTERN.fullmatch(kickoff) is None:
        return DEFAULT_COORDINATOR_KICKOFF
    return kickoff

#: The flag this build of Claude Code reads an appended system prompt
#: FROM A FILE through (``claude --help``; the classic implementer seat
#: already launches with it -- ``cmux_surfaces.classic_resume_command``
#: and ``claude.py``). The Coordinator's prompt is ~20k characters over
#: ~400 lines, which no single bounded printable pane command could
#: carry inline (critique C1).
APPEND_SYSTEM_PROMPT_FILE_FLAG = "--append-system-prompt-file"


def _validated_pane_command(command: str) -> str:
    """``command`` exactly as composed, once the port's OWN validator
    accepts it (critique C1).

    ``CmuxCliAdapter.create_console_workspace`` and ``respawn_surface``
    both run :func:`~hermes_orchestrator.cmux.validate_respawn_command`
    and raise ``RespawnCommandRefused`` -- a ``ValueError``, which no
    lifecycle owner catches. Running the SAME validator here, at
    composition time, turns that late untyped failure into a typed
    :class:`WorkspaceRefused` raised before any workspace is closed,
    created, or respawned. It never alters the command: a command the
    port would accept is returned byte for byte.
    """

    try:
        return validate_respawn_command(command, what="a pane command")
    except RespawnCommandRefused as error:
        raise WorkspaceRefused(
            f"the composed Coordinator pane command is not launchable: "
            f"{error} ({len(command)} characters)",
            reason="pane_command_refused",
        ) from error


def claude_coordinator_pane_command(
    package: LaunchPackage,
    session_name: str,
    kickoff: str,
    *,
    config_dir: Path,
    require_materialized: bool = True,
    auto_compact_window: int | None = None,
) -> ComposedPaneCommand:
    """The exact lower-pane command for a claude-code-runtime
    Coordinator seat::

        claude --name <session> --model <model> \
            --append-system-prompt-file <instructions.md> \
            [--dangerously-skip-permissions] <kickoff>

    ``auto_compact_window`` (INFRA-553 Token S1) is the ONLY optional
    ceiling this composer carries, and it never touches the command
    text: like ``config_dir``, it is layered into the returned
    :class:`ComposedPaneCommand`'s ``env`` as
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, the exact env var
    ``cmux.auto_compact_window_token`` already validates for every
    ``CmuxLeadSeater``-managed seat (INFRA-436) -- so a Coordinator
    seat's context ceiling rides the SAME grammar and the SAME process-
    start-only semantics a Builder lead's already does. ``None`` (the
    default) composes no such key at all -- byte-identical to every
    call site that predates this parameter; a value outside the shared
    grammar (not a bare 1-7 digit positive decimal) composes none
    either, exactly as :func:`~hermes_orchestrator.cmux.
    auto_compact_window_token` defines for the Builder path.

    * ``--name <session>`` comes FIRST, before any other argument, so
      the role proof (:func:`argv_matches_expectation`, mode
      ``contains_pair``) finds the bounded identity pair ahead of every
      free-text token.
    * The role package's materialized system prompt travels BY PATH
      (:data:`APPEND_SYSTEM_PROMPT_FILE_FLAG`), never inline: the path
      is the materializer's own content-addressed
      ``<state_dir>/packages/<hash>/instructions.md`` and is checked
      against the same safe-path grammar every other embedded path in
      this module rides (``_SAFE_PATH``). The prompt text is therefore
      never in argv at all.
    * ``--dangerously-skip-permissions`` appears ONLY when the FROZEN
      package says so (``package.unattended``, the topology template's
      explicit opt-in captured in the generation's content hash --
      critique I5): an ``unattended`` edit can never change the flags
      of an already-bound generation.
    * ``kickoff`` is the required positional first message
      (:data:`DEFAULT_COORDINATOR_KICKOFF`), bound to
      :data:`_KICKOFF_PATTERN`.

    ``config_dir`` is the resolved ``CLAUDE_CONFIG_DIR`` of the
    package's frozen ``profile`` alias; it is returned as environment
    rather than embedded in the command text, so it is never subject to
    the pane's own shell quoting at all.

    ``require_materialized=False`` is the adoption PREFLIGHT form: the
    successor's package has deliberately not been bound or materialized
    yet, so the instructions file legitimately does not exist -- every
    other check, and the port's own validator, still run on the exact
    command that WOULD be launched. The launch form (the default)
    additionally requires the file to exist and be non-empty.

    Every token is grammar-bound (no token can carry whitespace, a
    quote, or a shell metacharacter) AND ``shlex.quote``d, and the
    finished line passes the port's own
    ``validate_respawn_command`` here (critique C1) -- a refusal is a
    typed :class:`WorkspaceRefused` with no command composed.
    """

    if package.runtime != "claude-code":
        raise WorkspaceRefused(
            "only a claude-code-runtime role package may compose the "
            "Coordinator pane command"
        )
    if _CLAUDE_NAME_PATTERN.fullmatch(session_name) is None:
        raise WorkspaceRefused(
            "a Coordinator pane's --name must be one bounded token"
        )
    if _MODEL_OR_PROVIDER_TOKEN.fullmatch(package.model) is None:
        raise WorkspaceRefused(
            "a bound package's model must be one bounded token"
        )
    config_dir_text = str(config_dir)
    if _SAFE_PATH.fullmatch(config_dir_text) is None:
        raise WorkspaceRefused(
            "a resolved profile CLAUDE_CONFIG_DIR must be an absolute "
            "metacharacter-free path",
            reason="coordinator_profile_unresolved",
        )
    instructions_text = str(package.instructions_path)
    if _SAFE_PATH.fullmatch(instructions_text) is None:
        raise WorkspaceRefused(
            "a bound package's materialized instructions path must be "
            "an absolute metacharacter-free path",
            reason="materialized_package_unsafe_path",
        )
    if require_materialized:
        try:
            size = package.instructions_path.stat().st_size
        except OSError as error:
            raise WorkspaceRefused(
                f"materialized Coordinator package instructions "
                f"unreadable: {error}",
                reason="materialized_package_unreadable",
            ) from error
        if size == 0:
            raise WorkspaceRefused(
                "a Coordinator role package's materialized system "
                "prompt must be non-empty",
                reason="materialized_package_unreadable",
            )
    if not isinstance(kickoff, str) or _KICKOFF_PATTERN.fullmatch(kickoff) is None:
        raise WorkspaceRefused(
            "a Coordinator pane requires a kickoff message that is one "
            "bounded line free of quotes and shell metacharacters (a "
            "Claude Code session only acts on a first message)",
            reason="coordinator_kickoff_invalid",
        )

    argv: list[str] = ["claude", "--name", session_name]
    argv += ["--model", package.model]
    argv += [APPEND_SYSTEM_PROMPT_FILE_FLAG, instructions_text]
    if package.unattended is True:
        argv.append(SKIP_PERMISSIONS_FLAG)
    argv.append(kickoff)
    command = _validated_pane_command(
        " ".join(shlex.quote(token) for token in argv)
    )
    env = {"CLAUDE_CONFIG_DIR": config_dir_text}
    # INFRA-553 Token S1: layered in exactly like ``CLAUDE_CONFIG_DIR``
    # above -- never in argv, so it is not subject to the pane's own
    # shell quoting, and composes no key at all when the caller passes
    # nothing (or a value outside the shared grammar), which is why the
    # single-env-key assertion in
    # ``test_claude_coordinator_pane_command_exact_composition`` still
    # holds for every existing call site.
    ceiling_token = auto_compact_window_token(auto_compact_window)
    if ceiling_token is not None:
        _, _, ceiling_value = ceiling_token.partition("=")
        env[AUTO_COMPACT_WINDOW_ENV] = ceiling_value
    return ComposedPaneCommand(command=command, env=env)


#: Runtimes a pane command can be composed for, and the composer to
#: dispatch to -- keyed identically to ``runtime_adapters``'s own
#: registry (this module deliberately does not import it, to keep this
#: lifecycle's pane-composition layer decoupled from the role/capability
#: registry; the two are cross-checked by
#: ``tests/test_orchestrator_workspace.py``). ``codex`` is deliberately
#: absent: the Codex Merger is driven through the App-Server/desktop-
#: owner machinery, never this pane-command boundary, and the
#: orchestrator role is not enabled on ``codex`` at all.
_PANE_COMMAND_RUNTIMES = ("hermes", "claude-code")


def compose_pane_command(
    runtime: str,
    *,
    session_name: str,
    package: LaunchPackage | None,
    kickoff: str | None = None,
    profile_config_dir: Path | None = None,
    require_materialized: bool = True,
    auto_compact_window: int | None = None,
) -> ComposedPaneCommand:
    """Factor ``hermes_pane_command``/``claude_coordinator_pane_command``
    into ONE per-runtime composer selected here (INFRA-393
    "Coordinator on the claude-code runtime") -- every production and
    test call site composes a pane command through this single
    dispatch point rather than choosing a composer function itself, so
    adding a runtime is a data change here plus a topology edit, never
    a new call site.

    ``package=None`` is only ever valid for ``runtime="hermes"``
    (byte-identical legacy/unmanaged behavior, unchanged); every other
    registered runtime requires a resolved package (and, for
    claude-code, a resolved ``profile_config_dir`` too) and refuses
    typed with zero command composed otherwise. ``kickoff=None`` means
    :data:`DEFAULT_COORDINATOR_KICKOFF`.

    The hermes branch returns ``hermes_pane_command``'s text byte for
    byte; it is additionally passed through the port's own validator
    (:func:`_validated_pane_command`, which never alters a command) so
    an over-long hermes composition is ALSO a typed refusal here rather
    than an untyped ``ValueError`` at the port.

    A runtime this function does not recognize at all -- never
    registered here, regardless of what ``runtime_adapters`` says about
    it -- refuses typed (``unsupported_pane_runtime:<runtime>``) rather
    than silently falling back to the hermes composer.

    ``auto_compact_window`` (INFRA-553 Token S1) reaches only the
    claude-code branch -- an ordinary hermes pane has no such ceiling
    to carry, so the hermes branch ignores it exactly as it ignores
    every other claude-code-only parameter.
    """

    if runtime == "hermes":
        return ComposedPaneCommand(
            command=_validated_pane_command(
                hermes_pane_command(session_name, package=package)
            )
        )
    if runtime == "claude-code":
        if package is None:
            raise WorkspaceRefused(
                "a claude-code-runtime Coordinator seat requires a "
                "resolved role package",
                reason="orchestrator_package_unbound",
            )
        if profile_config_dir is None:
            raise WorkspaceRefused(
                "a claude-code-runtime Coordinator seat requires a "
                "resolved profile CLAUDE_CONFIG_DIR",
                reason="coordinator_profile_unresolved",
            )
        return claude_coordinator_pane_command(
            package,
            session_name,
            DEFAULT_COORDINATOR_KICKOFF if kickoff is None else kickoff,
            config_dir=profile_config_dir,
            require_materialized=require_materialized,
            auto_compact_window=auto_compact_window,
        )
    raise WorkspaceRefused(
        f"no pane-command composer registered for runtime {runtime!r}; "
        f"registered: {list(_PANE_COMMAND_RUNTIMES)!r}",
        reason=f"unsupported_pane_runtime:{runtime}",
    )


def state_namespace(state_dir: Path) -> str:
    """The stable ownership namespace for one canonical state directory.

    Sol packet 21a9edaf: ownership tokens were name-only, so an
    isolated-state smoke sharing the production cmux could discover
    and close the production workspace. The namespace is a short
    stable digest (12 hex of sha256) of the CANONICAL resolved state
    directory path: two different state directories can never produce
    the same ownership token for the same human label, and only the
    database that owns a state directory can address its workspaces.
    """

    canonical = str(state_dir.expanduser().resolve(strict=False))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


_NAMESPACE = re.compile(r"^[0-9a-f]{12}$")


def workspace_marker(name: str, *, namespace: str) -> str:
    """The exact ownership token correlating workspace to lifecycle.

    ``[hermes-orch:<namespace>:<name>]`` — the namespace binds the
    token to one canonical state directory, the name stays the
    cosmetic human label (the visible title carries both, separately:
    ``<title> <marker>``). ALL discovery, adoption, and orphan
    cleanup match only this full token; a marker-compatible workspace
    with a foreign or missing namespace is invisible to them.
    """

    if _NAME.fullmatch(name) is None:
        raise WorkspaceRefused(
            "an orchestrator workspace name must be one bounded token"
        )
    if _NAMESPACE.fullmatch(namespace) is None:
        raise WorkspaceRefused(
            "an ownership namespace must be 12 lowercase hex digits"
        )
    return f"[hermes-orch:{namespace}:{name}]"


def legacy_workspace_marker(name: str) -> str:
    """The retired unnamespaced token, recognized only for migration.

    A workspace carrying this token is adopted or cleaned up by
    NOBODY: the one exception is deterministic migration — when its
    workspace is the one bound in THIS state directory's own database,
    it is renamed to the namespaced token; any other bearer is ignored
    entirely, visibly, and never closed.
    """

    if _NAME.fullmatch(name) is None:
        raise WorkspaceRefused(
            "an orchestrator workspace name must be one bounded token"
        )
    return f"[hermes-orch:{name}]"


def _meaningful(processes: Sequence[str]) -> tuple[str, ...]:
    """The tree's identity-bearing names: wrappers stripped."""

    return tuple(
        name
        for name in processes
        if name.lower().lstrip("-") not in _WRAPPER_NAMES
    )


def _is_python(name: str) -> bool:
    return name.lower().startswith("python")


def _legacy_console_pane_is_safe_to_close(
    processes: Sequence[str],
) -> bool:
    """Whether a LEGACY terminal bound as the console surface carries
    nothing but a bare shell or the retired ``hermes-orchestrator
    dashboard`` entry -- safe to close during console migration
    (INFRA-341 item 2). This is a migration-safety heuristic, never a
    role proof: the console role itself is no longer proven by process
    lineage at all (a browser surface has no meaningful process tree).
    Any OTHER live process here means an operator is using this pane
    for something else; migration then leaves it alone and only adds
    the console pane alongside it.
    """

    meaningful = _meaningful(processes)
    if not meaningful:
        return True
    return all(
        name.lower() in ("uv", "hermes-orchestrator") or _is_python(name)
        for name in meaningful
    )


def hermes_process_shape(processes: Sequence[str]) -> bool:
    """The lower pane's cmux name-tree shape for the Hermes role.

    Shape only — necessary, never sufficient. Characterized live: the
    installed ``hermes`` entry is a python script, so the tree shows a
    python interpreter (or a ``hermes`` binary name), optionally with
    ``node`` tool children, plus wrappers.

    INFRA-216 W1: a live chat session also legitimately launches other
    tool children (observed: a chat-launched ``uv run
    hermes-orchestrator dashboard``) that this name-only shape cannot
    tell apart from an occupied pane. :meth:`OrchestratorWorkspaceLifecycle.role_proof`
    no longer gates the LOWER role's proof on this function's verdict
    — only on the exact live command lineage — so this remains a
    reported diagnostic for the lower role rather than a veto. It is
    unchanged and still load-bearing for every other use (dashboard
    shape stays a strict AND, and this function is still exercised
    directly by its own unit tests below).
    """

    meaningful = _meaningful(processes)
    signature = any(
        _is_python(name) or name.lower() == "hermes" for name in meaningful
    )
    return signature and all(
        _is_python(name) or name.lower() in ("hermes", "node")
        for name in meaningful
    )


#: Only the LOWER (hermes) role is proven by process-lineage shape any
#: more (INFRA-341): the console role's proof is surface existence at
#: the right origin -- see :meth:`OrchestratorWorkspaceLifecycle.
#: console_proof`.
ROLE_SHAPES = {
    LOWER_ROLE: hermes_process_shape,
}


@dataclass(frozen=True, slots=True)
class ProcessRecord:
    """One host process observation: pid, parent pid, full argv line."""

    pid: int
    ppid: int
    command: str


class ProcessLineage(Protocol):
    """Local observed process table (pid/ppid/argv), for role proof."""

    def process_table(self) -> tuple[ProcessRecord, ...]: ...


class PsProcessLineage:
    """Production lineage source: local ``ps`` table, no cmux, no screen.

    cmux panes are local processes on the daemon's own host (the cmux
    CLI and socket are local by construction), so ``ps -axo
    pid=,ppid=,command=`` exposes each process's identity, parentage,
    and full argv — including the session name inside ``… hermes chat
    --continue <session> --create-if-missing`` and the exact ``…
    hermes-orchestrator … dashboard`` line — through every legitimate
    wrapper. Sol L1: argv is never consumed host-wide; the lifecycle
    correlates it strictly through the PIDs cmux attributes to each
    surface (and their descendants), so a matching command running
    anywhere else can never prove a pane. This is typed OS process
    metadata, never terminal screen content.
    """

    def process_table(self) -> tuple[ProcessRecord, ...]:
        import subprocess

        try:
            completed = subprocess.run(
                ["ps", "-axo", "pid=,ppid=,command="],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ()
        if completed.returncode != 0:
            return ()
        records: list[ProcessRecord] = []
        for line in completed.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) != 3:
                continue
            try:
                pid, ppid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            command = parts[2].strip()
            if command:
                records.append(
                    ProcessRecord(pid=pid, ppid=ppid, command=command)
                )
        return tuple(records)


class LineageCorrelationUnavailable(WorkspaceRefused):
    """Surface-to-argv correlation was unavailable or ambiguous.

    Sol L1: when the two typed reads (cmux surface PIDs, ps table)
    cannot be correlated — every surface process disappeared between
    the reads, or a surface PID's observed argv no longer matches its
    reported process name (suspected PID reuse) — the lifecycle fails
    closed: nothing is adopted, respawned, closed, or created, and the
    next bounded cadence retries from fresh reads.
    """


@dataclass(frozen=True, slots=True)
class SurfaceCorrelation:
    """One surface's correlation outcome and its scoped command lines."""

    status: str  # "ok" | "idle" | "disappeared" | "suspected_pid_reuse"
    pids: tuple[int, ...]
    commands: tuple[str, ...]

    @property
    def failed(self) -> bool:
        return self.status in ("disappeared", "suspected_pid_reuse")


def _argv_name_consistent(name: str, command: str) -> bool:
    """Whether a surface process name plausibly owns this argv line.

    Guards against PID reuse between the cmux read and the ps read:
    the executable basename and the cmux-reported name must share a
    prefix relation (``Python``/``python3.13``, ``zsh``/``-zsh``,
    ``uv``/``uv``); a pid whose argv now belongs to something else
    fails, and the correlation fails closed with it.
    """

    argv0 = command.split()[0] if command.split() else ""
    base = argv0.rsplit("/", 1)[-1].lstrip("-").lower()
    expected = name.lstrip("-").lower()
    if not base or not expected:
        return False
    return base.startswith(expected) or expected.startswith(base)


def correlate_surface(
    surface: CmuxSurfaceProcesses, table: Sequence[ProcessRecord]
) -> SurfaceCorrelation:
    """Scope observed argv strictly to one surface's process tree.

    The surface's cmux-attributed PIDs anchor the correlation; their
    ps records plus every ps-walked descendant form the one process
    tree that shape and lineage are evaluated on. A transient child
    exiting between the reads is tolerated (dropped), but a surface
    whose reported processes ALL vanished, or any anchored pid whose
    argv is inconsistent with its reported name (suspected reuse),
    yields a failed correlation the caller must treat as
    fail-closed-and-retry, never as evidence.
    """

    anchors = [
        (name, pid)
        for name, pid in zip(
            surface.process_names, surface.process_ids, strict=True
        )
        if pid > 0
    ]
    if not anchors:
        return SurfaceCorrelation(status="idle", pids=(), commands=())
    by_pid = {record.pid: record for record in table}
    present = [
        (name, pid) for name, pid in anchors if pid in by_pid
    ]
    if not present:
        return SurfaceCorrelation(
            status="disappeared",
            pids=tuple(pid for _, pid in anchors),
            commands=(),
        )
    for name, pid in present:
        if not _argv_name_consistent(name, by_pid[pid].command):
            return SurfaceCorrelation(
                status="suspected_pid_reuse",
                pids=tuple(pid for _, pid in anchors),
                commands=(),
            )
    children: dict[int, list[int]] = {}
    for record in table:
        children.setdefault(record.ppid, []).append(record.pid)
    scoped: set[int] = set()
    stack = [pid for _, pid in present]
    while stack:
        pid = stack.pop()
        if pid in scoped:
            continue
        scoped.add(pid)
        stack.extend(children.get(pid, ()))
    commands = tuple(
        record.command for record in table if record.pid in scoped
    )
    return SurfaceCorrelation(
        status="ok", pids=tuple(sorted(scoped)), commands=commands
    )


@dataclass(frozen=True, slots=True)
class RoleExpectation:
    """The exact executable identity and argument tokens a role runs.

    ``executable`` is the required basename at the argv executable
    position (``hermes-orchestrator`` console script, or the installed
    ``hermes`` script); ``arguments`` are the exact tokens that must
    follow it, compared by token equality — never containment.
    """

    executable: str
    arguments: tuple[str, ...]
    # INFRA-393/395 "Coordinator on the claude-code runtime":
    # ``"exact"`` (the default, unchanged for every existing caller)
    # requires full token-sequence equality after the executable
    # position, exactly as before. ``"contains_pair"`` is the proof a
    # claude-code Coordinator pane needs: its command line ends in a
    # free-text kickoff message, and ``ps`` prints argv RAW (unquoted),
    # so the line can be neither shlex-tokenized reliably nor compared
    # whole. It requires ``arguments`` to be exactly one
    # ``(flag, value)`` pair, e.g. ``("--name", session_name)``, and
    # proves: the expected executable is at the executable position
    # (the same bounded wrapper consumption ``exact`` uses), and the
    # two tokens appear ADJACENT anywhere after it. See
    # ``argv_matches_expectation``.
    mode: Literal["exact", "contains_pair"] = "exact"

    @property
    def display(self) -> str:
        return " ".join((self.executable, *self.arguments))


# The only interpreter names accepted as a wrapper before the expected
# script: python in its platform spellings (Python, python3, python3.13)
# and node (an npm-global ``claude`` install is a node shim, so its
# argv[0] is the interpreter and argv[1] the script).
_INTERPRETER_NAME = re.compile(r"^(python(\d+(\.\d+)*)?|node)$")


def _token_basename(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def _executable_position(
    tokens: Sequence[str], expectation: RoleExpectation
) -> int | None:
    """The index at which ``expectation.executable`` actually runs.

    Exactly one optional, explicitly bounded wrapper form is consumed
    before the executable position — ``uv run``, or one interpreter
    (``python``/``python3.13``/``node``) immediately followed by the
    expected script. The token at that position must have exactly the
    expected basename; anything else is ``None`` (no match).

    One policy, shared by both ``RoleExpectation`` modes, so a wrapped
    install proves the role the same way whichever mode applies.
    """

    if not tokens:
        return None
    index = 0
    head = _token_basename(tokens[0]).lstrip("-").lower()
    if head == "uv":
        if len(tokens) < 2 or tokens[1] != "run":
            return None
        index = 2
    elif _INTERPRETER_NAME.fullmatch(head):
        index = 1
    if index >= len(tokens):
        return None
    if _token_basename(tokens[index]) != expectation.executable:
        return None
    return index


def argv_matches_expectation(
    command_line: str, expectation: RoleExpectation
) -> bool:
    """Whether one observed argv line IS the expected command (Sol M1).

    The line is shlex-tokenized (an untokenizable line fails closed —
    it matches nothing), then exactly one optional, explicitly bounded
    wrapper form is consumed:

    * ``uv run`` — argv0 basename ``uv`` followed by the literal token
      ``run`` (how the typed dashboard command appears at uv itself);
    * one interpreter (``Python``/``python3``/``python3.13``/``node``…)
      immediately followed by the expected script at the executable
      position (how the hermes bash launcher and console scripts
      actually exec: interpreter + script path + args, characterized
      live).

    The token at the executable position must have exactly the
    expected basename, and every remaining token must equal the
    expected argument sequence — full consumption, token equality.
    Occurrences inside ``-c`` payloads, quoted text, comments,
    environment values, or later arguments of an unrelated command
    can therefore never match: they are never at the executable
    position of an accepted chain.
    """

    if expectation.mode == "contains_pair":
        return _argv_carries_pair(command_line, expectation)
    try:
        tokens = shlex.split(command_line)
    except ValueError:
        return False
    index = _executable_position(tokens, expectation)
    if index is None:
        return False
    return tuple(tokens[index + 1 :]) == expectation.arguments


def _argv_carries_pair(
    command_line: str, expectation: RoleExpectation
) -> bool:
    """``contains_pair`` (INFRA-395, critique C2/C-A): whether one
    observed ``ps`` line is ``<executable> ... <flag> <value> ...`` —
    the two tokens ADJACENT anywhere after the executable position.

    ``ps -o command=`` prints a process's argv joined by single spaces,
    with NO quoting and control characters escaped (a newline inside an
    argument is the four characters ``\012``). Such a line is not shell
    syntax: shlex fails closed on the first apostrophe in a free-text
    argument, which is how a genuine Coordinator pane was never proven.
    So the line is tokenized with ``str.split`` and matched
    structurally, fail-closed:

    * the expected executable must be at the executable position,
      resolved by ``_executable_position`` — the same bounded wrapper
      consumption ``exact`` mode uses, so an npm-global ``node
      .../claude`` shim proves exactly as a native ``claude`` does;
    * some pair of adjacent tokens after that position must be exactly
      ``(flag, value)``. A differently named session never matches.

    There is deliberately NO walk over leading options. A real
    cmux-launched Claude pane carries ``--settings <JSON containing
    spaces>``, injected by cmux's wrapper shim, BEFORE ``--name``: the
    JSON splits into many bare tokens under ``str.split``, so a walk
    that stops at the first bare token never reaches ``--name`` and
    the pane is never proven (it is respawned every maintenance tick).
    The free-text false positive that walk defended against cannot
    occur here: the kickoff is a fixed reviewed constant carrying no
    ``--name``, the prompt travels by file path and never enters argv,
    and the scan is already scoped to the pane's own process tree.
    """

    if len(expectation.arguments) != 2:
        return False
    flag, value = expectation.arguments
    tokens = command_line.split()
    index = _executable_position(tokens, expectation)
    if index is None:
        return False
    return any(
        tokens[position] == flag and tokens[position + 1] == value
        for position in range(index + 1, len(tokens) - 1)
    )


def lineage_matches(
    commands: Sequence[str], expectation: RoleExpectation
) -> tuple[str, ...]:
    """The observed command lines that ARE the expected command."""

    return tuple(
        command
        for command in commands
        if argv_matches_expectation(command, expectation)
    )


class OrchestratorWorkspacePort(Protocol):
    """The bounded cmux operations this lifecycle consumes."""

    async def create_console_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        console_url: str,
        lower_command: str,
        env: Any = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]: ...

    async def open_console_surface(
        self,
        workspace_uuid: str,
        *,
        console_url: str,
        direction: str = "left",
    ) -> CmuxSurfaceRef: ...

    async def workspace_surfaces(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceKind, ...]: ...

    async def close_surface(self, ref: CmuxSurfaceRef) -> None: ...

    async def live_workspace_uuids(self) -> frozenset[str]: ...

    async def find_workspace_uuids(
        self, *, title_marker: str
    ) -> frozenset[str]: ...

    async def workspace_title(self, workspace_uuid: str) -> str | None: ...

    async def rename_workspace(
        self, workspace_uuid: str, title: str
    ) -> None: ...

    async def respawn_surface(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None: ...

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]: ...

    async def close_workspace(self, workspace_uuid: str) -> None: ...

    async def read_screen(
        self, ref: CmuxSurfaceRef, *, lines: int = 60
    ) -> str: ...

    async def focus_workspace(self, workspace_uuid: str) -> None: ...


@dataclass(frozen=True, slots=True)
class OrchestratorWorkspaceState:
    """One ensured workspace: exact identities plus what happened."""

    workspace_uuid: str
    upper: CmuxSurfaceRef
    lower: CmuxSurfaceRef
    binding_id: str
    generation: int
    # "created" | "adopted" | "recovered" | "identity_reconciled" |
    # "boundary_restarted" (INFRA-571)
    outcome: str
    respawned: tuple[str, ...]
    #: Legacy unnamespaced marker bearers this ensure refused to touch
    #: (not bound in this database): visible in owner state, never
    #: adopted, never closed.
    ignored_legacy: tuple[str, ...] = ()
    # INFRA-287 correction (Reviewer packet 1): the ACTUAL resulting
    # Coordinator workspace identity this ensure()/create() call
    # settled on -- name and title from the live/just-written
    # workspace (proven, via the marker/title match this state's own
    # path already required before ever returning), session from the
    # durable binding actually committed -- never blindly copied from
    # the lifecycle's pre-operation requested identity. Defaults to
    # the empty string only for ad-hoc constructions (e.g. tests
    # predating INFRA-287) that never populate it.
    identity_name: str = ""
    identity_session_name: str = ""
    identity_title: str = ""

    def payload(self) -> dict[str, Any]:
        return {
            "workspace_uuid": self.workspace_uuid,
            "upper_surface_uuid": self.upper.surface_uuid,
            "lower_surface_uuid": self.lower.surface_uuid,
            "binding_id": self.binding_id,
            "generation": self.generation,
            "outcome": self.outcome,
            "respawned": list(self.respawned),
            "ignored_legacy": list(self.ignored_legacy),
            "workspace_identity": {
                "name": self.identity_name,
                "session_name": self.identity_session_name,
                "title": self.identity_title,
            },
        }


@dataclass(frozen=True, slots=True)
class AdoptBindingResult:
    """The outcome of one ``adopt_binding`` call (INFRA-393
    "Coordinator on the claude-code runtime", deliverable 4).

    ``outcome`` is ``"unchanged"`` when the active generation's frozen
    package identity already equals what the current topology resolves
    (a true no-op: zero writes beyond the read), or ``"rebuilt"`` when
    they differed and exactly one journaled rebuild ran through
    ``_create(replacing=..., reason="orchestrator_binding_adopted")``.
    ``generation``/``workspace_uuid``/``binding_id`` always describe the
    resulting ACTIVE binding -- the unchanged one for ``"unchanged"``,
    the freshly bound successor for ``"rebuilt"``.
    """

    outcome: Literal["unchanged", "rebuilt"]
    generation: int
    workspace_uuid: str | None
    binding_id: str | None
    #: INFRA-395: generations a rebuild deliberately stepped OVER --
    #: each was prebound (write-ahead) to a package that is not the one
    #: the topology resolves now and was never launched. Empty for an
    #: ordinary N -> N+1 adoption.
    skipped_generations: tuple[int, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "generation": self.generation,
            "workspace_uuid": self.workspace_uuid,
            "binding_id": self.binding_id,
            "skipped_generations": list(self.skipped_generations),
        }


class PackageAdoptionView(Protocol):
    """What ``adopt_binding`` reads about one orchestrator generation
    (``seat_packages.SeatPackageAdoption`` satisfies it): the content
    hash the CURRENT topology resolves, and the hash that generation is
    durably bound to (``None`` when it was never bound)."""

    desired_content_hash: str | None
    delivered_content_hash: str | None


@dataclass(frozen=True, slots=True)
class _PreparedLaunch:
    """One successor launch, fully resolved, composed and validated
    BEFORE any workspace is closed or created (critique C1/M3): the
    package, its exact command/env/runtime, and the generation the
    binding ledger is about to commit it under (``None``: no
    ``package_resolver`` is wired, the ledger's own successor)."""

    package: LaunchPackage | None
    command: str
    env: Mapping[str, str]
    runtime: str
    generation: int | None


#: How many never-launched, disagreeing prebound successor generations
#: one ``adopt_binding`` will step over before refusing -- each arises
#: only from an interrupted or refused rebuild, so more than a handful
#: means something else is wrong.
_MAX_SKIPPED_GENERATIONS = 8


# INFRA-341 Sol correction a2dcdd61 packet 3: the console-open external
# effect journal, following the SAME ``external_effects`` client-free
# journaling primitive activation and ``reviews.py``'s
# ``completion_barrier`` marker already use (see
# ``linear.ExternalEffectStore.begin_in``/``complete``) -- own adapter
# name, own operation, never sharing ``linear``'s hardcoded 'project'
# operation.
_CONSOLE_EFFECT_ADAPTER = "orchestrator_console"
_CONSOLE_EFFECT_OPERATION = "open_console"


def _console_effect_id(binding: CmuxBinding) -> str:
    """One durable effect id per binding+generation: stable across every
    retry of the SAME console-recovery attempt (a rebind never advances
    the generation), so a crash-then-replay targets the identical row
    the crashed attempt journaled."""

    return (
        f"cmux:{_CONSOLE_EFFECT_ADAPTER}:{binding.binding_id}:"
        f"{binding.generation}"
    )


def _begin_console_open_effect_in(
    connection: Any, effect_id: str, *, target: str, request: dict[str, Any]
) -> None:
    """Journal the open intent BEFORE the cmux mutation, on the
    caller's own already-open transaction -- an existing row (a prior
    attempt for this same binding+generation) is left untouched."""

    existing = connection.execute(
        "SELECT 1 FROM external_effects WHERE effect_id = ?", (effect_id,)
    ).fetchone()
    if existing is not None:
        return
    now = datetime.now(UTC).isoformat()
    request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
    connection.execute(
        "INSERT INTO external_effects("
        "effect_id, adapter, operation, target, state, request_json, "
        "response_json, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'pending', ?, NULL, ?, ?)",
        (
            effect_id,
            _CONSOLE_EFFECT_ADAPTER,
            _CONSOLE_EFFECT_OPERATION,
            target,
            request_json,
            now,
            now,
        ),
    )


def _complete_console_open_effect_in(
    connection: Any, effect_id: str, *, response: dict[str, Any]
) -> None:
    """Complete the effect on the SAME connection as the durable
    surface rebind -- called from ``rebind_surface``'s own
    ``within_transaction`` hook, never as an independent write.
    Idempotent: a row already outside ``pending`` (a previous replay
    already completed it) is left untouched by the ``WHERE`` clause."""

    now = datetime.now(UTC).isoformat()
    response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
    connection.execute(
        "UPDATE external_effects SET state = 'completed', "
        "response_json = ?, updated_at = ? "
        "WHERE effect_id = ? AND state = 'pending'",
        (response_json, now, effect_id),
    )


class OrchestratorWorkspaceLifecycle:
    """Own exactly one recoverable two-pane Orchestrator workspace."""

    def __init__(
        self,
        *,
        port: OrchestratorWorkspacePort,
        bindings: CmuxSurfaceBindings,
        repo_root: Path,
        state_dir: Path,
        name: str = "orchestrator",
        title: str = "Orchestrator",
        console_url: str | None = None,
        session_name: str | None = None,
        lineage: ProcessLineage | None = None,
        inside_marked_pane: bool = False,
        package: LaunchPackage | None = None,
        package_resolver: Callable[[int], LaunchPackage | None] | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        software_revision: str | None = None,
        cohort: Callable[[], tuple[str, str] | None] | None = None,
        session_acknowledger: Callable[[str], Awaitable[str | None]] | None = None,
        # INFRA-393/395 "Coordinator on the claude-code runtime": these
        # are consulted ONLY when a bound/resolved package's runtime is
        # ``claude-code`` (see ``compose_pane_command``); every
        # hermes-runtime or unmanaged (``package=None``) construction
        # leaves them unset and is byte-compatible with today's
        # behavior. NOTHING here is read from the current topology
        # (critique I1/I5): ``kickoff`` defaults to the one reviewed
        # constant (:data:`DEFAULT_COORDINATOR_KICKOFF`), selected by
        # the FROZEN ``package.runtime``; ``profile_config_dirs``
        # resolves the package's FROZEN ``profile`` alias to its
        # ``CLAUDE_CONFIG_DIR`` (the profile registry's own lookup);
        # and ``--dangerously-skip-permissions`` comes from the FROZEN
        # ``package.unattended``. A generation therefore relaunches
        # exactly as it was bound even after the topology is edited or
        # reverted to hermes.
        kickoff: str | None = None,
        profile_config_dirs: Callable[[str], Path] | None = None,
        # INFRA-553 Token S1: consulted ONLY when the bound/resolved
        # package's runtime is ``claude-code`` (see
        # ``compose_pane_command``), exactly like the two parameters
        # just above -- ``None`` (every caller that has not opted in,
        # every hermes-runtime or unmanaged construction) composes no
        # ceiling key at all, byte-identical to today. A caller passes
        # ``settings.policy.lead_context_ceiling_tokens`` here only
        # when ``settings.policy.coordinator_context_ceiling`` is true.
        auto_compact_window: int | None = None,
        # INFRA-395 (critique C1): the WRITE-FREE successor preview
        # ``adopt_binding``'s preflight composes and validates before
        # anything is bound or closed -- ``generation`` -> the package
        # that generation is (or would be) bound to, resolved with no
        # store, binding or file write
        # (``runtime.preview_orchestrator_package``); ``None`` ->
        # what the CURRENT topology resolves, never a bound
        # generation's snapshot.
        package_previewer: (
            Callable[[int | None], LaunchPackage | None] | None
        ) = None,
        acknowledge_attempts: int = 1,
        acknowledge_delay: float = 0.0,
        acknowledge_sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._port = port
        self._bindings = bindings
        self._repo_root = repo_root
        self._name = name
        self._title = title
        self._session_name = session_name or name
        self._lineage = lineage if lineage is not None else PsProcessLineage()
        self._inside_marked_pane = bool(inside_marked_pane)
        # INFRA-341: the console browser surface's loopback URL. Both
        # production composition sites (the ``orchestrator-workspace``
        # CLI command and ``runtime.py``'s daemon-owned lifecycle) pass
        # this explicitly (see ``default_console_url()``); a caller
        # that omits it (every existing ad-hoc/test construction) gets
        # that same canonical default, so this parameter never breaks
        # an existing construction site outright while still being a
        # genuinely required, validated identity for every lifecycle.
        resolved_console_url = console_url or default_console_url()
        try:
            validate_console_url(resolved_console_url)
        except ConsoleUrlRefused as error:
            raise WorkspaceRefused(str(error)) from error
        self._console_url = resolved_console_url
        self._console_origin = _url_origin(resolved_console_url)
        # INFRA-215 (role-packages plan Task 4): ``package`` is the
        # already-resolved orchestrator role package for THIS invocation's
        # CURRENT durable generation (the CLI/daemon resolve it once,
        # before ever constructing this lifecycle) -- used for
        # ``ensure()``'s adopt/respawn paths, which never advance the
        # generation, so the SAME bound snapshot is composed for the
        # lifetime of an unchanged binding.
        #
        # INFRA-215 integration fix: an automatic rebuild (``_create``
        # called with ``replacing`` set, or the very first-ever binding)
        # advances the durable generation from N to N+1 -- so composing
        # that launch from ``package`` (frozen at CONSTRUCTION time, from
        # generation N) would launch N's package under N+1's identity,
        # leaving N+1 durably unbound until a LATER call happens to
        # re-resolve it. ``package_resolver``, when wired, is called with
        # the EXACT generation about to launch -- BEFORE the provider is
        # ever started -- so the successor generation is resolved/bound
        # and its own package is what composes the launch command.
        # ``None`` (every caller that has not adopted this, and every
        # legacy/unmanaged orchestrator seat) keeps today's behavior:
        # ``package`` alone, never re-resolved.
        self._package = package
        self._package_resolver = package_resolver
        # INFRA-215 Slice A: optional so every existing caller/test that
        # does not pass it is byte-compatible -- a lifecycle composed
        # without this collaborator records no provider-session
        # receipt, exactly as before.
        self._provider_sessions = provider_sessions
        # INFRA-215 Slice A (hardening): the immutable, pre-launch
        # software revision that launched this lifecycle's process --
        # passed in by the caller, NEVER sampled from
        # ``runtime_activations`` (or anywhere else) inside this
        # module. ``cohort`` resolves the live experiment/variant a
        # receipt attributes a launch to -- ``None`` (unwired) records
        # the explicit ordinary/no-experiment cohort.
        self._software_revision = software_revision
        self._cohort = cohort
        # INFRA-215 Slice A (hardening per independent review of
        # d5d44af): the cohort is resolved and FROZEN here, at
        # construction -- before ANY launch this instance ever
        # performs -- and re-frozen only when ``_create`` resolves a
        # NEW generation's package (the same boundary ``self._package``
        # itself is re-resolved at). Never re-resolved at the
        # acknowledgement/receipt point, so a live cohort change after
        # launch can never be stamped onto an already-launched seat's
        # receipt.
        self._cohort_snapshot = self._resolve_cohort_now()
        # INFRA-215 Slice A (hardening): local process/argv lineage
        # proves only that a process is running the requested
        # ``hermes chat --continue <name>`` argv -- NOT that Hermes or
        # its provider acknowledged that session identity. When wired,
        # this callable is the actual provider/session acknowledgement
        # boundary: given the requested (caller-chosen) session name,
        # it returns the PROVIDER-OBSERVED sanitized session reference
        # (e.g. read from the Hermes session store for that exact
        # name) or ``None`` when no such acknowledgement exists yet.
        # ``None`` (unwired) means this lifecycle can never record a
        # receipt at all -- lineage proof alone is never sufficient.
        self._session_acknowledger = session_acknowledger
        # INFRA-215: bounded acknowledgement retry (see _acknowledge_session).
        # Defaults are FAST (one attempt, no delay) so every ad-hoc or test
        # composition stays immediate; only the production compositions
        # (runtime.open_runtime and the orchestrator-workspace command)
        # explicitly request the bounded window ACKNOWLEDGE_ATTEMPTS x
        # ACKNOWLEDGE_DELAY_SECONDS. The sleeper is injectable so a test
        # can prove the retry count and delay causally without sleeping.
        self._acknowledge_attempts = acknowledge_attempts
        self._acknowledge_delay = acknowledge_delay
        self._acknowledge_sleep = acknowledge_sleep or asyncio.sleep
        # INFRA-393 "Coordinator on the claude-code runtime": stored so
        # ``_create``'s ``package_resolver`` branch can recompose the
        # pane command for a newly-resolved successor generation's
        # package without the caller having to pass them again.
        # INFRA-571: with no explicit kickoff, the launch names this
        # state directory's progress log, so every launch (create,
        # respawn, boundary restart, rebuild) resumes from the handoff.
        self._progress_log = state_dir / COORDINATOR_PROGRESS_LOG
        # INFRA-571: the durable boundary-restart requests the
        # Coordinator files through ``hermes-command
        # request_coordinator_restart`` (the ``events`` journal of the
        # SAME database the bindings live in). ``None`` for a bindings
        # double with no database: no restart is ever honored then.
        bindings_database = getattr(bindings, "database", None)
        self._restart_requests = (
            CoordinatorRestartRequests(bindings_database)
            if bindings_database is not None
            else None
        )
        self._kickoff = (
            kickoff if kickoff is not None
            else coordinator_kickoff(self._progress_log)
        )
        self._profile_config_dirs = profile_config_dirs
        self._auto_compact_window = auto_compact_window
        self._package_previewer = package_previewer
        self._lower_runtime = package.runtime if package is not None else "hermes"
        # INFRA-395: a refusal composing the ACTIVE generation's own
        # claude-code command (its frozen profile alias no longer
        # resolves, say) must not make this lifecycle unconstructible --
        # that would take ``adopt-binding``, the one operation that
        # moves the role OFF that generation, down with it. The refusal
        # is kept and raised, typed, at the moment that command would
        # actually be launched (:meth:`_launch_command`); adopting a
        # still-proven pane and adopting a changed binding need no
        # incumbent command at all. A hermes (or unmanaged) composition
        # refuses right here exactly as it always has.
        self._composition_refusal: WorkspaceRefused | None = None
        try:
            composed = self._compose(package)
        except WorkspaceRefused as error:
            if self._lower_runtime != "claude-code":
                raise
            if _CLAUDE_NAME_PATTERN.fullmatch(self._session_name) is None:
                raise
            self._composition_refusal = error
            composed = ComposedPaneCommand(
                command=f"claude --name {self._session_name}"
            )
        self._hermes_command = composed.command
        self._lower_env: dict[str, str] = dict(composed.env)
        self._namespace = state_namespace(state_dir)
        self._marker = workspace_marker(name, namespace=self._namespace)
        self._legacy_marker = legacy_workspace_marker(name)
        self._last_ignored_legacy: tuple[str, ...] = ()

    @property
    def package(self) -> LaunchPackage | None:
        return self._package

    @property
    def name(self) -> str:
        return self._name

    @property
    def title(self) -> str:
        return self._title

    @property
    def session_name(self) -> str:
        return self._session_name

    @property
    def namespace(self) -> str:
        return self._namespace

    @property
    def legacy_marker(self) -> str:
        return self._legacy_marker

    @property
    def last_ignored_legacy(self) -> tuple[str, ...]:
        return self._last_ignored_legacy

    @property
    def marker(self) -> str:
        return self._marker

    @property
    def port(self) -> OrchestratorWorkspacePort:
        return self._port

    @property
    def inside_marked_pane(self) -> bool:
        """Whether this process was told it runs inside a marked pane.

        The former seated-adopt branch is retired (Sol K1): the one
        supervising daemon is never inside a pane, so a lifecycle
        constructed inside a marked pane can only be an operator error
        — it refuses every operation, fail closed, instead of
        adopting, creating, or closing anything.
        """

        return self._inside_marked_pane

    @property
    def hermes_command(self) -> str:
        return self._hermes_command

    @property
    def console_url(self) -> str:
        return self._console_url

    @property
    def console_origin(self) -> str | None:
        return self._console_origin

    @property
    def lower_expectation(self) -> RoleExpectation:
        """The exact lower-role argv the role proof demands.

        INFRA-393/395: a claude-code-runtime Coordinator pane's command
        line ends in a free-text kickoff message and ``ps`` prints argv
        unquoted, so full-line equality (what every hermes pane command
        gets, since none of ITS tokens ever contain whitespace) is not
        a provable claim. The fail-closed proof this runtime demands
        instead: argv[0] is ``claude`` AND the bounded
        ``--name <session_name>`` pair appears among its leading
        options (:attr:`RoleExpectation.mode` ``"contains_pair"`` --
        see ``argv_matches_expectation``).
        """

        return self._expectation_for(self._lower_runtime, self._hermes_command)

    def _expectation_for(self, runtime: str, command: str) -> RoleExpectation:
        """The role expectation for one runtime's composed ``command``
        -- the active generation's (:attr:`lower_expectation`) or a
        successor's, before it is committed (``_create``)."""

        if runtime == "claude-code":
            return RoleExpectation(
                executable="claude",
                arguments=("--name", self._session_name),
                mode="contains_pair",
            )
        tokens = command.split()
        return RoleExpectation(
            executable=tokens[0], arguments=tuple(tokens[1:])
        )

    def _profile_config_dir_for(self, package: LaunchPackage) -> Path:
        """The CLAUDE_CONFIG_DIR of ``package``'s FROZEN profile alias.

        Every failure -- no frozen alias, no resolver wired, an alias
        the profile registry no longer knows (its own ``ValueError``,
        critique M6) -- is one typed refusal, never a bare exception.
        """

        alias = package.profile
        if not alias:
            raise WorkspaceRefused(
                "this claude-code Coordinator package froze no profile "
                "alias; it cannot name a CLAUDE_CONFIG_DIR",
                reason="coordinator_profile_unresolved",
            )
        if self._profile_config_dirs is None:
            raise WorkspaceRefused(
                "no profile registry is available to resolve the "
                f"Coordinator's frozen profile alias {alias!r}",
                reason="coordinator_profile_unresolved",
            )
        try:
            return Path(self._profile_config_dirs(alias))
        except Exception as error:  # the registry's own errors vary (M6)
            raise WorkspaceRefused(
                f"the Coordinator's frozen profile alias {alias!r} does "
                f"not resolve in config/profiles.yaml: {error}",
                reason="coordinator_profile_unresolved",
            ) from error

    def _compose(
        self,
        package: LaunchPackage | None,
        *,
        require_materialized: bool = True,
    ) -> ComposedPaneCommand:
        """Compose AND validate ``package``'s pane command -- the one
        composition every construction, rebuild, and adoption preflight
        goes through. Everything a claude-code command needs beyond the
        session name comes from ``package`` itself."""

        runtime = package.runtime if package is not None else "hermes"
        profile_config_dir = (
            self._profile_config_dir_for(package)
            if package is not None and runtime == "claude-code"
            else None
        )
        return compose_pane_command(
            runtime,
            session_name=self._session_name,
            package=package,
            kickoff=self._kickoff,
            profile_config_dir=profile_config_dir,
            require_materialized=require_materialized,
            auto_compact_window=self._auto_compact_window,
        )

    def _launch_command(self) -> str:
        """The active generation's command, for an actual launch
        (respawn/create) -- raising the constructor's deferred
        composition refusal, typed, when there is one."""

        if self._composition_refusal is not None:
            raise self._composition_refusal
        return self._hermes_command

    def _respawn_command(self) -> str:
        """The command a RESPAWN types into the existing lower pane.

        ``create_console_workspace`` hands the composer's environment
        (``CLAUDE_CONFIG_DIR``) to cmux as workspace environment, but
        ``respawn-pane`` takes a command only (critique M4) -- so a
        respawned claude-code pane would launch under the right profile
        only if cmux happened to retain that workspace environment.
        The respawn therefore carries it explicitly, as the same
        ``env NAME=value <command>`` prefix a managed classic seat's
        resume command already uses; ``env`` execs the command, so the
        process the role proof observes is still ``claude --name ...``.
        A runtime with no composer environment (hermes) respawns its
        launch command byte for byte, exactly as before.
        """

        command = self._launch_command()
        if not self._lower_env:
            return command
        assignments = " ".join(
            f"{name}={shlex.quote(value)}"
            for name, value in sorted(self._lower_env.items())
        )
        return _validated_pane_command(f"env {assignments} {command}")

    def _boundary_restart_due(self) -> RestartRequest | None:
        """The pending boundary-restart request this tick may honor
        (INFRA-571), or ``None``. Nothing is consumed here: the caller
        settles the request only AFTER its respawn succeeds, so a failed
        respawn leaves it pending for the next tick.

        * A non-claude-code generation never restarts (a hermes pane
          reattaches the same durable session, so a respawn would clear
          nothing): its request is discarded,
          ``reason="runtime_not_claude_code"``.
        * The progress log must have been written AT OR AFTER the
          request (mtime >= ``requested_at``), proving the handoff the
          fresh session resumes from is the one written for this
          boundary. Until then the request is held and the running
          Coordinator is left alone; rewriting the log releases it,
          ``request_coordinator_restart {cancel: true}`` discards it.
        """

        if self._restart_requests is None:
            return None
        pending = self._restart_requests.pending()
        if pending is None:
            return None
        if self._lower_runtime != "claude-code":
            self._restart_requests.settle(
                pending.request_id,
                "discarded",
                reason="runtime_not_claude_code",
            )
            return None
        try:
            written = self._progress_log.stat().st_mtime
        except OSError:
            return None
        if written < pending.requested_at_epoch:
            return None
        return pending

    def _discard_restart_request(self, reason: str) -> None:
        """Settle a pending request without a restart: any other launch
        of the pane (crash respawn, fresh or recovered create) already
        starts a new session from the progress log, so the request must
        not restart that session again on a later tick."""

        if self._restart_requests is None:
            return
        pending = self._restart_requests.pending()
        if pending is not None:
            self._restart_requests.settle(
                pending.request_id, "discarded", reason=reason
            )

    def observed_table(self) -> tuple[ProcessRecord, ...]:
        return self._lineage.process_table()

    def role_proof(
        self,
        role: str,
        surface: CmuxSurfaceProcesses,
        table: Sequence[ProcessRecord],
        *,
        expectation: RoleExpectation | None = None,
    ) -> dict[str, Any]:
        """The LOWER (hermes) role's complete proof, surface-bound
        (Sol L1).

        INFRA-341: this proves ONLY the LOWER role now -- the console
        role has no process tree of its own (it is a browser surface)
        and is proven separately by :meth:`console_proof`. Shape and
        exact command/session lineage are evaluated on the SAME
        process tree: the surface's cmux-attributed names/PIDs and the
        ps argv correlated strictly through those PIDs and their
        descendants. A matching command running anywhere else on the
        host proves nothing. A failed correlation proves nothing
        either and is reported for the caller to fail closed on.

        A durable Hermes session legitimately launches its own tool
        children (the reproduced INFRA-216 defect: a chat-launched
        ``uv run hermes-orchestrator dashboard``), which
        ``hermes_process_shape`` correctly cannot tell apart from an
        occupied pane by name alone. So the exact live command
        lineage — proven on this surface's own correlated tree,
        correlation status "ok" — is sufficient by itself; ``shape_ok``
        is still computed and reported (useful diagnostic) but never
        vetoes a proven lineage.
        """

        shape = ROLE_SHAPES.get(role)
        if role != LOWER_ROLE:
            expectation = None
        elif expectation is None:
            expectation = self.lower_expectation
        shape_ok = shape is not None and shape(surface.process_names)
        correlation = correlate_surface(surface, table)
        matched = (
            lineage_matches(correlation.commands, expectation)
            if expectation is not None and correlation.status == "ok"
            else ()
        )
        lineage_proven = correlation.status == "ok" and bool(matched)
        return {
            "shape_ok": shape_ok,
            "expected_lineage": (
                expectation.display if expectation is not None else None
            ),
            "correlation": correlation.status,
            "surface_pids": list(correlation.pids),
            "lineage_matches": [line[:200] for line in matched],
            "role_proven": lineage_proven,
        }

    def console_proof(self, kind: CmuxSurfaceKind | None) -> dict[str, Any]:
        """The CONSOLE role's complete proof: a browser surface exists
        in the workspace whose URL origin equals the configured
        console origin (scheme+host+port; path may vary because the
        console's own login flow redirects to ``/login``). ``kind`` is
        ``None`` when no such surface was found at all (missing --
        needs recovery)."""

        if kind is None:
            return {
                "kind": None,
                "url": None,
                "origin_match": False,
                "role_proven": False,
            }
        origin_match = (
            kind.kind == "browser"
            and self._console_origin is not None
            and _url_origin(kind.url) == self._console_origin
        )
        return {
            "kind": kind.kind,
            "url": kind.url,
            "origin_match": origin_match,
            "role_proven": origin_match,
        }

    async def ensure(self) -> OrchestratorWorkspaceState:
        """Create, adopt, or recover the one two-pane workspace.

        Idempotent: a healthy workspace is adopted with unchanged
        identities; a dead pane process is respawned into the same
        surface; anything partial is closed and rebuilt under the
        binding's successor generation. Marker-titled workspaces the
        durable binding does not own (the create-then-crash window)
        are closed before anything else, so exactly one Orchestrator
        workspace can survive an ensure.
        """

        self._refuse_if_marked()
        binding = self._bindings.active_orchestrator()
        binding = await self._reconcile_legacy(binding)
        if binding is None:
            # INFRA-341 (acceptance item: crash after pane creation but
            # before the binding write): ``_create`` itself first scans
            # for an already-live marker-titled workspace with a
            # proven console+hermes pair and binds to it instead of
            # spawning a duplicate. Orphan cleanup runs AFTER, against
            # whatever binding just resulted, so a genuine orphan
            # (never proven) is still closed exactly as before, but the
            # crash-recoverable workspace is never in the cross-fire.
            state = await self._create(replacing=None)
            await self._close_orphans(self._bindings.get(state.binding_id))
            return state
        await self._close_orphans(binding)
        # Session identity is authoritative. Presentation drift is repaired
        # in place; an unavailable title read defers to the next owner tick.
        if not await self._identity_matches(binding):
            return await self._rebuild(
                binding, reason="orchestrator_identity_reconciled"
            )
        adopted = await self._adopt(binding)
        if adopted is not None:
            return adopted
        return await self._rebuild(binding)

    async def _rebuild(
        self,
        binding: CmuxBinding,
        *,
        reason: str = "orchestrator_workspace_rebuilt",
        target_generation: int | None = None,
    ) -> OrchestratorWorkspaceState:
        """Replace ``binding``'s workspace under its successor
        generation -- the ONE close-then-create sequence every rebuild
        path (``ensure``'s two, ``adopt_binding``) shares.

        INFRA-395 (critique C1): the successor is resolved, composed and
        validated FIRST (:meth:`_prepare_launch`). A refusal there
        raises before ``close_workspace``, so the incumbent workspace --
        and whatever Coordinator is still running in it -- is left
        exactly as it was; the daemon's owner records the typed refusal
        and retries next tick.
        """

        prepared = self._prepare_launch(
            binding, target_generation=target_generation
        )
        live = await self._port.live_workspace_uuids()
        if _contains(live, binding.workspace_uuid):
            await self._port.close_workspace(binding.workspace_uuid)
        return await self._create(
            replacing=binding, reason=reason, prepared=prepared
        )

    async def adopt_binding(
        self,
        *,
        adoption: Callable[[int], PackageAdoptionView],
        expected_generation: int | None = None,
    ) -> AdoptBindingResult:
        """Adopt a changed runtime/model/provider/prompt/profile/
        ``unattended`` binding (INFRA-393/395): the supported, EXPLICIT
        operation that makes an edited ``config/roles.yaml`` take
        effect on an already-bound Coordinator. ``ensure()`` never
        compares the bound package with the topology: a generation's
        package is frozen (``runtime.resolve_orchestrator_package``'s
        durable-generation-first contract).

        ``adoption(generation)`` is the caller's read of one
        generation's desired-versus-bound content hashes
        (``seat_packages.SeatPackageBinder.adoption_state``). It is
        evaluated HERE, against the binding this call itself reads, so
        a replayed or second call compares the generation that is
        active NOW -- never hashes a caller captured earlier.

        Contract:

        * **Entry point**: ``orchestrator-workspace adopt-binding``,
          under the workspace lifecycle fence (the daemon must be
          stopped) -- or, since INFRA-516, the active daemon itself, in
          process under the fence it holds, for a pending
          ``orchestrator_replacement`` profile rollout
          (``orchestrator_replacement.OrchestratorReplacement``; the
          daemon then exits to be relaunched onto the rebuilt
          workspace).
        * **No active binding**: ``orchestrator_unbound``, zero writes.
        * **Stale ``expected_generation``**:
          ``binding_generation_stale``, zero writes.
        * **Nothing to adopt** -- the topology resolves no package at
          all, or it resolves exactly the active generation's and no
          disagreeing prebound successor exists: ``unchanged``, zero
          writes. This is also what a REPLAY after a completed
          adoption returns. ``adoption`` reports an UNRESOLVABLE
          desired package the same way it reports an unconfigured one
          (a ``None`` hash: ``SeatPackageBinder.adoption_state`` never
          lets a report break a live seat), so the two are separated
          here by the same zero-write ``package_previewer`` the
          preflight below uses, asked for the desired resolution
          (``generation=None``) rather than a generation's -- ``None``
          only for a genuinely unconfigured orchestrator, otherwise the
          typed ``orchestrator_package_unbound`` refusal. Without that
          step the one case ``roles status`` reports as ``binding_drift``
          answered ``unchanged`` and exit 0 (INFRA-395 correction
          5688ee45, packet 1).
        * **Target generation**: normally N+1. A successor generation
          that is already prebound (the write-ahead row of an
          interrupted or refused rebuild) to a package OTHER than the
          desired one was never launched and would launch the wrong
          thing, so it is stepped over: the target is the first
          generation above N that is unbound or prebound to exactly
          the desired package (``skipped_generations`` reports the
          rest). This is the supported way out of a successor prebound
          with an unlaunchable or abandoned package, including when
          the active generation already matches the topology.
        * **Preflight, zero-write**: the target's package is previewed
          with no store/binding/file write (``package_previewer``) and
          its exact command composed and validated by the port's own
          validator. A refusal is a typed :class:`WorkspaceRefused`
          with NOTHING written and the incumbent untouched.
        * **Rebuild**: the target's package is bound write-ahead and
          composed for real, still before anything is closed; then the
          incumbent workspace is closed (only if live), the successor
          workspace created, and the binding replaced N -> target in
          one transaction, reason ``orchestrator_binding_adopted``.
        * **Crash recovery**: after the write-ahead bind, a replay
          finds the target prebound to the desired hash and reuses it;
          after the close, the replay skips the close (not live) and
          creates; after the create but before the replace, the unbound
          marker workspace is closed as an orphan first
          (``_close_orphans``) so exactly one Coordinator workspace
          survives; after the replace, the replay is ``unchanged``.
        * **Competing adopter**: excluded by the fence. Should the
          active binding nevertheless change underneath this call, the
          binding ledger's own compare-and-set refuses the replace and
          this reports ``binding_generation_stale``.
        """

        self._refuse_if_marked()
        binding = self._bindings.active_orchestrator()
        if binding is None:
            raise WorkspaceRefused(
                "no active orchestrator binding to adopt a changed "
                "binding onto; run 'orchestrator-workspace ensure' "
                "first",
                reason="orchestrator_unbound",
            )
        if (
            expected_generation is not None
            and expected_generation != binding.generation
        ):
            raise WorkspaceRefused(
                f"expected generation {expected_generation} but the "
                f"active orchestrator generation is {binding.generation}",
                reason="binding_generation_stale",
            )
        current = adoption(binding.generation)
        desired = current.desired_content_hash
        unchanged = AdoptBindingResult(
            outcome="unchanged",
            generation=binding.generation,
            workspace_uuid=binding.workspace_uuid,
            binding_id=binding.binding_id,
        )
        if desired is None:
            # Unresolvable, or nothing configured at all? Only the
            # previewer can tell, and it writes nothing either way.
            # Asked for the DESIRED resolution (``None``), never for a
            # generation: a successor already prebound by an
            # interrupted rebuild would otherwise answer from its
            # frozen snapshot and reopen the exit-0 silent success
            # (critique 5eeaada8 MINOR-2).
            if self._package_previewer is not None:
                self._package_previewer(None)
            return unchanged
        target = binding.generation + 1
        skipped: list[int] = []
        while True:
            prebound = adoption(target).delivered_content_hash
            if prebound is None or prebound == desired:
                break
            skipped.append(target)
            target += 1
            if len(skipped) > _MAX_SKIPPED_GENERATIONS:
                raise WorkspaceRefused(
                    f"more than {_MAX_SKIPPED_GENERATIONS} prebound "
                    "orchestrator generations disagree with the current "
                    "topology; refusing to step over them",
                    reason="orchestrator_prebound_generations_exhausted",
                )
        if desired == current.delivered_content_hash and not skipped:
            return unchanged

        # Zero-write preflight: compose and validate exactly what the
        # target generation WOULD launch. Raises before any bind, close
        # or create.
        if self._package_previewer is not None:
            self._compose(
                self._package_previewer(target), require_materialized=False
            )

        # A marker workspace no binding owns (a crash between a previous
        # adoption's create and its replace) is closed first, so the
        # rebuild below can never leave two Coordinator workspaces.
        await self._close_orphans(binding)
        still_active = self._bindings.active_orchestrator()
        if still_active is None or still_active.binding_id != binding.binding_id:
            raise WorkspaceRefused(
                "the active orchestrator binding changed while this "
                "adoption was being prepared",
                reason="binding_generation_stale",
            )
        try:
            state = await self._rebuild(
                binding,
                reason=(
                    "orchestrator_binding_adopted"
                    if not skipped
                    else "orchestrator_binding_adopted_past_prebound_"
                    + "_".join(str(generation) for generation in skipped)
                ),
                target_generation=target,
            )
        except (CmuxBindingConflict, sqlite3.IntegrityError) as error:
            raise WorkspaceRefused(
                "the active orchestrator binding was replaced by a "
                f"competing mutation: {error}",
                reason="binding_generation_stale",
            ) from error
        return AdoptBindingResult(
            outcome="rebuilt",
            generation=state.generation,
            workspace_uuid=state.workspace_uuid,
            binding_id=state.binding_id,
            skipped_generations=tuple(skipped),
        )

    async def _identity_matches(self, binding: CmuxBinding) -> bool:
        """Reconcile presentation without replacing a matching session.

        The durable workspace UUID and session name identify the owner.
        A missing/different session still requires the existing fenced
        rebuild. A title is mutable presentation: repair it on the bound
        workspace and verify the result, never use it to kill a live turn.
        Inconclusive metadata defers to the owner's next bounded tick.
        """

        if binding.session_id is None or binding.session_id != self._session_name:
            return False
        live = await self._port.live_workspace_uuids()
        if not _contains(live, binding.workspace_uuid):
            # Not live at all (fully closed/missing): the ordinary
            # "not adopted -> rebuild" path below already handles a
            # dead/missing workspace correctly (a plain rebuild, not a
            # reconciliation), and a title read against a workspace
            # that no longer exists proves nothing about identity
            # either way.
            return True
        actual_title = await self._port.workspace_title(binding.workspace_uuid)
        expected_title = f"{self._title} {self._marker}"
        if actual_title is None:
            raise WorkspaceRefused(
                f"workspace {binding.workspace_uuid} title unavailable; "
                f"expected {expected_title!r}; retrying without replacement"
            )
        if actual_title != expected_title:
            logging.getLogger(__name__).warning(
                "Repairing workspace %s title in place: actual=%r expected=%r "
                "session=%s generation=%s",
                binding.workspace_uuid, actual_title, expected_title,
                binding.session_id, binding.generation,
            )
            await self._port.rename_workspace(binding.workspace_uuid, expected_title)
            observed_title = await self._port.workspace_title(binding.workspace_uuid)
            if observed_title != expected_title:
                raise WorkspaceRefused(
                    f"workspace {binding.workspace_uuid} title repair unconfirmed: "
                    f"before={actual_title!r}, expected={expected_title!r}, "
                    f"observed={observed_title!r}; retrying without replacement"
                )
        return True

    async def _reconcile_legacy(
        self, binding: CmuxBinding | None
    ) -> CmuxBinding | None:
        """Deterministic handling of retired unnamespaced markers.

        A legacy bearer whose workspace is the one bound in THIS state
        directory's own database migrates: its title is renamed to the
        namespaced token and the migration is journaled through
        ``replace()`` (same surfaces, successor generation). Every
        other legacy bearer — production seen from an isolated
        database included — is ignored entirely: refused for adoption
        AND for cleanup, recorded visibly on the returned state.
        """

        legacy = await self._port.find_workspace_uuids(
            title_marker=self._legacy_marker
        )
        ignored: list[str] = []
        migrated = binding
        for workspace_uuid in sorted(legacy):
            if (
                binding is not None
                and workspace_uuid.lower()
                == binding.workspace_uuid.lower()
            ):
                await self._port.rename_workspace(
                    workspace_uuid, f"{self._title} {self._marker}"
                )
                migrated = self._bindings.replace(
                    binding.binding_id,
                    binding.ref,
                    reason="orchestrator_marker_namespace_migrated",
                )
            else:
                ignored.append(workspace_uuid)
        self._last_ignored_legacy = tuple(ignored)
        return migrated

    def _refuse_if_marked(self) -> None:
        """Fail closed inside a marked Orchestrator pane.

        INFRA-395 correction 5688ee45, packet 2: the refusal carries
        its own reason code, so the CLI reports
        ``orchestrator_pane_marked`` instead of its untyped fallback.
        It is read by the Coordinator session it refuses, so it names
        that session's only action -- report the drift, raise an
        operator decision -- and instructs nothing else. Stopping the
        daemon is part of the OPERATOR's procedure and is documented
        where the operator reads it (critique 5eeaada8 MINOR-1):
        ``docs/operations/role-runtime-switch.md`` (see "The
        Orchestrator role is not reconciled"). Naming it here invited
        the refused session to do it.
        """

        if self._inside_marked_pane:
            raise WorkspaceRefused(
                "this process runs inside a marked Orchestrator pane; "
                "only the outside lock-holding daemon may own the "
                "workspace lifecycle. Report the drift and raise it as "
                "an operator decision; the operator procedure for "
                "running this from outside this pane is in "
                "docs/operations/role-runtime-switch.md",
                reason="orchestrator_pane_marked",
            )

    async def close(self) -> tuple[str, ...]:
        """Tear down the workspace and retire its durable binding."""

        self._refuse_if_marked()
        binding = self._bindings.active_orchestrator()
        marked = await self._port.find_workspace_uuids(
            title_marker=self._marker
        )
        live = await self._port.live_workspace_uuids()
        targets = {uuid.lower(): uuid for uuid in marked}
        if binding is not None:
            targets.setdefault(
                binding.workspace_uuid.lower(), binding.workspace_uuid
            )
        closed: list[str] = []
        for workspace_uuid in sorted(targets.values()):
            if _contains(live, workspace_uuid):
                await self._port.close_workspace(workspace_uuid)
                closed.append(workspace_uuid)
        if binding is not None:
            self._bindings.mark_closed(
                binding.binding_id,
                reason="orchestrator_workspace_teardown",
            )
        return tuple(closed)

    async def _live_unbound_console_browsers(
        self, binding: CmuxBinding
    ) -> list[CmuxSurfaceKind]:
        """Already-live browser surfaces in the bound workspace, at the
        configured console origin, that this binding does NOT already
        name -- candidates :meth:`_restore_console` adopts instead of
        opening a duplicate pane: an orphan a crash left behind between
        a prior open and its rebind, or (rarer) an operator's own
        matching tab. Never guessed from screen content -- cmux's own
        structured per-surface type/URL listing only."""

        kinds = await self._port.workspace_surfaces(binding.workspace_uuid)
        bound_key = binding.surface_uuid.lower()
        return [
            row
            for row in kinds
            if row.kind == "browser"
            and row.surface_uuid.lower() != bound_key
            and self._console_origin is not None
            and _url_origin(row.url) == self._console_origin
        ]

    async def _restore_console(
        self, binding: CmuxBinding, *, reason: str
    ) -> tuple[CmuxSurfaceRef, CmuxBinding]:
        """Recover the console role into the SAME workspace -- the
        shared tail of every console-recovery path (missing,
        wrong-origin, legacy-terminal migration). Never touches the
        coordinator pane; the caller must close whatever the OLD bound
        surface was, when appropriate, only AFTER this returns.

        INFRA-341 Sol correction a2dcdd61 packet 3: the evidenced
        defect -- forcing ``rebind_surface`` to raise right after
        ``open_console_surface`` had already succeeded left the new
        browser live while the durable binding still named the
        closed/replaced surface, so the NEXT ensure opened yet another
        one, leaving two console panes at the origin. The external
        cmux mutation is never trusted to be atomic with the durable
        write (Sol: never rely on the SQLite transaction for that), so
        recovery is now two-phase, checked BEFORE opening anything:

        1. Scan the workspace, fresh, for an already-live browser at
           the configured console origin this binding does not
           already name (:meth:`_live_unbound_console_browsers`) --
           exactly what a crash between a prior open and its rebind
           leaves behind:

           * exactly one -> adopted: rebound with NO cmux mutation at
             all, and whatever open-intent effect this exact
             binding+generation may have pending is completed in the
             SAME transaction as the rebind;
           * more than one -> refused deterministically
             (:class:`WorkspaceRefused`, naming every candidate) --
             nothing is ever opened or closed; never guess which one
             is the real console.

        2. None found -> a durable open-intent effect
           (``external_effects``, adapter ``orchestrator_console``) is
           journaled BEFORE the cmux open, the pane is opened, and the
           binding is rebound to it with that SAME effect completed in
           the SAME transaction as the rebind. A crash after the open
           but before the rebind commits leaves the effect ``pending``
           and an orphan browser in the workspace -- exactly what step
           1 finds and adopts on the very next call, so no replay ever
           opens a second pane.
        """

        adoptable = await self._live_unbound_console_browsers(binding)
        if len(adoptable) > 1:
            names = ", ".join(sorted(row.surface_uuid for row in adoptable))
            raise WorkspaceRefused(
                "multiple unbound browser surfaces at the console "
                f"origin in workspace {binding.workspace_uuid}: {names}; "
                "refusing to guess which is the real console -- "
                "nothing opened or closed",
                reason="orchestrator_console_ambiguous_unbound_browsers",
            )
        effect_id = _console_effect_id(binding)
        if adoptable:
            new_ref = CmuxSurfaceRef(
                workspace_uuid=binding.workspace_uuid,
                surface_uuid=adoptable[0].surface_uuid,
            )

            def _complete_adopted(connection: Any) -> None:
                _complete_console_open_effect_in(
                    connection,
                    effect_id,
                    response={
                        "surface_uuid": new_ref.surface_uuid,
                        "adopted": True,
                    },
                )

            binding_row = self._bindings.rebind_surface(
                binding.binding_id,
                new_ref,
                reason=reason,
                within_transaction=_complete_adopted,
            )
            return new_ref, binding_row

        request = {
            "console_origin": self._console_origin,
            "binding_id": binding.binding_id,
            "generation": binding.generation,
        }
        with self._bindings.database.transaction() as connection:
            _begin_console_open_effect_in(
                connection,
                effect_id,
                target=binding.workspace_uuid,
                request=request,
            )
        new_ref = await self._port.open_console_surface(
            binding.workspace_uuid, console_url=self._console_url
        )

        def _complete_opened(connection: Any) -> None:
            _complete_console_open_effect_in(
                connection,
                effect_id,
                response={
                    "surface_uuid": new_ref.surface_uuid,
                    "adopted": False,
                },
            )

        binding_row = self._bindings.rebind_surface(
            binding.binding_id,
            new_ref,
            reason=reason,
            within_transaction=_complete_opened,
        )
        return new_ref, binding_row

    async def _adopt(
        self, binding: CmuxBinding
    ) -> OrchestratorWorkspaceState | None:
        """Adopt a live workspace: the bound hermes surface (proven by
        lineage exactly as before) AND a console browser surface must
        both be present -- extra unrelated/user panes are tolerated
        (INFRA-341 drops the old strict "exactly two surfaces" rule).

        Shapes for the binding's bound surface (which durably names
        "the console surface"), and in EVERY case the coordinator
        (hermes) pane and its durable session are never touched by
        this console reconciliation -- only found, by lineage, among
        the workspace's remaining surfaces:

        * a live browser surface at the console origin -- the normal
          path, nothing to do for the console role;
        * a live browser surface at the WRONG origin (an operator
          navigated it elsewhere, or the console moved) -- the bound
          surface is OURS (it is the browser pane this binding names),
          so a fresh one is restored at the configured origin exactly
          like the MISSING case below, and the OLD wrong-origin
          browser is closed only AFTER the new one is durably bound
          (INFRA-341 Sol correction a2dcdd61 packet 3: never destroy
          the current console pane before its durable replacement
          exists);
        * MISSING (an operator closed it) -- recovered in place via
          :meth:`~hermes_orchestrator.cmux.CmuxControlPort.
          open_console_surface`, rebinding the binding's surface uuid
          to the new browser surface, outcome ``"console_restored"``;
        * a LEGACY terminal (the old dashboard pane, or a bare shell)
          -- migrated: the console pane is opened/adopted and the
          binding rebound FIRST, and the old terminal is closed only
          AFTER, and only when it carries nothing else live
          (:func:`_legacy_console_pane_is_safe_to_close`) -- never
          closed first (packet 3, same reasoning) -- outcome
          ``"migrated_terminal_dashboard"``.

        None of these ever falls through to a workspace rebuild
        (which would kill the coordinator session) -- only a
        workspace with NO proven coordinator lineage anywhere among
        its remaining surfaces does, further below.
        """

        live = await self._port.live_workspace_uuids()
        if not _contains(live, binding.workspace_uuid):
            return None
        surfaces = await self._port.workspace_processes(
            binding.workspace_uuid
        )
        if not surfaces:
            return None
        kinds = await self._port.workspace_surfaces(binding.workspace_uuid)
        kind_by_uuid = {row.surface_uuid.lower(): row for row in kinds}
        bound_key = binding.surface_uuid.lower()
        bound_kind = kind_by_uuid.get(bound_key)
        bound_ref = CmuxSurfaceRef(
            workspace_uuid=binding.workspace_uuid,
            surface_uuid=binding.surface_uuid,
        )

        console_ref: CmuxSurfaceRef
        binding_row = binding
        outcome_override: str | None = None

        if bound_kind is not None and bound_kind.kind == "browser":
            if self.console_proof(bound_kind)["origin_match"]:
                console_ref = bound_ref
            else:
                # The bound surface is OURS (a browser pane) but its
                # URL origin drifted -- treated exactly like a missing
                # console: restore a fresh one at the configured
                # origin, THEN close the old wrong-origin browser
                # (packet 3: never close it first -- a refusal inside
                # ``_restore_console`` must never leave the workspace
                # with no console pane at all). Never rebuild the
                # whole workspace -- and never kill the coordinator --
                # over pane content the coordinator never touched.
                console_ref, binding_row = await self._restore_console(
                    binding, reason="orchestrator_console_restored"
                )
                await self._port.close_surface(bound_ref)
                outcome_override = "console_restored"
        elif bound_kind is None:
            # MISSING console -- an operator closed it. Recover it in
            # place, into the SAME workspace, without touching the
            # coordinator pane.
            console_ref, binding_row = await self._restore_console(
                binding, reason="orchestrator_console_restored"
            )
            outcome_override = "console_restored"
        elif bound_kind.kind == "terminal":
            # LEGACY layout: the bound surface is still an old
            # terminal (the retired dashboard entry, or a bare shell).
            # Migrate: open/adopt the console pane and rebind FIRST,
            # then close the old terminal -- ONLY when it carries
            # nothing else live -- AFTER (packet 3: never close it
            # first; a refusal inside ``_restore_console`` must never
            # have already destroyed the old pane).
            legacy_row = next(
                (
                    surface
                    for surface in surfaces
                    if surface.surface_uuid.lower() == bound_key
                ),
                None,
            )
            legacy_processes = (
                legacy_row.process_names if legacy_row is not None else ()
            )
            safe_to_close_legacy = _legacy_console_pane_is_safe_to_close(
                legacy_processes
            )
            console_ref, binding_row = await self._restore_console(
                binding, reason="orchestrator_console_migrated"
            )
            if safe_to_close_legacy:
                await self._port.close_surface(bound_ref)
            outcome_override = "migrated_terminal_dashboard"
        else:
            # Some other unrecognized surface kind bound -- ambiguous,
            # never guess.
            return None

        if outcome_override is not None:
            # A pane was just closed/opened -- re-read so the hermes
            # lineage search below sees the live layout, not a stale
            # snapshot from before the mutation.
            surfaces = await self._port.workspace_processes(
                binding.workspace_uuid
            )

        console_key = console_ref.surface_uuid.lower()
        console_row = next(
            (
                surface
                for surface in surfaces
                if surface.surface_uuid.lower() == console_key
            ),
            None,
        )
        console_pane_uuid = (
            console_row.pane_uuid.lower() if console_row is not None else None
        )
        candidates = [
            surface
            for surface in surfaces
            if surface.surface_uuid.lower() != console_key
            # Two surfaces sharing one pane is a tabbed layout, not
            # the required side-by-side console+coordinator panes.
            and surface.pane_uuid.lower() != console_pane_uuid
        ]
        if not candidates:
            return None
        table = self.observed_table()
        for surface in candidates:
            correlation_status = correlate_surface(surface, table).status
            if correlation_status in ("disappeared", "suspected_pid_reuse"):
                raise LineageCorrelationUnavailable(
                    f"the {LOWER_ROLE} pane's process correlation is "
                    f"{correlation_status}; retrying without adopting"
                )
        proven = [
            surface
            for surface in candidates
            if self.role_proof(LOWER_ROLE, surface, table)["role_proven"]
        ]
        if proven:
            lower = proven[0]
        elif len(candidates) == 1:
            lower = candidates[0]
        else:
            # No proven hermes lineage and several candidate panes
            # (extra tolerated panes AND a dead/ambiguous coordinator)
            # -- never guess which one to respawn into; the caller's
            # fallback (close + rebuild) handles this conservatively.
            return None
        lower_ref = CmuxSurfaceRef(
            workspace_uuid=binding.workspace_uuid,
            surface_uuid=lower.surface_uuid,
        )
        respawned: list[str] = []
        lower_proof = self.role_proof(LOWER_ROLE, lower, table)
        restart = (
            self._boundary_restart_due() if lower_proof["role_proven"] else None
        )
        boundary_restart = restart is not None
        if boundary_restart or not lower_proof["role_proven"]:
            await self._port.respawn_surface(lower_ref, self._respawn_command())
            respawned.append(LOWER_ROLE)
            # INFRA-571: settled only after the respawn succeeded; a
            # raising respawn leaves the request pending for a retry.
            if restart is not None and self._restart_requests is not None:
                self._restart_requests.settle(
                    restart.request_id,
                    "restarted",
                    reason="boundary_restart",
                    detail={
                        "binding_id": binding_row.binding_id,
                        "generation": binding_row.generation,
                        "surface_uuid": lower_ref.surface_uuid,
                    },
                )
            elif restart is None:
                # A fresh session started anyway; a pending request
                # must not restart it again on the next tick.
                self._discard_restart_request("crash_respawn")
            # INFRA-215 Slice A (hardening): issuing a respawn command
            # is not itself proof the hermes chat process actually
            # started -- re-prove the exact surface fresh before ever
            # treating it as a live provider session.
            lower_proof = await self._fresh_role_proof(
                binding.workspace_uuid, lower_ref, LOWER_ROLE
            )
        # INFRA-215 Slice A (Task 3; hardened per independent review of
        # d5d44af): this exact adopt/ensure just correlated (or, after
        # a respawn, RE-correlated) the lower pane's live process for
        # ``binding_row.generation`` -- the durable generation the
        # constructor's ``package`` was resolved against, never
        # re-resolved here. That lineage proof alone is still NOT a
        # provider acknowledgement (it proves argv, not that Hermes/its
        # provider acknowledged the session) -- a genuine
        # acknowledgement (:meth:`_acknowledge_session`), re-obtained
        # fresh on every adopt/respawn, is also required, and the
        # RECORDED ``session_ref`` is that provider-observed value.
        # Idempotent: an unchanged generation's repeated adopt records
        # no duplicate.
        if lower_proof["role_proven"]:
            acknowledged_session_ref = await self._acknowledge_session()
            if acknowledged_session_ref is not None:
                self._record_provider_session(
                    self._package,
                    binding_row.generation,
                    acknowledged_session_ref,
                )
        return OrchestratorWorkspaceState(
            workspace_uuid=binding.workspace_uuid,
            upper=console_ref,
            lower=lower_ref,
            binding_id=binding_row.binding_id,
            generation=binding_row.generation,
            outcome=outcome_override
            or (
                "boundary_restarted"
                if boundary_restart
                else ("recovered" if respawned else "adopted")
            ),
            respawned=tuple(respawned),
            ignored_legacy=self._last_ignored_legacy,
            # INFRA-287 correction: `ensure` only ever reaches `_adopt`
            # once `_identity_matches` has already confirmed this exact
            # binding agrees with this lifecycle's configured identity
            # -- which (correction d708e19c, packet 2) now REQUIRES
            # `binding.session_id` to be durably set and equal to
            # `self._session_name`, never `None` -- so the durable
            # binding's own `session_id` (read back from the object
            # itself) and this lifecycle's name/title are the proven
            # actual identity.
            identity_name=self._name,
            identity_session_name=(
                binding_row.session_id or self._session_name
            ),
            identity_title=self._title,
        )

    async def _fresh_role_proof(
        self, workspace_uuid: str, ref: CmuxSurfaceRef, role: str
    ) -> dict[str, Any]:
        """Re-fetch this exact surface's live processes and the host
        process table, then re-run :meth:`role_proof` against them --
        never the STALE snapshot from before a respawn. A vanished
        surface (impossible under normal cmux behavior, but never
        assumed) proves nothing.
        """

        surfaces = await self._port.workspace_processes(workspace_uuid)
        key = ref.surface_uuid.lower()
        surface = next(
            (s for s in surfaces if s.surface_uuid.lower() == key), None
        )
        if surface is None:
            return {"role_proven": False, "correlation": "disappeared"}
        table = self.observed_table()
        return self.role_proof(role, surface, table)

    def _resolve_cohort_now(self) -> tuple[str, str]:
        """The live experiment cohort this lifecycle attributes a
        launch to, resolved THIS INSTANT through the caller-supplied
        ``cohort`` callable -- the SAME source ``attribution_source.
        LiveAttributionSource`` uses -- falling back to the explicit
        ordinary/no-experiment cohort when unwired or reporting none.

        Callers never use this directly for a receipt: it exists only
        to produce ``self._cohort_snapshot``, frozen at construction
        and re-frozen only alongside a newly resolved package (see
        :meth:`_create`) -- see :attr:`_cohort_snapshot`'s own comment.
        """

        if self._cohort is not None:
            with suppress(Exception):
                resolved = self._cohort()
                if resolved is not None:
                    return resolved
        return (ORDINARY_EXPERIMENT_ID, ORDINARY_VARIANT_ID)

    async def _acknowledge_session(self) -> str | None:
        """The provider-observed sanitized session reference for this
        lifecycle's requested durable session name, or ``None``.

        INFRA-215 Slice A (hardening per independent review of
        d5d44af): local process/argv lineage correlation proves only
        that SOME process is running the requested
        ``hermes chat --continue <name>`` argv -- it does NOT prove
        Hermes (or its provider) ever acknowledged that session
        identity. This is the actual acknowledgement boundary: with no
        ``session_acknowledger`` wired, this lifecycle has no way to
        obtain that proof and returns ``None`` unconditionally (never a
        receipt from lineage alone). A wired acknowledger that raises,
        times out, or returns ``None``/an empty value is treated
        identically -- no acknowledgement, no receipt; ONLY a genuine,
        non-empty, provider-observed reference proceeds to the
        receipt (which still separately sanitizes it against the
        ``hermes_chat`` transport grammar before ever persisting it).
        """

        # INFRA-393/395 (deliverable 5; critique M1): a claude-code
        # Coordinator pane has no hermes durable session store for an
        # injected ``session_acknowledger`` to look up, and it launches
        # with ``--name``, not a caller-chosen ``--session-id``, so
        # there is no provider-side identity this process can read
        # back. What this runtime's receipt attests is therefore
        # deliberately WEAKER and labelled as such: a LAUNCH MARKER
        # (transport ``claude_code_pane``), never a provider
        # acknowledgement. See
        # :meth:`_acknowledge_claude_coordinator_marker`.
        if self._lower_runtime == "claude-code":
            return await self._acknowledge_claude_coordinator_marker()
        if self._session_acknowledger is None:
            return None
        # INFRA-215 Slice A canary finding (smoke 20260907T191618): the
        # pane command is typed and role-proven BEFORE the Hermes agent
        # has written its durable session row, so a single immediate
        # lookup misses a genuinely live session and records nothing.
        # Bounded retry: re-ask the provider store a few times over a
        # short window; every outcome other than a non-empty reference
        # is still "not acknowledged" -- the retry never invents one.
        attempts = max(1, self._acknowledge_attempts)
        delay = self._acknowledge_delay
        for attempt in range(attempts):
            try:
                acknowledged = await self._session_acknowledger(self._session_name)
            except Exception as error:
                print(
                    "session_acknowledger failed for orchestrator seat "
                    f"{self._name!r} session {self._session_name!r}: {error}",
                    file=sys.stderr,
                )
                return None
            if acknowledged:
                return acknowledged
            if attempt + 1 < attempts and delay > 0:
                await self._acknowledge_sleep(delay)
        return None

    async def _acknowledge_claude_coordinator_marker(self) -> str | None:
        """The claude-code-runtime LAUNCH MARKER (critique M1) -- not a
        provider acknowledgement.

        The caller has already proven, on the pane's own correlated
        process tree, that ``claude --name <session>`` is running
        (``role_proven``). This adds the one further local fact worth
        recording: the package that process was pointed at
        (``--append-system-prompt-file <instructions_path>``) is on
        disk, non-empty, and hashes to the generation's recorded
        ``instructions_sha256`` -- i.e. the launched file is the bound
        package's, not something rewritten underneath it. A package
        with no recorded digest proves nothing and is refused (it used
        to pass any non-empty file).

        Returns ``self._session_name`` -- the launcher-assigned
        ``--name`` that lineage proof just observed in argv. The
        receipt records it under transport ``claude_code_pane``, whose
        ``session_ref`` is documented as exactly that: a
        launcher-assigned, lineage-proven pane name, NOT a
        provider-observed session id (contrast ``hermes_chat``).
        """

        package = self._package
        if package is None or package.runtime != "claude-code":
            return None
        if package.instructions_sha256 is None:
            return None
        try:
            data = await asyncio.to_thread(package.instructions_path.read_bytes)
        except OSError:
            return None
        if not data:
            return None
        if hashlib.sha256(data).hexdigest() != package.instructions_sha256:
            return None
        return self._session_name

    def _record_provider_session(
        self, package: LaunchPackage | None, generation: int, session_ref: str
    ) -> None:
        """Best-effort provider-session receipt for the durable hermes
        chat session this lifecycle just launched or adopted with a
        bound role package, already proven live AND acknowledged by
        the provider -- never allowed to fail the caller.

        ``session_ref`` is the PROVIDER-OBSERVED reference
        :meth:`_acknowledge_session` returned -- never
        ``self._session_name`` (the caller-requested identity, which is
        not itself provider-observed). The one exception is labelled,
        not hidden (critique M1): a claude-code Coordinator pane has no
        provider-observed identity to read, so its receipt is recorded
        under transport ``claude_code_pane``, whose ``session_ref`` is
        by definition the launcher-assigned ``--name`` proven in the
        pane's own argv.
        """

        if self._provider_sessions is None or package is None:
            return
        experiment_id, variant_id = self._cohort_snapshot
        try:
            self._provider_sessions.record(
                role=package.role,
                seat_id=self._name,
                generation=generation,
                package=package,
                runtime=package.runtime,
                provider=package.provider,
                model=package.model,
                software_revision=self._software_revision,
                experiment_id=experiment_id,
                variant_id=variant_id,
                session_ref=session_ref,
                transport=(
                    "claude_code_pane"
                    if package.runtime == "claude-code"
                    else "hermes_chat"
                ),
            )
        except Exception as error:  # never fail the caller
            print(
                "provider_sessions.record failed for orchestrator "
                f"seat {self._name!r} generation {generation}: {error}",
                file=sys.stderr,
            )

    def _prepare_launch(
        self,
        replacing: CmuxBinding | None,
        *,
        target_generation: int | None = None,
    ) -> _PreparedLaunch:
        """Resolve, compose and validate the launch ``_create`` is about
        to perform -- with NO cmux effect and no change to this
        instance (critique C1/M3).

        INFRA-215 integration fix: an automatic rebuild advances the
        durable generation from ``replacing.generation`` to ``+ 1``.
        When there is no ``replacing`` row (INFRA-260 correction 4:
        this is NOT necessarily a first-ever binding -- a stale or
        retired historical orchestrator row can already exist with
        no active successor), the target is instead
        ``CmuxSurfaceBindings.next_orchestrator_generation()`` -- the
        exact same ledger-successor helper
        ``bind_orchestrator``/``replace`` below will actually commit
        to, which is ``1`` only when the ledger has no orchestrator
        row at all. Either way this is exactly the generation
        ``replace``/``bind_orchestrator`` below will actually commit.
        When a
        ``package_resolver`` is wired, THAT successor generation's own
        package is resolved/bound HERE, before the provider is ever
        launched, so the command composed below -- and the durable
        binding committed after it -- always agree on the SAME
        generation's package, never generation N's package launched
        under generation N+1's newly advanced identity.

        ``target_generation`` (``adopt_binding`` stepping over a
        disagreeing prebound successor) overrides the ledger successor;
        ``CmuxSurfaceBindings.replace`` commits that same generation.
        """

        if self._package_resolver is None:
            return _PreparedLaunch(
                package=self._package,
                command=self._launch_command(),
                env=dict(self._lower_env),
                runtime=self._lower_runtime,
                generation=None,
            )
        # INFRA-260 correction 4: ``replacing is None`` does not mean
        # this is the first-ever Orchestrator surface -- a stale or
        # retired historical row (no active surface) still counts
        # toward the ledger's next generation. Derive the
        # no-``replacing`` target from the SAME shared helper
        # ``bind_orchestrator``/``replace`` will actually commit
        # (``next_orchestrator_generation``), so the package resolved
        # here and the surface generation committed below can never
        # disagree; an empty ledger still yields ``1``.
        if target_generation is None:
            target_generation = (
                replacing.generation + 1
                if replacing is not None
                else self._bindings.next_orchestrator_generation()
            )
        resolved_package = self._package_resolver(target_generation)
        composed = self._compose(resolved_package)
        return _PreparedLaunch(
            package=resolved_package,
            command=composed.command,
            env=dict(composed.env),
            runtime=(
                resolved_package.runtime
                if resolved_package is not None
                else "hermes"
            ),
            generation=target_generation,
        )

    async def _create(
        self,
        replacing: CmuxBinding | None,
        *,
        reason: str = "orchestrator_workspace_rebuilt",
        prepared: _PreparedLaunch | None = None,
    ) -> OrchestratorWorkspaceState:
        # The launch is fully resolved, composed and validated before
        # any cmux effect (:meth:`_prepare_launch`); a rebuild path
        # prepares it BEFORE closing the incumbent and hands it in.
        if prepared is None:
            prepared = self._prepare_launch(replacing)
        lower_command = prepared.command
        resolved_package = prepared.package
        successor_expectation = self._expectation_for(
            prepared.runtime, prepared.command
        )
        if self._package_resolver is not None:
            # INFRA-215 Slice A (hardening per independent review of
            # d5d44af): the cohort is re-frozen at the SAME boundary as
            # the package it travels with -- strictly BEFORE the
            # provider launch below -- never re-resolved at the
            # acknowledgement/receipt point.
            self._cohort_snapshot = self._resolve_cohort_now()
        recovered_pair = (
            await self._recover_unbound_marker_workspace(
                successor_expectation
            )
            if replacing is None
            else None
        )
        # INFRA-571: every create path (fresh or recovered) supersedes a
        # pending boundary-restart request.
        self._discard_restart_request("workspace_created")
        if recovered_pair is not None:
            upper, lower = recovered_pair
        else:
            upper, lower = await self._port.create_console_workspace(
                title=f"{self._title} {self._marker}",
                cwd=self._repo_root,
                console_url=self._console_url,
                lower_command=lower_command,
                # Pane marker: no daemon branches on it (the supervisor
                # is never inside a pane); it identifies pane processes
                # as lifecycle-owned and arms the fail-closed
                # operator-error guard (inside_marked_pane).
                #
                # INFRA-393: the prepared launch's env layers this
                # runtime's own composer env (e.g. ``CLAUDE_CONFIG_DIR``
                # for a claude-code Coordinator pane; empty for hermes,
                # byte-identical to before) UNDER ``SEAT_ENV`` -- the
                # pane-ownership marker always wins on a hypothetical
                # key collision.
                env={
                    **prepared.env,
                    **command_names.export(SEAT_ENV_SUFFIX, self._name),
                },
                resolve_marker=self._marker,
            )
        if replacing is not None:
            binding = self._bindings.replace(
                replacing.binding_id,
                upper,
                reason=reason,
                session_id=self._session_name,
                successor_generation=prepared.generation,
            )
        else:
            binding = self._bindings.bind_orchestrator(
                upper, session_id=self._session_name
            )
        # The successor generation's own resolved package/command now
        # govern this lifecycle instance's remaining lifetime (a later
        # adopt/respawn against this SAME binding within this same
        # process) -- matching exactly what was launched above.
        # INFRA-395 (critique M3): ALL of it is committed here, only
        # after the workspace exists and its binding is durable -- a
        # failed create or replace leaves this instance describing the
        # still-active generation, never a half-switched expectation.
        self._package = resolved_package
        self._hermes_command = lower_command
        self._lower_env = dict(prepared.env)
        self._lower_runtime = prepared.runtime
        self._composition_refusal = None
        # INFRA-215 Slice A (hardening per independent review of
        # d5d44af): creating the panes is NOT a provider
        # acknowledgement by itself, and neither is local argv/process
        # lineage proof alone -- lineage only proves the requested
        # ``hermes chat --continue <name>`` argv is running, never that
        # Hermes/its provider acknowledged that session identity.
        # Recording requires BOTH: fresh lineage correlation (the same
        # proof ``_adopt`` requires) AND a genuine provider
        # acknowledgement (:meth:`_acknowledge_session`) -- the
        # RECORDED ``session_ref`` is that provider-observed value,
        # never the caller-requested ``self._session_name``.
        lower_proof = await self._fresh_role_proof(
            upper.workspace_uuid, lower, LOWER_ROLE
        )
        if lower_proof["role_proven"]:
            acknowledged_session_ref = await self._acknowledge_session()
            if acknowledged_session_ref is not None:
                self._record_provider_session(
                    resolved_package, binding.generation, acknowledged_session_ref
                )
        return OrchestratorWorkspaceState(
            workspace_uuid=upper.workspace_uuid,
            upper=upper,
            lower=lower,
            binding_id=binding.binding_id,
            generation=binding.generation,
            outcome=(
                "identity_reconciled"
                if reason == "orchestrator_identity_reconciled"
                else "created"
            ),
            respawned=(),
            ignored_legacy=self._last_ignored_legacy,
            # INFRA-287 correction: read back from the binding actually
            # committed above (its `session_id`, set to
            # `self._session_name` on both the `replace` and
            # `bind_orchestrator` branches) plus this lifecycle's own
            # name/title -- exactly what was just written into the
            # workspace's title and marker above.
            identity_name=self._name,
            identity_session_name=binding.session_id or self._session_name,
            identity_title=self._title,
        )

    async def _recover_unbound_marker_workspace(
        self,
        expectation: RoleExpectation | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef] | None:
        """A marker-titled workspace this database does not yet bind,
        but which already carries a proven console browser surface AND
        a lineage-proven hermes surface -- exactly the shape a crash
        between :meth:`~hermes_orchestrator.cmux.CmuxControlPort.
        create_console_workspace` and the durable bind write leaves
        behind. Recovered by binding to it directly, never by creating
        a duplicate. A marker-titled workspace that does NOT prove
        this shape (a stale/garbage-titled orphan, coincidentally
        marker-titled -- e.g. a lone leftover shell) does not match
        here; :meth:`_close_orphans` still closes it, unchanged.
        """

        candidates = await self._port.find_workspace_uuids(
            title_marker=self._marker
        )
        if not candidates:
            return None
        table = self.observed_table()
        for workspace_uuid in sorted(candidates):
            try:
                surfaces = await self._port.workspace_processes(
                    workspace_uuid
                )
                kinds = await self._port.workspace_surfaces(workspace_uuid)
            except CmuxError:
                continue
            if not surfaces:
                continue
            console_kind = next(
                (
                    row
                    for row in kinds
                    if self.console_proof(row)["origin_match"]
                ),
                None,
            )
            if console_kind is None:
                continue
            console_key = console_kind.surface_uuid.lower()
            hermes_candidate = next(
                (
                    surface
                    for surface in surfaces
                    if surface.surface_uuid.lower() != console_key
                    and self.role_proof(
                        LOWER_ROLE, surface, table, expectation=expectation
                    )["role_proven"]
                ),
                None,
            )
            if hermes_candidate is None:
                continue
            return (
                CmuxSurfaceRef(
                    workspace_uuid=workspace_uuid,
                    surface_uuid=console_kind.surface_uuid,
                ),
                CmuxSurfaceRef(
                    workspace_uuid=workspace_uuid,
                    surface_uuid=hermes_candidate.surface_uuid,
                ),
            )
        return None

    async def _close_orphans(self, binding: CmuxBinding | None) -> None:
        marked = await self._port.find_workspace_uuids(
            title_marker=self._marker
        )
        owned = binding.workspace_uuid.lower() if binding else None
        for workspace_uuid in sorted(marked):
            if workspace_uuid.lower() == owned:
                continue
            await self._port.close_workspace(workspace_uuid)


async def inspect_workspace(
    lifecycle: OrchestratorWorkspaceLifecycle,
    state: OrchestratorWorkspaceState,
) -> dict[str, Any]:
    """One structural inspection: panes, identities, per-role proof.

    The LOWER (hermes) row carries the full surface-bound lineage
    evidence (cmux name-tree shape verdict, correlated PIDs and
    correlation status, expected argv lineage, matched command lines
    -- Sol K2/L1). The CONSOLE row carries its surface kind/URL and
    whether that URL's origin matches the configured console origin
    (INFRA-341: a browser surface has no process lineage to prove).
    """

    port = lifecycle.port
    surfaces = await port.workspace_processes(state.workspace_uuid)
    kinds = await port.workspace_surfaces(state.workspace_uuid)
    kind_by_uuid = {row.surface_uuid.lower(): row for row in kinds}
    table = lifecycle.observed_table()
    console_key = state.upper.surface_uuid.lower()
    lower_key = state.lower.surface_uuid.lower()
    rows = []
    for surface in surfaces:
        key = surface.surface_uuid.lower()
        kind = kind_by_uuid.get(key)
        if key == console_key:
            role = CONSOLE_ROLE
            proof = lifecycle.console_proof(kind)
        elif key == lower_key:
            role = LOWER_ROLE
            proof = lifecycle.role_proof(role, surface, table)
        else:
            role = "unexpected"
            proof = {"role_proven": False}
        rows.append(
            {
                "role": role,
                "pane_uuid": surface.pane_uuid,
                "surface_uuid": surface.surface_uuid,
                "process_names": list(surface.process_names),
                "process_ids": list(surface.process_ids),
                "kind": kind.kind if kind is not None else None,
                "url": kind.url if kind is not None else None,
                **proof,
            }
        )
    pane_uuids = {surface.pane_uuid.lower() for surface in surfaces}
    both_panes_present = any(
        row["role"] == CONSOLE_ROLE for row in rows
    ) and any(row["role"] == LOWER_ROLE for row in rows)
    both_roles_proven = both_panes_present and all(
        row["role_proven"]
        for row in rows
        if row["role"] in (CONSOLE_ROLE, LOWER_ROLE)
    )
    return {
        "pane_count": len(surfaces),
        "distinct_panes": len(pane_uuids),
        "surfaces": rows,
        "both_panes_present": both_panes_present,
        "both_roles_proven": both_roles_proven,
    }


async def _screen_evidence(
    port: OrchestratorWorkspacePort,
    state: OrchestratorWorkspaceState,
    *,
    lines: int,
    keep: int = 6,
) -> dict[str, list[str]]:
    """Read-only screen evidence for the coordinator (hermes) pane
    only -- INFRA-341 drops the upper-lineage screen clause entirely
    since a browser surface's screen is not terminal text; the
    console's own type+origin proof (:meth:`OrchestratorWorkspaceLifecycle.
    console_proof`) is the console's evidence instead.
    """

    screen = await port.read_screen(state.lower, lines=lines)
    trimmed = [
        line.rstrip()[:160] for line in screen.splitlines() if line.strip()
    ]
    return {LOWER_ROLE: trimmed[-keep:]}


async def run_smoke(
    owner: OrchestratorWorkspaceOwner,
    *,
    settle_seconds: float = 0.0,
    screen_lines: int = 40,
) -> dict[str, Any]:
    """Drive the production ownership topology and return evidence.

    Sol K1: the smoke exercises the exact path production runs — the
    owner's ``start()``/``tick()`` reconciliation, not a standalone
    lifecycle call — so the evidence proves the owner-driven topology:
    start → verify both side-by-side panes with command-specific role proof
    (typed metadata twice for identity stability, plus read-only
    screen evidence) → restart-recovery (close the workspace
    externally, tick again) → teardown through the owner. An owner
    that absorbs a failure fails the smoke loudly here instead.
    """

    lifecycle = owner.lifecycle
    port = lifecycle.port
    # Sol packet 21a9edaf, test 5: record every workspace that already
    # lives on the shared cmux before this smoke touches anything —
    # the production Orchestrator included — so the receipt itself can
    # prove isolated teardown removed only the smoke workspace.
    preexisting_live = await port.live_workspace_uuids()
    preexisting_legacy = await port.find_workspace_uuids(
        title_marker=lifecycle.legacy_marker
    )
    preexisting_own_marker = await port.find_workspace_uuids(
        title_marker=lifecycle.marker
    )
    foreign_preexisting = sorted(
        workspace_uuid
        for workspace_uuid in preexisting_live
        if not _contains(preexisting_own_marker, workspace_uuid)
    )
    first = await owner.start()
    if first is None:
        raise WorkspaceRefused(
            f"the owner could not ensure the workspace: {owner.last_error}"
        )
    if settle_seconds > 0:
        await asyncio.sleep(settle_seconds)
    inspection = await inspect_workspace(lifecycle, first)
    inspection_again = await inspect_workspace(lifecycle, first)
    stable_identities = _identities(inspection) == _identities(
        inspection_again
    )
    screens = await _screen_evidence(port, first, lines=screen_lines)

    await port.close_workspace(first.workspace_uuid)
    second = await owner.tick()
    if second is None:
        raise WorkspaceRefused(
            f"the owner could not recover the workspace: {owner.last_error}"
        )
    if settle_seconds > 0:
        await asyncio.sleep(settle_seconds)
    recovery_inspection = await inspect_workspace(lifecycle, second)

    closed = await owner.teardown()
    remaining = await port.live_workspace_uuids()
    survivors = {found.lower() for found in remaining}
    preexisting_untouched = all(
        workspace_uuid.lower() in survivors
        for workspace_uuid in foreign_preexisting
    )
    evidence: dict[str, Any] = {
        "marker": lifecycle.marker,
        "stack_direction": STACK_DIRECTION,
        "topology": "owner-driven",
        "console_url": lifecycle.console_url,
        "hermes_command": lifecycle.hermes_command,
        "role_expectations": {
            LOWER_ROLE: lifecycle.lower_expectation.display,
        },
        "first_ensure": first.payload(),
        "inspection": inspection,
        "stable_identities": stable_identities,
        "screens": screens,
        "restart_recovery": {
            "ensure": second.payload(),
            "inspection": recovery_inspection,
            "workspace_replaced": (
                second.workspace_uuid.lower()
                != first.workspace_uuid.lower()
            ),
            "generation_advanced": second.generation > first.generation,
        },
        "teardown": {
            "closed_workspaces": list(closed),
            "workspace_remains": _contains(
                remaining, second.workspace_uuid
            ),
        },
        "preexisting": {
            "workspaces": foreign_preexisting,
            "legacy_marker_workspaces": sorted(preexisting_legacy),
            "survived_untouched": preexisting_untouched,
        },
    }
    evidence["passed"] = smoke_passed(evidence)
    return evidence


def smoke_passed(evidence: dict[str, Any]) -> bool:
    """The complete smoke pass condition (Sol packet 3).

    Every clause is mandatory: both side-by-side panes with both role
    identities proven on the first ensure AND after restart recovery,
    stable identities across inspections, an actual workspace
    replacement with an advanced binding generation, a confirmed
    teardown, AND every pre-existing foreign workspace on the shared
    cmux surviving untouched (Sol 21a9edaf: an isolated smoke that
    disturbs anything it does not own — the production Orchestrator
    workspace included — fails). A smoke that adopts instead of
    rebuilding, or proves processes without their role identities,
    fails.
    """

    inspection = evidence["inspection"]
    recovery = evidence["restart_recovery"]
    return bool(
        inspection["both_panes_present"]
        and inspection["both_roles_proven"]
        and evidence["stable_identities"]
        and recovery["inspection"]["both_panes_present"]
        and recovery["inspection"]["both_roles_proven"]
        and recovery["workspace_replaced"]
        and recovery["generation_advanced"]
        and not evidence["teardown"]["workspace_remains"]
        and evidence["preexisting"]["survived_untouched"]
    )


def _identities(inspection: dict[str, Any]) -> list[tuple[str, str, str]]:
    """The inspection's identity projection: roles and exact UUIDs only.

    Process trees legitimately churn between two inspections of a live
    workspace; pane and surface identities must not.
    """

    return [
        (
            str(row["role"]),
            str(row["pane_uuid"]).lower(),
            str(row["surface_uuid"]).lower(),
        )
        for row in inspection["surfaces"]
    ]


def _contains(uuids: frozenset[str], workspace_uuid: str) -> bool:
    lowered = workspace_uuid.lower()
    return any(found.lower() == lowered for found in uuids)


def _format_wait_seconds(wait_seconds: float) -> str:
    """``60.0`` -> ``"60"``; a genuinely fractional wait keeps its
    digits (``0.5`` -> ``"0.5"``) -- cosmetic only, never parsed back."""

    if wait_seconds == int(wait_seconds):
        return str(int(wait_seconds))
    return f"{wait_seconds:g}"


def _focus_coordinator_surface_uuid(
    kinds: Sequence[CmuxSurfaceKind], console_surface_uuid: str
) -> str | None:
    """The one OTHER live surface in the workspace, never guessed.

    Read-only best-effort identification for ``focus``'s own JSON
    proof -- never used to decide any mutation. Surfaces sharing the
    console's own pane (a tabbed layout) are excluded exactly like
    :meth:`OrchestratorWorkspaceLifecycle._adopt`'s own candidate
    filter; zero or more than one remaining candidate is reported as
    unknown (``None``) rather than guessed.
    """

    console_key = console_surface_uuid.lower()
    console_row = next(
        (row for row in kinds if row.surface_uuid.lower() == console_key),
        None,
    )
    console_pane = (
        console_row.pane_uuid.lower() if console_row is not None else None
    )
    candidates = [
        row
        for row in kinds
        if row.surface_uuid.lower() != console_key
        and row.pane_uuid.lower() != console_pane
    ]
    if len(candidates) != 1:
        return None
    return candidates[0].surface_uuid


async def _console_layout_ready(
    port: OrchestratorWorkspacePort,
    binding: CmuxBinding,
    console_url: str,
) -> tuple[bool, str | None]:
    """Whether ``binding``'s live workspace already shows the
    COMPLETE daemon-owned layout -- the one proof
    :func:`focus_orchestrator_workspace` requires before it ever
    focuses or reports success (INFRA-341 Sol correction 5f9650ac
    packet 1: closing the bound console while the workspace/binding
    stayed live used to be reported ``focused=true`` anyway, and
    ``focus_workspace`` was called before any of this was checked).

    Read-only: never mutates cmux, never rebinds or recreates
    anything -- reconciling a partial/stale layout is the DAEMON's
    own job (:meth:`OrchestratorWorkspaceOwner.tick`), never this
    read path's. Ready only when BOTH hold, from the SAME fresh
    structured listing:

    * the binding's own ``surface_uuid`` is still live in the
      workspace as a ``"browser"`` surface whose URL origin matches
      ``console_url``'s origin (scheme+host+port -- the console's own
      login flow redirects to ``/login``, so only the origin is ever
      compared, never the full URL) -- the same check
      :meth:`OrchestratorWorkspaceLifecycle.console_proof` makes,
      applied here without needing a lifecycle instance;
    * a distinct coordinator surface exists
      (:func:`_focus_coordinator_surface_uuid` -- the SAME single-
      remaining-surface rule the returned proof already uses, so
      "ready" and "the proof this function later reports" can never
      disagree).

    Returns ``(True, None)`` when ready, else ``(False, reason)`` with
    a stable, specific reason (console missing, wrong surface kind,
    wrong origin, or no distinct coordinator) -- a caller that
    exhausts its wait reports exactly what never arrived instead of a
    generic refusal.
    """

    origin = _url_origin(console_url)
    kinds = await port.workspace_surfaces(binding.workspace_uuid)
    console_key = binding.surface_uuid.lower()
    console_kind = next(
        (row for row in kinds if row.surface_uuid.lower() == console_key),
        None,
    )
    if console_kind is None:
        return (
            False,
            "bound console surface is missing from the live workspace",
        )
    if console_kind.kind != "browser":
        return False, "bound console surface is not a browser surface"
    if origin is None or _url_origin(console_kind.url) != origin:
        return (
            False,
            "bound console surface is not at the configured console origin",
        )
    if _focus_coordinator_surface_uuid(kinds, binding.surface_uuid) is None:
        return False, "no distinct coordinator surface in the live workspace"
    return True, None


async def focus_orchestrator_workspace(
    *,
    port: OrchestratorWorkspacePort,
    bindings: CmuxSurfaceBindings,
    wait_seconds: float = 60.0,
    poll_interval: float = 0.5,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    clock: Callable[[], float] | None = None,
    console_url: str | None = None,
) -> dict[str, Any]:
    """Focus the daemon's own committed, live orchestrator workspace.

    INFRA-341 Sol correction a2dcdd61 packet 1 (Critical): the rendered
    launcher execs ``hermes-bootstrap orchestrator-workspace ensure
    --focus`` against a healthy running daemon, and ``ensure`` takes
    :func:`~hermes_orchestrator.runtime.acquire_workspace_fence` --
    the SAME non-blocking flock the daemon holds for its whole
    lifetime -- so that invocation deterministically fails with
    ``workspace lifecycle fence is held``. This is the non-mutating
    replacement the launcher calls instead: it NEVER takes the fence
    and performs no cmux mutation other than the final
    :meth:`~hermes_orchestrator.cmux.CmuxControlPort.focus_workspace`
    call.

    It reads the durable ``cmux_surface_bindings`` orchestrator row
    (:meth:`CmuxSurfaceBindings.active_orchestrator` -- the exact read
    ``ensure()`` itself starts from) and verifies the bound workspace
    is actually live (``live_workspace_uuids``) before ever focusing
    it -- a stale/closed binding is never focused. When no committed
    live binding exists yet (a fresh daemon startup, or a rebuild
    mid-flight), it polls that same durable read every
    ``poll_interval`` seconds, waiting for the daemon's OWN
    reconciliation (its startup ``OrchestratorWorkspaceOwner.start()``
    call, or a later maintenance ``tick()``) to commit one, until
    ``wait_seconds`` elapses -- then refuses with a stable error
    rather than guessing or creating anything itself.

    Sol correction 5f9650ac packet 1 (Critical): a live binding is no
    longer sufficient by itself. Before ever focusing or reporting
    success, :func:`_console_layout_ready` must additionally prove the
    bound console surface is a LIVE browser at the configured console
    origin AND a distinct coordinator surface exists in that SAME
    workspace -- a partial or stale layout (the operator closed the
    console, navigated it elsewhere, or nothing else remains to be the
    coordinator) stays in the SAME polling loop, waiting for the
    daemon's own reconciliation to repair it, exactly like a missing
    binding. This function never fixes the layout itself -- it only
    ever reads and, once complete, focuses.

    Repeated/concurrent calls create nothing: every call is a pure
    read (plus the final focus) of whatever the daemon has already
    committed, so calling this any number of times in a row can never
    produce a second workspace, console, or coordinator surface.
    """

    sleep_fn = sleep or asyncio.sleep
    clock_fn = clock or time.monotonic
    resolved_console_url = console_url or default_console_url()
    deadline = clock_fn() + wait_seconds
    reason = "no live orchestrator workspace binding"
    while True:
        binding = bindings.active_orchestrator()
        if binding is not None:
            live = await port.live_workspace_uuids()
            if _contains(live, binding.workspace_uuid):
                ready, layout_reason = await _console_layout_ready(
                    port, binding, resolved_console_url
                )
                if ready:
                    await port.focus_workspace(binding.workspace_uuid)
                    kinds = await port.workspace_surfaces(
                        binding.workspace_uuid
                    )
                    coordinator = _focus_coordinator_surface_uuid(
                        kinds, binding.surface_uuid
                    )
                    return {
                        "workspace_uuid": binding.workspace_uuid,
                        "console_surface_uuid": binding.surface_uuid,
                        "coordinator_surface_uuid": coordinator,
                        "generation": binding.generation,
                        "focused": True,
                    }
                reason = layout_reason or reason
        if clock_fn() >= deadline:
            return {
                "error": (
                    f"{reason} after {_format_wait_seconds(wait_seconds)}s"
                )
            }
        await sleep_fn(poll_interval)


class OrchestratorWorkspaceOwner:
    """The one stable lifecycle owner driven by the daemon.

    Sol packet 1: the daemon composes exactly one owner (runtime.py,
    Optional=None as usual), calls :meth:`start` once at startup so
    the workspace is ensured autonomously — no manual CLI — and calls
    :meth:`tick` from the exception-suppressed maintenance slot as the
    bounded reconciliation cadence. Every reconciliation is one
    ``ensure()``: adopt a healthy workspace unchanged, respawn a dead
    or wrong-role pane process in place, rebuild a dead or partial
    workspace under the successor generation. Ownership is singular by
    construction (Sol K1): the owner lives only inside the one
    lock-holding daemon, the upper pane runs the lock-free read-only
    dashboard entry, and a lifecycle marked as running inside a pane
    refuses everything. The owner adds determinism at the edges: cmux
    failures and refusals are absorbed and recorded (the daemon never
    crashes over terminal visibility), and :meth:`stop` /
    :meth:`teardown` end reconciliation permanently so a stopping
    daemon cannot recreate what it just tore down.
    """

    def __init__(self, lifecycle: OrchestratorWorkspaceLifecycle) -> None:
        self._lifecycle = lifecycle
        self._stopped = False
        self.ensures = 0
        self.last_state: OrchestratorWorkspaceState | None = None
        self.last_error: str | None = None

    @property
    def lifecycle(self) -> OrchestratorWorkspaceLifecycle:
        return self._lifecycle

    @property
    def stopped(self) -> bool:
        return self._stopped

    async def start(self) -> OrchestratorWorkspaceState | None:
        """Ensure the workspace once at daemon startup."""

        return await self._reconcile()

    async def tick(self) -> OrchestratorWorkspaceState | None:
        """One bounded maintenance reconciliation; no-op once stopped."""

        return await self._reconcile()

    async def _reconcile(self) -> OrchestratorWorkspaceState | None:
        if self._stopped:
            return None
        try:
            state = await self._lifecycle.ensure()
        except (CmuxError, WorkspaceRefused) as error:
            # Bounded: visibility failures are recorded, never raised
            # into the daemon; durable state is untouched and the next
            # cadence retries from scratch.
            self.last_error = f"{type(error).__name__}: {error}"
            return None
        except (ValueError, CmuxBindingConflict) as error:
            # INFRA-395 (critique C1): the port's own refusals
            # (``RespawnCommandRefused``/``ConsoleUrlRefused``) are
            # ``ValueError``s and a lost binding compare-and-set is a
            # ``CmuxBindingConflict`` -- neither is a ``CmuxError``. One
            # escaping here would abort the daemon's startup
            # (``start()`` is unguarded) or, from the suppressed
            # maintenance slot, silently skip every step scheduled
            # after the workspace tick. Recorded as a typed diagnostic
            # instead; the next cadence retries from scratch.
            self.last_error = (
                f"workspace_reconcile_refused: {type(error).__name__}: {error}"
            )
            print(
                f"orchestrator workspace reconcile refused: {self.last_error}",
                file=sys.stderr,
            )
            return None
        self.ensures += 1
        self.last_state = state
        self.last_error = None
        return state

    def stop(self) -> None:
        """Stop reconciliation deterministically; ticks become no-ops."""

        self._stopped = True

    async def teardown(self) -> tuple[str, ...]:
        """Stop reconciliation, then close the workspace and binding.

        Stopping first makes teardown deterministic: no concurrent or
        subsequent tick can recreate the workspace this call closes.
        """

        self.stop()
        return await self._lifecycle.close()


def evidence_document(
    evidence: dict[str, Any],
    *,
    source_sha: str,
    invocation: Sequence[str],
    captured_at: str,
) -> dict[str, Any]:
    """Bind one smoke run into a digest-sealed evidence document.

    Sol packet 3: the document carries the exact source revision the
    smoke ran from, the exact CLI invocation, and the complete smoke
    evidence (workspace/pane identities, generations, per-role process
    metadata, teardown result), sealed with a sha256 self-digest over
    the canonical JSON payload so any holder can revalidate it against
    the candidate and invocation without trusting the file.
    """

    document: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        "source_sha": source_sha,
        "invocation": list(invocation),
        "captured_at": captured_at,
        "evidence": evidence,
        # Two distinct digests exist for this receipt and a manifest
        # may reference either unambiguously (Sol K3): ``self_digest``
        # (kind declared here) seals the canonical JSON payload and
        # lives inside the document; the file-byte sha256 of the
        # written receipt is computed over the file with
        # :func:`file_sha256` and reported alongside — it cannot live
        # inside the file it hashes.
        "self_digest_kind": "sha256-of-canonical-json",
    }
    document["self_digest"] = _canonical_digest(document)
    return document


def verify_evidence_document(
    document: dict[str, Any], *, expected_source_sha: str | None = None
) -> bool:
    """Recompute the canonical digest and validate the binding.

    Verification refuses (returns False) when the seal does not match
    — any tampering with evidence, invocation, or sha — and, when the
    caller supplies the candidate sha it expects, when the document's
    ``source_sha`` is any other revision (Sol K3): a receipt from the
    wrong candidate never validates against this one.
    """

    recorded = document.get("self_digest")
    if not (
        isinstance(recorded, str)
        and recorded == _canonical_digest(document)
    ):
        return False
    if expected_source_sha is not None:
        return document.get("source_sha") == expected_source_sha
    return True


def file_sha256(path: Path) -> str:
    """The written receipt's file-byte sha256 (kind: sha256-of-file)."""

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical_digest(document: dict[str, Any]) -> str:
    trimmed = {
        key: value
        for key, value in document.items()
        if key != "self_digest"
    }
    canonical = json.dumps(
        trimmed, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

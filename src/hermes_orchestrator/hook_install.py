"""Idempotent, atomic Harness hook installation for classic profiles.

INFRA-195 (hardened by Sol correction 032cd4a5): every eligible
classic profile must run the Harness Stop and SubagentStop hooks (plus
the PreToolUse Agent hook that records child starts) in addition to
whatever presentation hooks it already carries. Each required hook
exists exactly once under its exact event *and matcher* — a Harness
command found under any other matcher is misplaced and is repaired
into the one canonical binding, duplicates are collapsed, and foreign
hooks are preserved. INFRA-204 extends that same single sweep to
retire superseded Harness shims (``.hermes/intake-poll-hook.sh``): the
one legacy hook object is removed wherever it sits, its siblings and
every unrelated entry survive, and the canonical binding below still
leaves exactly one hook per event. The settings file is replaced atomically: the
merged document is validated, written to a temporary file in the same
directory, fsynced, moved over settings.json with its permissions
preserved, and the directory is fsynced — an interruption at any point
leaves the original file complete and parseable. Running the installer
twice is a no-op.

INFRA-215: when its ``HookCommandSet`` carries a ``subagent_gate``
command, the same single sweep also installs the real PreToolUse hook,
matched exactly on ``Agent``, that runs ``subagent-gate`` -- the launch
boundary gate a classic profile needs to ever reach
``PacketAdmission.admit`` at all.

INFRA-245 (Sol correction): dropping ``work_guard`` from
``_HOOK_SPECS`` does not by itself retire an already-installed
stable-launcher ``... work-guard`` PreToolUse hook -- ``_is_legacy_hook``
only recognizes the old intake shim, so an upgrade left a binding whose
CLI/module is now absent. The same sweep now also retires exactly that
obsolete binding, wherever it sits, but only against the *exact*
configured stable launcher identity -- never by guessing ownership
from path shape. ``HookInstaller`` takes an explicit optional
``launcher: str | None`` (derived once by the caller, e.g. ``cli.py``,
from ``commands.stop``'s ``argv[0]`` when it is an absolute path, else
``None``). A hook is only ever retired as our obsolete work-guard
binding when ``launcher`` is known and the hook's own ``argv[0]``
equals it exactly; skipping any ``--repo-root``/``--state-dir`` option
pairs, the subcommand must then be exactly ``work-guard`` with nothing
after it. When no launcher can be inferred, nothing is retired --
fail closed rather than infer ownership from a foreign path that
merely looks like the launcher (e.g. ``/foreign/bin/hermes-orchestrator``).

INFRA-291 Slice B ("Deliver ClaudeCodeLocal intake by channel with one
fallback Stop callback"): a MANAGED profile's settings.json is a
second, distinct shape ``HookInstaller`` can produce (``managed=True``)
because a managed lead launch sets ``CMUX_CLAUDE_HOOKS_DISABLED=1``
(see ``cmux_surfaces._activate_lead_seat``), so cmux 0.64.20's
``cmux-claude-wrapper`` -- which otherwise injects a whole lifecycle of
hooks plus ``preferredNotifChannel: "notifications_disabled"`` into
every Claude launched inside a cmux surface, verified live -- injects
NOTHING at all for a managed launch. Harness's own managed settings
must therefore supply every one of those hooks itself
(``CMUX_EQUIVALENT_HOOKS``), on top of exactly the same
``SubagentStop``/``SubagentStart``/``PreToolUse``-``Agent`` bindings a
classic profile gets. The one deliberate difference is ``Stop``: a
managed profile registers EXACTLY ONE Stop callback -- the composite
``HookCommandSet.stop`` command (already the caller's ``stop-callback``
subcommand, never the classic ``intake-poll`` one), with ``--auto-name``
appended when ``HookCommandSet.auto_name`` is ``True`` -- because that
one command's own responsibilities (the visible stop, feed telemetry,
optional session auto-naming) fold together the three separate Stop
hooks cmux would otherwise have injected. A profile previously
installed as classic (or by an older managed run whose cmux-equivalent
set has since changed) is repaired into this shape by the same single
sweep: a direct ``... intake-poll`` Stop command is retired, and any
previously written cmux-equivalent hook no longer in the current
``CMUX_EQUIVALENT_HOOKS`` table is retired too -- recognized by its own
``<launcher> cmux-hook`` command prefix, so it can never be confused
with a foreign hook. ``effective_hook_registration`` and
``verify_managed_registration`` read a settings file back exactly as
Claude Code would, for verification independent of any particular
install run.

Reviewer correction (packet 2), "managed scoping; every Stop hook type
counted": the ONE shared settings.json now serves BOTH launch modes of
the SAME profile -- a Harness-managed cmux launch (``_activate_lead_seat``,
env carries ``CMUX_CLAUDE_HOOKS_DISABLED=1``) and an unmanaged launch of
the identical profile (a cmux surface not created through Harness, or a
plain classic launch, whose env never carries that flag). The settings
file is never forked into a managed-only variant; instead, every hook
this installer writes is SELF-GATING at run time on that one env flag:

* the non-Stop bindings below no longer shell out to cmux directly --
  they invoke this package's own ``cmux-hook <event-args...>`` adapter
  subcommand (``cli._cmux_hook_cmd``), which runs the real
  ``cmux hooks <event-args...>`` ONLY when
  ``CMUX_CLAUDE_HOOKS_DISABLED=1`` is set in its own environment (a
  managed launch), and is a silent no-op (exit 0) otherwise -- an
  unmanaged launch already gets the real hook from cmux's own wrapper
  injection, so the adapter must never duplicate it;
* the one Stop binding (``stop-callback``) is likewise self-gating in
  ``stop_callback.run_stop_callback`` (``managed=`` parameter, driven by
  the identical env check in ``cli._stop_callback_cmd``): it runs the
  cmux sub-actions only for a managed launch, and runs ONLY the intake
  decision otherwise -- an unmanaged launch then reads exactly as
  "cmux's own wrapper hooks, plus the Harness intake decision", which is
  unmanaged behaviour unchanged from before this correction.

Because both launch modes share one settings.json, an owned Stop
callback left over from an earlier install with a DIFFERENT
``--auto-name`` toggle is no longer merely a "misplaced" occurrence of
today's exact command (which the ordinary canonicalization sweep would
catch) -- it is a DIFFERENT command string altogether, so it is
recognized and retired explicitly, by name (``stop-callback`` appearing
anywhere in its argv), before installing today's canonical one: an
auto-name off -> on -> off cycle can never leave two owned Stop
callbacks stacked.

``effective_hook_registration``/``verify_managed_registration`` count
EVERY Stop hook object under the ``Stop`` event -- a ``command`` hook,
a ``prompt`` hook, an ``agent`` hook, or any other type Claude Code
might one day add -- never only ``command``-type ones, so a foreign
non-command Stop hook can never hide behind a false "clean" diagnostic.
``stop_conflict_diagnostics`` exposes that one check on its own so
``hooks-install`` can fail closed -- print the diagnostics and exit
non-zero -- the moment the effective Stop registration would exceed one
entry, without ever deleting the foreign hook that makes it so; the
operator removes it, or a later managed adapter composes it, but this
installer never silently drops someone else's configuration.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from hermes_orchestrator import command_names
from hermes_orchestrator.agent_definitions import (
    AGENT_PROMPTS_DIR,
    AgentInstallReport,
    install_agent_definitions,
)
from hermes_orchestrator.agent_definitions import source_dir as agent_source_dir


@dataclass(frozen=True, slots=True)
class HookCommandSet:
    """The exact hook command per lifecycle event.

    ``subagent_gate`` (INFRA-215) is the PreToolUse-on-``Agent`` hook
    that runs ``subagent-gate`` and gates every subagent launch through
    the durable packet ledger. It is optional and defaults to ``None``
    so a caller that has not yet wired its real command (which needs a
    ``--freeze-dir``, unlike the other three) keeps installing exactly
    the prior three hooks; when it is supplied, the fourth hook installs
    and re-installs idempotently exactly like the others. Its absence
    from a classic profile's settings.json was the root cause of the
    live six-child cap failure: without it, classic seats never reached
    ``PacketAdmission.admit`` and packets never left ``planned`` while
    ``lead_children`` recorded them started.
    """

    stop: str
    subagent_stop: str
    child_start: str
    subagent_gate: str | None = None
    # Correction d1dc74cc (INFRA-359 section 7.1 "Resume"): the
    # PreToolUse hook matched exactly on "SendMessage", running
    # ``resume-gate``, that gates a Claude Code RESUME
    # (``SendMessage(to=agent_id)``) through the same durable worker
    # ledger ``subagent_gate`` gates an ``Agent`` launch through. The
    # committed native fixture
    # (``tests/fixtures/native_subagent_hooks/hooks.jsonl``) proves a
    # resume is exclusively a SendMessage PreToolUse call, never a
    # second Agent call -- without this hook a project already at its
    # configured cap accepts a resume unchecked and the active worker
    # count rises past the limit. Optional and defaults to ``None`` for
    # the same reason ``subagent_gate`` does: a caller that has not yet
    # wired the real command keeps installing exactly the prior
    # bindings; when supplied, it installs and re-installs idempotently
    # exactly like ``subagent_gate``, under its own exact "SendMessage"
    # matcher alongside (never instead of) the "Agent" one.
    resume_gate: str | None = None
    # INFRA-291 Slice B: managed installs only. When True, the managed
    # Stop callback is f"{stop} --auto-name" instead of the bare
    # `stop` command -- `stop` itself must already be the caller's
    # `stop-callback` subcommand (never `intake-poll`) for a managed
    # profile. Ignored entirely for a classic (managed=False) install,
    # which always installs `stop` verbatim exactly as before.
    auto_name: bool = False
    # Reviewer correction (packet 2): the bare launcher base every
    # cmux-equivalent non-Stop binding is installed on top of -- e.g.
    # ``<launcher> --repo-root R --state-dir S``, the SAME base
    # ``stop``/``subagent_stop``/``child_start`` build on -- so
    # ``CmuxEquivalentHook.command`` can append this package's own
    # self-gating ``cmux-hook`` subcommand and its argv, never a raw
    # shell-out to cmux. REQUIRED whenever ``managed=True``
    # (``HookInstaller.__init__`` refuses a managed installer built
    # without one); ignored for a classic install.
    cmux_hook: str | None = None
    # INFRA-398: the Ponytail review gate -- one PreToolUse hook on the
    # Bash tool, running ``codex_ponytail_guard`` through this package's
    # own ``review-gate`` launcher subcommand. A MANAGED install that
    # leaves this ``None`` derives it from ``cmux_hook`` (the same bare
    # launcher base every other binding is built on), because the
    # binding is UNIFORM -- every managed profile carries it, and the
    # seat's launch environment (``HARNESS_LANE_ROLE``) decides at run
    # time whether it gates anything. There is nothing lane-specific to
    # configure. A classic install never installs it at all.
    review_gate: str | None = None
    # INFRA-558: the checkout guard -- a SECOND PreToolUse hook on the
    # Bash tool, alongside (never instead of) ``review_gate`` (both
    # share the exact "Bash" matcher; Claude Code runs every entry that
    # matches, so the two coexist as separate hook objects). Refuses a
    # hand-run ``git worktree add``/``git clone``/``mkdir`` whose target
    # lands outside the harness-managed roots. Unlike ``review_gate`` it
    # is NOT auto-derived when left ``None`` on a managed install --
    # optional and opt-in exactly like ``subagent_gate``/``resume_gate``,
    # wired explicitly by :func:`managed_hook_commands`.
    checkout_guard: str | None = None


# (settings event, exact matcher, HookCommandSet attribute).
# Child starts install on SubagentStart — the lifecycle event that
# shares its agent_id namespace with SubagentStop — never on
# PreToolUse, whose tool_use_id identifies the invocation, not the
# spawned agent lifecycle. The subagent-gate and resume-gate hooks are
# the deliberate exception: they bind to PreToolUse, under their own
# exact "Agent"/"SendMessage" matchers respectively, because each must
# run BEFORE the launch (or resume) it may refuse, not after. Both
# bindings coexist under the SAME PreToolUse event -- distinct exact
# matchers, never merged or treated as alternatives of one binding.
# INFRA-398: the Ponytail review gate -- ONE PreToolUse hook on the
# Bash tool, installed into EVERY profile this installer manages, with
# its own report key so its status is never folded under a sibling
# PreToolUse binding's label.
#
# Uniform presence is the whole design. An earlier candidate wrote the
# entry into one alias's settings.json when it was leased to a Reviewer
# and stripped it again when the same alias went back to a Builder;
# that made the settings FILE carry the role, which this installer's
# own packet-2 correction had already rejected for the managed/
# unmanaged distinction (``cli.MANAGED_HOOKS_ENV``: "the SAME
# settings.json serves both launch modes of a profile, so this env
# check -- never the settings file itself -- is what tells them apart
# at run time"). It also meant the retire half matched a byte-identical
# command string, so the first interpreter-path change left a Builder
# gated with no command able to clear it.
#
# Now the entry is as ordinary as the Stop callback: installed once,
# never conditionally retired, and recognized across any interpreter
# path by :data:`REVIEW_GATE_FRAGMENT` -- the same "match OUR path
# fragment, not the exact string" rule ``LEGACY_HOOK_FRAGMENTS``,
# ``_is_stable_launcher_work_guard_hook`` and
# ``_cmux_equivalent_command_matches`` already use, and what makes
# "exactly one entry" true across upgrades instead of only until the
# first one. WHICH seat it actually gates is decided at run time from
# the launch environment; see
# ``codex_ponytail_guard.review_lane_hook_command``.
REVIEW_GATE_EVENT = "PreToolUse"
REVIEW_GATE_MATCHER = "Bash"
REVIEW_GATE_TIMEOUT = 30

#: The report/diagnostic label for this binding alone. Three bindings
#: share the ``PreToolUse`` event, so the guard never reports under the
#: bare event name.
REVIEW_GATE_REPORT_KEY = "PreToolUse:Bash"

#: INFRA-558: the checkout guard's own report label. It shares the
#: exact "Bash" matcher with the review gate above (a second, separate
#: hook object under the same ``PreToolUse``/``Bash`` binding), so it
#: needs a report key distinct from ``REVIEW_GATE_REPORT_KEY`` too.
CHECKOUT_GUARD_REPORT_KEY = "PreToolUse:Bash:checkout-guard"

#: This package's own launcher subcommand for the gate -- the token
#: that identifies a review-gate binding as OURS independently of which
#: launcher path, ``--repo-root``/``--state-dir`` flags or shell prefix
#: it carries, exactly as :data:`CMUX_HOOK_SUBCOMMAND` does for the
#: cmux-equivalent bindings.
REVIEW_GATE_SUBCOMMAND = "review-gate"

#: The guard module's own dotted path plus its subcommand: the OTHER
#: spelling a review-gate binding can have (an interpreter-pinned
#: ``python -m ...`` command, which is what the Codex side installs
#: per session and what an early candidate wrote here). Recognized so
#: an install that finds one replaces it with the launcher-bound form
#: instead of leaving two live gates.
REVIEW_GATE_FRAGMENT = "hermes_orchestrator.codex_ponytail_guard hook"


def ponytail_guard_command(gate_command: str | None = None) -> str:
    """The exact review-gate command a managed profile installs.

    The guard's OWN ``review_lane_hook_command`` -- imported here, never
    re-spelled, so the shell test in the installed settings can never
    drift from the module that answers it.
    """

    from hermes_orchestrator.codex_ponytail_guard import review_lane_hook_command

    return review_lane_hook_command(gate_command)


def _launcher_review_gate_command(cmux_hook: str) -> str:
    """The launcher-bound gate command for one managed install: the SAME
    bare launcher base every other binding is built on, plus this
    package's own ``review-gate`` subcommand."""

    return ponytail_guard_command(f"{cmux_hook} {REVIEW_GATE_SUBCOMMAND}")


def is_review_gate_hook(hook: object) -> bool:
    """Whether ``hook`` is a review-gate binding THIS installer owns,
    under any launcher path, interpreter path or command spelling."""

    command = _command_of(hook)
    if command is None:
        return False
    return command.endswith(
        f" {REVIEW_GATE_SUBCOMMAND}"
    ) or REVIEW_GATE_FRAGMENT in command


# (settings event, exact matcher, HookCommandSet attribute, REPORT KEY).
# The report key is the label a ``ProfileHookReport`` uses for this
# binding and defaults to the event name, which is what every binding
# that owns its event alone wants. The review gate is the exception and
# the reason the column exists: three bindings share ``PreToolUse``, so
# folding a fourth one's status under the bare event name would make
# ``--json`` say "PreToolUse installed" without saying WHICH, and would
# make an assertion about it pass with the binding removed.
_HOOK_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("Stop", "*", "stop", "Stop"),
    ("SubagentStop", "*", "subagent_stop", "SubagentStop"),
    ("SubagentStart", "*", "child_start", "SubagentStart"),
    ("PreToolUse", "Agent", "subagent_gate", "PreToolUse"),
    ("PreToolUse", "SendMessage", "resume_gate", "PreToolUse"),
    ("PreToolUse", "Bash", "review_gate", REVIEW_GATE_REPORT_KEY),
    ("PreToolUse", "Bash", "checkout_guard", CHECKOUT_GUARD_REPORT_KEY),
)

# INFRA-204: superseded Harness hook shells. A profile that still
# references one of these is carrying a hook this installer replaced;
# the entry is retired wherever it sits, under any event and any
# matcher. Matching is by path fragment, not by exact command, because
# the legacy entry was written with several different prefixes
# (bare path, ``bash <path>``, ``$HOME``-expanded) — but it stays a
# fragment of OUR retired shim's path, so a foreign hook can never
# match it. Retirement removes the one hook object; every sibling hook
# in the same entry and every unrelated entry survive untouched.
LEGACY_HOOK_FRAGMENTS: tuple[str, ...] = (".hermes/intake-poll-hook.sh",)


# Reviewer correction (packet 2): the literal subcommand name every
# cmux-equivalent binding invokes on ``HookCommandSet.cmux_hook`` --
# this package's own self-gating adapter (``cli._cmux_hook_cmd``),
# never a raw shell-out to cmux. Recognizing a command by this exact
# " cmux-hook " infix (never by matching a specific launcher path) is
# what lets ``verify_managed_registration`` -- which knows nothing
# about any particular install's configured launcher -- still tell an
# owned cmux-equivalent binding apart from a foreign hook.
CMUX_HOOK_SUBCOMMAND = "cmux-hook"


@dataclass(frozen=True, slots=True)
class CmuxEquivalentHook:
    """One non-Stop lifecycle binding cmux's wrapper injects for a
    Claude launched inside a cmux surface -- and which Harness must
    supply itself, through its own self-gating ``cmux-hook`` adapter,
    for a managed launch (``CMUX_CLAUDE_HOOKS_DISABLED=1`` makes the
    wrapper inject nothing); the SAME binding also gets written for an
    unmanaged launch of the identical profile, where the adapter reads
    the absent env flag and no-ops rather than duplicating the
    wrapper's own real injection. ``args`` is the exact
    ``cmux hooks <args...>`` argv the adapter runs once it decides a
    managed launch is live.
    """

    event: str
    matcher: str
    args: tuple[str, ...]
    timeout: int
    is_async: bool

    def command(self, cmux_hook_base: str) -> str:
        # Reviewer correction (packet 2c): the adapter must not impose
        # its own fixed internal deadline -- it runs THIS event's own
        # registered ``timeout`` (the exact same number written into
        # the installed hook object's own ``"timeout"`` field below),
        # passed through as ``--timeout N``, so
        # ``PermissionRequest``'s 125s stays 125s all the way to the
        # subprocess bound instead of being silently truncated to a
        # generic constant.
        return " ".join(
            (
                cmux_hook_base,
                CMUX_HOOK_SUBCOMMAND,
                "--timeout",
                str(self.timeout),
                *self.args,
            )
        )


# Verified live against cmux 0.64.20's cmux-claude-wrapper: every
# non-Stop lifecycle hook it injects for a Claude launched inside a
# cmux surface, reproduced verbatim (matcher, argv, timeout, and
# whether it runs async) -- now routed through this package's own
# self-gating ``cmux-hook`` adapter rather than shelling out to cmux
# directly. cmux's three Stop hooks and its ``preferredNotifChannel``
# are handled separately -- see ``HookInstaller._managed_stop_command``
# and ``MANAGED_PREFERRED_NOTIF_CHANNEL``. cmux's own SubagentStop feed
# entry sits here under matcher "" alongside Harness's own
# ``child-stop`` binding (matcher "*", from ``_HOOK_SPECS``) -- both
# are kept, never merged.
CMUX_EQUIVALENT_HOOKS: tuple[CmuxEquivalentHook, ...] = (
    CmuxEquivalentHook("SessionStart", "", ("claude", "session-start"), 10, False),
    CmuxEquivalentHook(
        "SubagentStop", "", ("feed", "--source", "claude"), 10, True
    ),
    CmuxEquivalentHook("SessionEnd", "", ("claude", "session-end"), 1, False),
    CmuxEquivalentHook("Notification", "", ("claude", "notification"), 10, False),
    CmuxEquivalentHook(
        "UserPromptSubmit", "", ("claude", "prompt-submit"), 10, False
    ),
    CmuxEquivalentHook(
        "PreToolUse", "CronCreate", ("claude", "cron-create-guard"), 5, False
    ),
    CmuxEquivalentHook("PreToolUse", "", ("claude", "pre-tool-use"), 5, True),
    CmuxEquivalentHook(
        "PostToolUse",
        "PushNotification",
        ("claude", "push-notification"),
        10,
        True,
    ),
    CmuxEquivalentHook(
        "PermissionRequest", "", ("feed", "--source", "claude"), 125, False
    ),
)

# Reviewer correction (packet 2 remainder, correction 5c86b7d6): the
# exact shell expression the PREVIOUS managed candidate shape (before
# this package's own self-gating ``cmux-hook`` adapter existed) used
# to shell out to cmux directly, verbatim.
_CMUX_HOOK_BIN_EXPR = '"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}"'


def _legacy_raw_cmux_command(*args: str) -> str:
    return " ".join((_CMUX_HOOK_BIN_EXPR, "hooks", *args))


# The complete proven-owned raw-cmux binding set the previous
# candidate wrote directly: the same nine non-Stop events
# ``CMUX_EQUIVALENT_HOOKS`` now reaches through the adapter, keyed by
# their exact (event, matcher, command) triple -- reusing each entry's
# own ``args`` so the two tables can never drift apart -- plus the
# three separate raw Stop hooks cmux's own wrapper would otherwise
# have injected (folded, since, into ``stop_callback``'s one composite
# callback): the visible stop, the feed telemetry hand-off, and the
# opt-in auto-name. Retirement below matches on this EXACT triple --
# never a looser "any raw cmux invocation" test -- so any other raw
# ``cmux hooks ...`` binding (a hand-written entry, a different tool
# integration) is foreign and is always preserved untouched.
_LEGACY_RAW_CMUX_BINDINGS: frozenset[tuple[str, str, str]] = frozenset(
    (hook.event, hook.matcher, _legacy_raw_cmux_command(*hook.args))
    for hook in CMUX_EQUIVALENT_HOOKS
) | frozenset(
    {
        ("Stop", "", _legacy_raw_cmux_command("claude", "stop")),
        ("Stop", "", _legacy_raw_cmux_command("feed", "--source", "claude")),
        ("Stop", "", _legacy_raw_cmux_command("claude", "auto-name")),
    }
)

# cmux's own top-level setting, injected alongside its hooks for any
# Claude launched inside a cmux surface: hooks are the only
# notification source inside cmux. A managed profile sets it itself
# for the same reason it supplies CMUX_EQUIVALENT_HOOKS.
MANAGED_PREFERRED_NOTIF_CHANNEL = "notifications_disabled"

# INFRA-435: Claude Code's own settings key for the auto-compact window
# (what the in-pane ``/autocompact`` dialog saves). INFRA-436 gave every
# MANAGED lead launch ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, but the seats
# that never pass the managed launch boundary -- the hand-launched
# Coordinator and Reviewers, ~45% of the lead bill measured 2026-09-23 --
# still run to the 1M window. The installed binary (2.1.280) resolves
# the window env first, then this setting, so writing it here caps
# exactly those seats while a managed seat keeps the ceiling its launch
# environment carries. Claude Code re-reads it at a turn start, so an
# unmanaged seat takes it on its next turn.
MANAGED_AUTO_COMPACT_WINDOW_KEY = "autoCompactWindow"


def _is_stop_callback_command(command: str) -> bool:
    """A managed Stop command names the ``stop-callback`` subcommand."""

    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return "stop-callback" in tokens


def _is_direct_intake_poll_stop_hook(hook: object) -> bool:
    """A Stop hook installed as the classic ``... intake-poll`` command.

    A managed profile never installs this shape -- its Stop callback
    is always the composite ``stop-callback`` command -- so migrating a
    profile to managed retires this exact legacy binding wherever it
    sits under Stop, the same way ``_is_legacy_hook`` retires the older
    shim-script shape.
    """

    command = _command_of(hook)
    if command is None:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return bool(tokens) and tokens[-1] == "intake-poll"


def _stop_callback_base_tokens(commands_stop: str) -> tuple[str, ...] | None:
    """The exact base ``commands.stop`` builds on -- every token
    before its own trailing ``stop-callback`` subcommand (the launcher
    plus its ``--repo-root``/``--state-dir`` flags for a real caller).

    ``None`` when ``commands.stop`` does not itself end in
    ``stop-callback`` (a classic, non-managed install never reaches
    this code at all) or cannot be word-split.
    """

    try:
        tokens = tuple(shlex.split(commands_stop))
    except ValueError:
        return None
    if not tokens or tokens[-1] != "stop-callback":
        return None
    return tokens[:-1]


def _is_owned_stop_callback_variant(
    hook: object, current_command: str, stop_base: tuple[str, ...] | None
) -> bool:
    """A Stop hook already naming ``stop-callback`` -- ours from an
    earlier install, quite possibly with a now-stale ``--auto-name``
    toggle -- but NOT byte-identical to today's exact canonical
    command.

    Reviewer correction (packet 2): an auto-name off -> on -> off cycle
    changes the exact command string ``_canonicalize_binding``'s own
    de-dup sweep matches on (it only strips OTHER occurrences of
    TODAY's exact command), so without this a stale
    ``... stop-callback --auto-name`` binding would survive alongside
    the freshly installed bare ``... stop-callback`` one -- two owned
    Stop callbacks, not one.

    Reviewer correction (5c86b7d6 packet 2): ownership is deliberately
    NEVER a bare "``stop-callback`` appears anywhere in argv" test any
    more -- ``/foreign/tool stop-callback`` matched that and was
    silently deleted. This is an owned variant ONLY when the command
    starts with EXACTLY ``stop_base`` -- the caller's own
    ``commands.stop`` base (launcher plus ``--repo-root``/
    ``--state-dir``), derived once by :func:`_stop_callback_base_tokens`
    -- immediately followed by ``stop-callback`` with nothing after it
    except an optional trailing ``--auto-name`` -- exactly the two
    shapes this installer itself ever writes. ``stop_base`` unknown, or
    the command byte-identical to today's, fails closed to "not
    owned": nothing is ever retired by guessing ownership from
    argument shape alone.
    """

    if stop_base is None:
        return False
    hook_command = _command_of(hook)
    if hook_command is None or hook_command == current_command:
        return False
    try:
        tokens = tuple(shlex.split(hook_command))
    except ValueError:
        return False
    base_length = len(stop_base)
    if tokens[:base_length] != stop_base:
        return False
    remaining = tokens[base_length:]
    return remaining in (("stop-callback",), ("stop-callback", "--auto-name"))


@dataclass(frozen=True, slots=True)
class ProfileHookReport:
    """What one profile's settings.json needed."""

    alias: str
    path: str
    installed: tuple[str, ...]
    repaired: tuple[str, ...]
    retired: tuple[str, ...] = ()
    # INFRA-606: the helper-agent definitions this sweep wrote into the
    # profile's ``agents/`` (``None``: no agent source was given).
    agents: AgentInstallReport | None = None

    @property
    def changed(self) -> bool:
        return bool(
            self.installed
            or self.repaired
            or self.retired
            or (self.agents is not None and self.agents.changed)
        )

    @property
    def drift_lines(self) -> tuple[str, ...]:
        return () if self.agents is None else self.agents.drift_lines()

    def as_dict(self) -> dict[str, object]:
        document: dict[str, object] = {
            "alias": self.alias,
            "path": self.path,
            "installed": list(self.installed),
            "repaired": list(self.repaired),
            "retired": list(self.retired),
            "changed": self.changed,
        }
        if self.agents is not None:
            document["agents"] = self.agents.as_dict()
        return document


def _command_of(hook: object) -> str | None:
    """The command string of a ``{"type": "command"}`` hook, else None."""

    if isinstance(hook, dict) and hook.get("type") == "command":
        command = hook.get("command")
        if isinstance(command, str):
            return command
    return None


def _is_our_hook(hook: object, command: str) -> bool:
    return _command_of(hook) == command


def _is_legacy_hook(hook: object) -> bool:
    """A superseded Harness shim this installer must retire."""

    command = _command_of(hook)
    if command is None:
        return False
    return any(
        fragment in command for fragment in LEGACY_HOOK_FRAGMENTS
    )


def _stable_launcher_from_commands(commands: HookCommandSet) -> str | None:
    """The exact configured stable-launcher path, or ``None``.

    A real ``HookCommandSet`` built by ``cli.py`` shares one absolute
    launcher path across ``argv[0]`` of every configured command, so
    the ``stop`` command alone determines it -- there is no
    basename/parent shape to infer, only the exact path the installer
    was actually configured with. When ``commands.stop``'s ``argv[0]``
    is not absolute (e.g. test fixtures wiring
    ``uv run hermes-orchestrator ...``, whose ``argv[0]`` is ``uv``),
    no launcher can be inferred and callers must fail closed.
    """

    try:
        tokens = shlex.split(commands.stop)
    except ValueError:
        return None
    if not tokens:
        return None
    argv0 = tokens[0]
    return argv0 if Path(argv0).is_absolute() else None


def _is_stable_launcher_work_guard_hook(
    hook: object, launcher: str | None
) -> bool:
    """An already-installed stable-launcher ``work-guard`` binding.

    INFRA-245 dropped ``work_guard`` from ``_HOOK_SPECS``, but an
    upgrade never retired a work-guard hook a profile installed
    earlier: ``_is_legacy_hook`` only recognizes the old intake shim by
    path fragment, so the stale PreToolUse entry survived even though
    its CLI/module is now gone. A shape-only fallback -- matching any
    absolute path whose basename is ``hermes-orchestrator`` and whose
    parent directory's basename is ``bin`` -- was itself wrong (Sol
    correction): it retired ``/foreign/bin/hermes-orchestrator ...
    work-guard`` even when that is not the configured Harness launcher.
    There is no shape fallback: when ``launcher`` is unknown, nothing
    is retired.

    Parse the command with ``shlex`` (any word-splitting failure means
    it cannot be our binding). ``argv[0]`` -- the executable actually
    invoked, not any later argument -- must equal ``launcher`` exactly.
    Then, skipping any ``--repo-root X`` / ``--state-dir X`` option
    pairs that precede it, the subcommand must be exactly
    ``work-guard`` with nothing after it -- so a command that merely
    carries ``work-guard`` as one argument among others never matches,
    and a foreign command that only carries the launcher path as a
    later argument (never as ``argv[0]``) never matches either.
    """

    if launcher is None:
        return False
    command = _command_of(hook)
    if command is None:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens:
        return False
    if tokens[0] != launcher:
        return False
    rest = tokens[1:]
    index = 0
    while index < len(rest) - 1 and rest[index] in ("--repo-root", "--state-dir"):
        index += 2
    return rest[index:] == ["work-guard"]


class HookInstaller:
    """Merge the Harness hooks into each profile's settings.json.

    ``managed=False`` (the default) installs exactly today's classic
    shape: the three-or-four ``_HOOK_SPECS`` bindings, nothing else.
    ``managed=True`` (INFRA-291 Slice B) additionally installs every
    ``CMUX_EQUIVALENT_HOOKS`` binding and ``preferredNotifChannel``,
    and its Stop binding is the composite ``stop-callback`` command
    (see ``HookCommandSet.auto_name``) rather than the bare
    ``commands.stop`` a classic install would use verbatim.
    """

    def __init__(
        self,
        *,
        profiles: Mapping[str, Path],
        commands: HookCommandSet,
        launcher: str | None = None,
        managed: bool = False,
        context_ceiling_tokens: int | None = None,
        agent_source: Path | None = None,
    ) -> None:
        # INFRA-606: ``prompts/agents`` of the runtime this installer
        # binds to; each profile's ``agents/<name>.md`` is written from it
        # (``agent_definitions.install_agent_definitions``). ``None``
        # leaves ``agents/`` untouched, exactly as before.
        self._agent_source = agent_source
        # INFRA-435: ``None`` never touches the key (every caller that
        # predates this, and the seat-store seed, whose seat-private
        # directories only ever hold managed launches). A positive value
        # is written to a managed profile; ``0`` -- the policy's own
        # "disabled" -- removes it, so the one policy field clears both
        # the launch env and this setting.
        if context_ceiling_tokens is not None and (
            isinstance(context_ceiling_tokens, bool)
            or not isinstance(context_ceiling_tokens, int)
            or context_ceiling_tokens < 0
        ):
            raise ValueError(
                "context_ceiling_tokens must be a non-negative int or None"
            )
        self._context_ceiling_tokens = context_ceiling_tokens
        if managed and commands.cmux_hook is None:
            raise ValueError(
                "a managed HookInstaller requires HookCommandSet.cmux_hook "
                "(the base command its cmux-equivalent bindings invoke)"
            )
        self._profiles = dict(profiles)
        if managed and commands.review_gate is None:
            assert commands.cmux_hook is not None  # checked above
            commands = replace(
                commands,
                review_gate=_launcher_review_gate_command(commands.cmux_hook),
            )
        self._commands = commands
        self._managed = managed
        self._launcher = (
            launcher
            if launcher is not None
            else _stable_launcher_from_commands(commands)
        )
    def install(self) -> tuple[ProfileHookReport, ...]:
        reports = []
        for alias, config_dir in sorted(self._profiles.items()):
            reports.append(self._install_one(alias, config_dir))
        return tuple(reports)

    def _managed_stop_command(self) -> str:
        """The composite Stop command a managed profile installs.

        ``commands.stop`` must already be the caller's ``stop-callback``
        subcommand (a managed profile never installs ``intake-poll``);
        ``--auto-name`` is appended only when ``commands.auto_name``.
        """

        if self._commands.auto_name:
            return f"{self._commands.stop} --auto-name"
        return self._commands.stop

    @staticmethod
    def _canonicalize_binding(
        hooks: dict[str, object],
        path: Path,
        *,
        event: str,
        matcher: str,
        command: str,
        extra: Mapping[str, object] | None = None,
    ) -> tuple[int, int]:
        """Ensure exactly one hook object naming ``command`` sits under
        ``event``/``matcher``, stripping every other occurrence of
        ``command`` under this event first (any matcher). Returns the
        ``(exact, misplaced)`` counts found *before* the fix, so the
        caller can classify the change as installed/repaired/no-op.
        """

        hook_object: dict[str, object] = {"type": "command", "command": command}
        if extra:
            hook_object.update(extra)
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"{path} carries a non-list {event} hook section")
        exact = 0
        misplaced = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_hooks = entry.get("hooks")
            if not isinstance(entry_hooks, list):
                continue
            kept = []
            for hook in entry_hooks:
                if _is_our_hook(hook, command):
                    # A prior write of this exact command under a
                    # STALE timeout/async (a canonical table changed
                    # between Harness versions without the command
                    # itself changing) must still force a rewrite, not
                    # be silently treated as already correct -- only a
                    # byte-identical hook object under the exact
                    # matcher counts as ``exact``; anything else
                    # (wrong matcher, or the same matcher but stale
                    # extras) counts as ``misplaced`` so the caller
                    # always reports and performs the repair.
                    if hook == hook_object and entry.get("matcher") == matcher:
                        exact += 1
                    else:
                        misplaced += 1
                    continue
                kept.append(hook)
            entry["hooks"] = kept
        hooks[event] = [
            entry
            for entry in entries
            if not isinstance(entry, dict) or entry.get("hooks")
        ]
        hooks[event].append({"matcher": matcher, "hooks": [hook_object]})
        return exact, misplaced

    def _install_one(self, alias: str, config_dir: Path) -> ProfileHookReport:
        path = config_dir / "settings.json"
        settings: dict[str, object] = {}
        if path.exists():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError(f"{path} does not contain a settings object")
            settings = loaded
        hooks = settings.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError(f"{path} carries a non-object hooks section")
        # Per-event outcome, ordered by first mention. A managed event
        # can carry several distinct bindings (e.g. SubagentStop gets
        # both `child-stop` and cmux's own feed entry); "repaired"
        # always wins over "installed" for the SAME event regardless
        # of which binding needed it, so one already-correct binding
        # never hides a sibling binding under the same event that
        # genuinely needed a fix.
        event_status: dict[str, str] = {}

        def _note(
            event: str, exact: int, misplaced: int, *, crossed_event: bool = False
        ) -> None:
            # ``event`` is the binding's REPORT KEY (``_HOOK_SPECS``'s
            # fourth column), which is the event name for every binding
            # that owns its event alone and its own label for the one
            # that does not.
            if crossed_event:
                event_status[event] = "repaired"
            elif exact == 0 and misplaced == 0:
                # A pure fresh install for THIS binding -- but never
                # downgrade an event a sibling binding already marked
                # "repaired".
                event_status.setdefault(event, "installed")
            elif exact != 1 or misplaced > 0:
                # An existing binding was missing/duplicated/misplaced/
                # stale -- "repaired" always wins, overriding a
                # sibling binding's earlier "installed" for the same
                # event.
                event_status[event] = "repaired"
            # else: exact == 1, misplaced == 0 -- already correct;
            # this binding alone changes nothing for the event.

        # Cross-event sweep first: a Harness command parked under any
        # event other than its home (e.g. a stale child-start left on
        # PreToolUse) is removed there and repaired into the canonical
        # binding below. The same single pass retires superseded Harness
        # shims (INFRA-204) wherever they sit — one hook object at a
        # time, so unrelated hooks sharing the entry, and unrelated
        # entries under the same event, are never disturbed.
        managed = self._managed
        managed_stop_command = self._managed_stop_command() if managed else None
        stop_base = (
            _stop_callback_base_tokens(self._commands.stop) if managed else None
        )
        home_events = {}
        for event, _matcher, attribute, _key in _HOOK_SPECS:
            command = getattr(self._commands, attribute)
            if command is None or (attribute == "review_gate" and not managed):
                continue
            if attribute == "stop" and managed:
                command = managed_stop_command
            home_events[command] = event
        # Reviewer correction (packet 2): a managed install's own
        # cmux-equivalent bindings, keyed by the exact (event, matcher,
        # command) triple the CURRENT ``CMUX_EQUIVALENT_HOOKS`` table
        # would install through THIS install's own ``cmux_hook`` base
        # command. Any hook this installer previously wrote that
        # carries the same ``<cmux_hook> cmux-hook `` prefix but is no
        # longer in this set -- e.g. a superseded table from an older
        # Harness version -- is recognized as ours and retired below,
        # never mistaken for a foreign hook.
        # NOTE: the prefix names the ``cmux-hook`` SUBCOMMAND itself,
        # not merely the bare launcher base -- the base alone is shared
        # with every other Harness command (`stop`, `subagent_stop`,
        # ...), so matching on it alone would misidentify our own core
        # hooks as stale cmux-equivalent bindings and retire them.
        cmux_hook_prefix = (
            f"{self._commands.cmux_hook} {CMUX_HOOK_SUBCOMMAND} "
            if managed and self._commands.cmux_hook is not None
            else None
        )
        managed_cmux_bindings = (
            {
                (hook.event, hook.matcher, hook.command(self._commands.cmux_hook))
                for hook in CMUX_EQUIVALENT_HOOKS
            }
            if managed and self._commands.cmux_hook is not None
            else set()
        )
        crossed: set[str] = set()
        retired: list[str] = []
        launcher = self._launcher
        # INFRA-398: the review gate is a MANAGED binding. A classic
        # install installs exactly the bindings it always did and
        # never touches a gate it did not write.
        review_gate_command = self._commands.review_gate if managed else None
        for event_name, entries in list(hooks.items()):
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                entry_hooks = entry.get("hooks")
                if not isinstance(entry_hooks, list):
                    continue
                kept = []
                for hook in entry_hooks:
                    if _is_legacy_hook(hook) or _is_stable_launcher_work_guard_hook(
                        hook, launcher
                    ):
                        if event_name not in retired:
                            retired.append(event_name)
                        continue
                    if (
                        managed
                        and is_review_gate_hook(hook)
                        and _command_of(hook) != review_gate_command
                    ):
                        # INFRA-398: a review-gate binding this
                        # installer wrote under a DIFFERENT interpreter
                        # path (a rebuilt venv, a rotated runtime
                        # checkout, a reseeded seat store) or an older
                        # command spelling. Recognized by our own module
                        # fragment rather than by the exact string, so
                        # the canonical write below leaves exactly one
                        # entry instead of one per interpreter path ever
                        # used. Reported under the gate's own label, so
                        # the JSON never claims the sibling PreToolUse
                        # bindings were retired too.
                        if REVIEW_GATE_REPORT_KEY not in retired:
                            retired.append(REVIEW_GATE_REPORT_KEY)
                        crossed.add(REVIEW_GATE_REPORT_KEY)
                        continue
                    if managed and event_name == "Stop" and (
                        _is_direct_intake_poll_stop_hook(hook)
                        or _is_owned_stop_callback_variant(
                            hook, managed_stop_command, stop_base
                        )
                    ):
                        # Reviewer correction (packet 2): every owned
                        # composite Stop variant -- the legacy direct
                        # ``intake-poll`` shape AND any prior
                        # ``stop-callback`` install with a now-stale
                        # ``--auto-name`` toggle -- is retired before
                        # today's canonical command is written, so an
                        # auto-name off->on->off cycle never leaves two
                        # owned Stop callbacks.
                        if event_name not in retired:
                            retired.append(event_name)
                        continue
                    command = _command_of(hook)
                    if (
                        managed
                        and command is not None
                        and (event_name, entry.get("matcher"), command)
                        in _LEGACY_RAW_CMUX_BINDINGS
                    ):
                        # Reviewer correction (5c86b7d6 packet 2): the
                        # previous managed candidate's proven-owned raw
                        # cmux binding -- keyed by the exact (event,
                        # matcher, command) triple, never a looser "any
                        # cmux-like command" test -- is retired before
                        # today's self-gating adapter binding is
                        # installed, so upgrading a profile from that
                        # shape never runs both the stale raw hook and
                        # the new adapter for the same lifecycle event.
                        if event_name not in retired:
                            retired.append(event_name)
                        continue
                    if (
                        managed
                        and command is not None
                        and cmux_hook_prefix is not None
                        and command.startswith(cmux_hook_prefix)
                        and (event_name, entry.get("matcher"), command)
                        not in managed_cmux_bindings
                    ):
                        if event_name not in retired:
                            retired.append(event_name)
                        continue
                    home = home_events.get(command)
                    if home is not None and home != event_name:
                        crossed.add(home)
                        continue
                    kept.append(hook)
                entry["hooks"] = kept
            hooks[event_name] = [
                entry
                for entry in entries
                if not isinstance(entry, dict) or entry.get("hooks")
            ]
        # An event section left empty purely because its only content
        # was a retired shim is dropped, rather than published as a
        # bare `"Notification": []`. Only sections we emptied are
        # considered, and never one of our own home events.
        home_names = {event for event, _matcher, _attr, _key in _HOOK_SPECS}
        for event_name in retired:
            if event_name in home_names:
                continue
            if hooks.get(event_name) == []:
                hooks.pop(event_name, None)
        for event, matcher, attribute, report_key in _HOOK_SPECS:
            command = getattr(self._commands, attribute)
            if attribute == "review_gate" and not managed:
                # See ``review_gate_command`` above.
                continue
            if command is None:
                # Not wired into this HookCommandSet (e.g. subagent_gate
                # left at its default) -- leave this event section
                # entirely untouched, exactly as before this hook spec
                # existed.
                continue
            if attribute == "stop" and managed:
                command = managed_stop_command
            extra_fields: dict[str, object] | None = (
                {"timeout": REVIEW_GATE_TIMEOUT}
                if attribute in ("review_gate", "checkout_guard")
                else None
            )
            exact, misplaced = self._canonicalize_binding(
                hooks,
                path,
                event=event,
                matcher=matcher,
                command=command,
                extra=extra_fields,
            )
            _note(
                report_key,
                exact,
                misplaced,
                # A drifted review gate swept above is a REPAIR of
                # this binding, exactly as a cross-event stray is.
                crossed_event=event in crossed or report_key in crossed,
            )
        if managed:
            assert self._commands.cmux_hook is not None  # HookInstaller.__init__
            for cmux_hook in CMUX_EQUIVALENT_HOOKS:
                extra: dict[str, object] = {"timeout": cmux_hook.timeout}
                if cmux_hook.is_async:
                    extra["async"] = True
                exact, misplaced = self._canonicalize_binding(
                    hooks,
                    path,
                    event=cmux_hook.event,
                    matcher=cmux_hook.matcher,
                    command=cmux_hook.command(self._commands.cmux_hook),
                    extra=extra,
                )
                _note(cmux_hook.event, exact, misplaced)
            if settings.get("preferredNotifChannel") != MANAGED_PREFERRED_NOTIF_CHANNEL:
                had_key = "preferredNotifChannel" in settings
                settings["preferredNotifChannel"] = MANAGED_PREFERRED_NOTIF_CHANNEL
                event_status["preferredNotifChannel"] = (
                    "repaired" if had_key else "installed"
                )
            ceiling = self._context_ceiling_tokens
            key = MANAGED_AUTO_COMPACT_WINDOW_KEY
            if ceiling and settings.get(key) != ceiling:
                had_key = key in settings
                settings[key] = ceiling
                event_status[key] = "repaired" if had_key else "installed"
            elif ceiling == 0 and key in settings:
                del settings[key]
                retired.append(key)
        report = ProfileHookReport(
            alias=alias,
            path=str(path),
            installed=tuple(
                event for event, status in event_status.items() if status == "installed"
            ),
            repaired=tuple(
                event for event, status in event_status.items() if status == "repaired"
            ),
            retired=tuple(retired),
        )
        if report.changed:
            config_dir.mkdir(parents=True, exist_ok=True)
            self._write_atomic(path, settings)
        if self._agent_source is not None:
            # A helper-definition write failure is reported, never raised:
            # the seat-store seed calls this on the credential path.
            try:
                agents = install_agent_definitions(config_dir, self._agent_source)
            except OSError as error:
                agents = AgentInstallReport(
                    path=str(config_dir / AGENT_PROMPTS_DIR),
                    error=f"{type(error).__name__}: {error}",
                )
            report = replace(report, agents=agents)
        return report

    @staticmethod
    def _write_atomic(path: Path, settings: dict[str, object]) -> None:
        """Validated temp file, fsync, atomic replace, directory fsync.

        The original settings.json stays complete and parseable through
        any interruption; its permissions survive the replacement.
        """

        payload = json.dumps(settings, indent=2, sort_keys=True) + "\n"
        json.loads(payload)  # the document must round-trip before it lands
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
        descriptor, temporary = tempfile.mkstemp(
            prefix=".settings-", suffix=".tmp", dir=path.parent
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


def _hook_descriptor(hook: object) -> str:
    """A human-readable, type-aware rendering of ONE hook object.

    Reviewer correction (packet 2): a Stop hook is never assumed to be
    a ``command`` hook -- Claude Code also accepts ``prompt`` and
    ``agent`` types (and possibly others in the future) -- so counting
    and naming a Stop registration must work for any of them, never
    only the ``command`` shape ``_command_of`` recognizes.
    """

    if not isinstance(hook, dict):
        return repr(hook)
    kind = hook.get("type")
    if kind == "command":
        return str(hook.get("command"))
    if kind == "prompt":
        return f"prompt:{hook.get('prompt')!r}"
    if kind == "agent":
        return f"agent:{hook.get('agent')!r}"
    return f"{kind!r} hook: {hook!r}"


def _bindings(
    hooks: Mapping[str, object], event: str
) -> list[tuple[object, dict[str, object]]]:
    """Every hook object under ``event``, of ANY type, paired with its
    entry's matcher -- the same read ``verify_managed_registration``
    and ``stop_conflict_diagnostics`` both need."""

    raw_entries = hooks.get(event)
    if not isinstance(raw_entries, list):
        return []
    found: list[tuple[object, dict[str, object]]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        entry_hooks = entry.get("hooks")
        if not isinstance(entry_hooks, list):
            continue
        for hook in entry_hooks:
            if isinstance(hook, dict):
                found.append((entry.get("matcher"), hook))
    return found


def _stop_registration_diagnostics(hooks: Mapping[str, object]) -> tuple[str, ...]:
    """The Stop-registration half of :func:`verify_managed_registration`,
    exposed on its own (:func:`stop_conflict_diagnostics`) so a caller
    can fail closed on a Stop conflict without requiring the rest of a
    managed profile's cmux-equivalent bindings to already be installed.

    Empty exactly when exactly ONE hook object -- of any type -- sits
    under the ``Stop`` event, and it is a ``command`` hook naming our
    own ``stop-callback`` subcommand.
    """

    entries = _bindings(hooks, "Stop")
    if len(entries) != 1:
        return (
            f"expected exactly one Stop callback, found {len(entries)}: "
            f"{[_hook_descriptor(hook) for _, hook in entries]!r}",
        )
    _matcher, hook = entries[0]
    command = _command_of(hook)
    if command is None or not _is_stop_callback_command(command):
        return (
            "the one Stop callback does not invoke stop-callback: "
            f"{_hook_descriptor(hook)}",
        )
    return ()


def stable_launcher_path(state_dir: Path) -> Path:
    """The deployed stable launcher every installed hook binds to.

    The ONE place the installed launcher's FILE NAME is spelled
    (INFRA-394 stage 3). It stays ``hermes-orchestrator`` deliberately:
    every live ``settings.json``, launchd job and journaled deploy claim
    names that file, so changing the name here is a re-install that
    rewrites hook commands in live settings -- stage 5's job, not this
    stage's. ``<state-dir>/bin/harness`` is ALSO already taken, by the
    INFRA-341 service-bringup launcher (``deploy/launchd.render_harness``),
    which is a different program; binding hooks to that name today would
    point every hook at the bringup script.

    Every matcher compares against this exact path; stage 5 widens them
    in the same change that makes ``harness`` the CLI.
    """

    return state_dir / "bin" / command_names.LEGACY_LAUNCHER


def managed_hook_commands(*, repo_root: Path, state_dir: Path) -> HookCommandSet:
    """The ONE managed command set -- ``hooks-install`` and the
    INFRA-406 seat-store seed both install exactly this.

    INFRA-204: every command binds to the STABLE deployed launcher
    (:func:`stable_launcher_path`), never ``uv run --project`` against a
    mutable checkout and never a commit-specific ``runtimes/<sha>`` path.

    A managed profile registers exactly ONE Stop callback (the composite
    ``stop-callback``), the INFRA-215 PreToolUse ``subagent-gate`` that
    reserves a marked packet at the Agent launch boundary, the INFRA-359
    ``resume-gate`` that gates ``SendMessage(to=agent_id)`` through the
    same worker cap, and the cmux-equivalent bindings this package
    serves itself because a managed launch disables cmux's injection.
    """

    launcher = stable_launcher_path(state_dir)
    base = f"{launcher} --repo-root {repo_root} --state-dir {state_dir}"
    return HookCommandSet(
        stop=f"{base} stop-callback",
        subagent_stop=f"{base} child-stop",
        child_start=f"{base} child-start",
        subagent_gate=(
            f"{base} subagent-gate --freeze-dir {state_dir / 'freezes'}"
        ),
        resume_gate=f"{base} resume-gate",
        cmux_hook=base,
        checkout_guard=f"{base} checkout-guard",
    )


#: INFRA-606: every (problem line, content key) the seat-store seed has
#: already printed in this process (see ``managed_settings_installer``).
_REPORTED_AGENT_PROBLEMS: set[tuple[str, str]] = set()


def managed_settings_installer(
    *, repo_root: Path, state_dir: Path
) -> Callable[[Path], bool]:
    """INFRA-406 finding 1: the ``settings_installer`` seam
    :class:`~hermes_orchestrator.seat_store.SeatStoreSeed` calls with a
    seat-private directory, so a seat that launches from a directory
    ``hooks-install`` has never seen still comes up with the Stop hook
    and the PreToolUse subagent gate.

    Idempotent (the installer's own single sweep). Best-effort by
    design: with no stable launcher deployed there is nothing safe to
    bind to, so it installs nothing and returns ``False`` -- a seed
    never gates a launch, but it does not pretend a hookless directory
    is ready either (INFRA-406 second critique, finding 6: that alias
    keeps launching from its ``profiles.yaml`` directory, which has the
    hooks ``hooks-install`` put there, and the state is reported once
    per alias). ``hooks-install`` still names the refusal loudly.
    """

    def install(config_dir: Path) -> bool:
        if not stable_launcher_path(state_dir).exists():
            return False
        reports = HookInstaller(
            profiles={config_dir.name: config_dir},
            managed=True,
            commands=managed_hook_commands(repo_root=repo_root, state_dir=state_dir),
            agent_source=agent_source_dir(repo_root=repo_root, state_dir=state_dir),
        ).install()
        # INFRA-606: a hand-edited helper definition is never clobbered;
        # say so where the seed runs (it never gates a launch). The seed
        # runs every maintenance tick with a fresh closure, so the dedupe
        # is process-wide: each (line, file content) is said once.
        for report in reports:
            if report.agents is None:
                continue
            for line, key in report.agents.problems():
                if (line, key) in _REPORTED_AGENT_PROBLEMS:
                    continue
                _REPORTED_AGENT_PROBLEMS.add((line, key))
                print(f"hermes-orchestrator: {line}", file=sys.stderr)
        return True

    return install


def _settings_document(settings_path: Path) -> dict[str, object]:
    """``settings_path`` parsed exactly as Claude Code parses it.

    A missing file, an unparseable one or a non-object document is
    "nothing registered" rather than an error: every reader below is a
    read-only diagnostic, never the installer's own validation. The ONE
    place that shape is decided, so two readers can never disagree about
    what an unreadable settings file registers.

    Critique F4: a settings.json that is present but not valid JSON used
    to raise ``JSONDecodeError`` out of ``review_gate_diagnostics`` ->
    ``refuse_missing_review_gate`` -> ``reviewer-seat register``, past
    the one ``except ReviewerSeatRefused``, so the operator got a
    traceback where the typed refusal (which names ``hooks-install``)
    belongs. Unparseable is exactly "the gate is not registered here".
    """

    if not settings_path.exists():
        return {}
    try:
        loaded = json.loads(settings_path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _hooks_document(settings: Mapping[str, object]) -> dict[str, object]:
    """The ``hooks`` object of a settings document, or ``{}`` when it is
    absent or malformed."""

    hooks = settings.get("hooks", {})
    return dict(hooks) if isinstance(hooks, dict) else {}


def stop_conflict_diagnostics(settings_path: Path) -> tuple[str, ...]:
    """Diagnostics naming exactly why ``settings_path``'s effective Stop
    registration is not precisely the one owned composite callback --
    including a foreign non-``command`` (``prompt``/``agent``) Stop
    hook, which a naive command-only count would miss entirely.

    Never raises, and never inspects anything but the ``Stop`` event --
    a caller (``hooks-install``) uses this to fail closed on a Stop
    conflict WITHOUT requiring the rest of a managed install (the
    cmux-equivalent bindings, ``preferredNotifChannel``) to already be
    correct too.
    """

    return _stop_registration_diagnostics(
        _hooks_document(_settings_document(settings_path))
    )


def review_gate_diagnostics(settings_path: Path) -> tuple[str, ...]:
    """The Ponytail review-gate diagnostics for one settings.json, alone.

    Reviewer correction 7aab5ce7 (packet 1): the seat-bind boundary has
    to answer "is THIS profile gated" without also demanding the rest of
    a managed install (a classic profile reports every cmux-equivalent
    binding missing), so the gate check :func:`verify_managed_
    registration` already performs is named here and reused verbatim by
    both -- never re-spelled, so a seat can never be admitted by a
    looser rule than ``hooks-verify`` prints.

    Empty exactly when the file registers precisely one review-gate hook
    under the gate's exact event and matcher, at its exact timeout.
    Never raises: a missing or malformed file reports the gate missing.
    """

    return _review_gate_diagnostics(
        _hooks_document(_settings_document(settings_path))
    )


def _review_gate_diagnostics(hooks: Mapping[str, object]) -> tuple[str, ...]:
    """INFRA-398: the review gate, verified exactly like every other
    managed binding -- by OUR module fragment, never by an exact command
    string a verifier cannot know."""

    gates = [
        hook
        for matcher, hook in _bindings(hooks, REVIEW_GATE_EVENT)
        if matcher == REVIEW_GATE_MATCHER and is_review_gate_hook(hook)
    ]
    gate_label = f"{REVIEW_GATE_EVENT} matcher={REVIEW_GATE_MATCHER!r}"
    if not gates:
        return (
            f"missing ponytail review gate: {gate_label} "
            f"({REVIEW_GATE_FRAGMENT})",
        )
    if len(gates) > 1:
        return (
            f"{gate_label} carries {len(gates)} ponytail review gates, "
            "expected exactly one",
        )
    if gates[0].get("timeout") != REVIEW_GATE_TIMEOUT:
        return (
            f"{gate_label} timeout is {gates[0].get('timeout')!r}, expected "
            f"{REVIEW_GATE_TIMEOUT!r}",
        )
    return ()


@dataclass(frozen=True, slots=True)
class HookRegistration:
    """Every hook Claude Code would actually run, read from a
    settings.json file exactly as Claude Code parses it: every
    ``hooks[<event>][*].hooks[*].command`` -- across every matcher and
    every duplicate, in file order -- plus the top-level
    ``preferredNotifChannel``. Independent of any particular install
    run: this reads whatever is on disk, classic or managed.

    ``stop_callbacks`` (reviewer correction, packet 2) is one type-aware
    descriptor (see :func:`_hook_descriptor`) PER Stop hook object, of
    ANY type -- never only ``command`` hooks -- so ``len(stop_callbacks)``
    is always the TRUE effective Stop count, including a foreign
    ``prompt``/``agent`` hook a command-only count would have missed.
    """

    stop_callbacks: tuple[str, ...]
    events: dict[str, tuple[str, ...]]
    preferred_notif_channel: str | None


def effective_hook_registration(settings_path: Path) -> HookRegistration:
    """Read ``settings_path`` the way Claude Code itself would.

    A missing file, a non-object document, or a malformed ``hooks``
    section all resolve to "no hooks registered" rather than raising --
    this is a read-only diagnostic, not the installer's own validation.
    """

    settings = _settings_document(settings_path)
    hooks = settings.get("hooks", {})
    events: dict[str, tuple[str, ...]] = {}
    if isinstance(hooks, dict):
        for event, entries in hooks.items():
            if not isinstance(entries, list):
                continue
            commands: list[str] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                entry_hooks = entry.get("hooks")
                if not isinstance(entry_hooks, list):
                    continue
                for hook in entry_hooks:
                    command = _command_of(hook)
                    if command is not None:
                        commands.append(command)
            events[str(event)] = tuple(commands)
    stop_hooks_source = hooks if isinstance(hooks, dict) else {}
    stop_callbacks = tuple(
        _hook_descriptor(hook)
        for _matcher, hook in _bindings(stop_hooks_source, "Stop")
    )
    notif = settings.get("preferredNotifChannel")
    return HookRegistration(
        stop_callbacks=stop_callbacks,
        events=events,
        preferred_notif_channel=notif if isinstance(notif, str) else None,
    )


def _cmux_equivalent_command_matches(
    command: str, args: tuple[str, ...], timeout: int
) -> bool:
    """True when ``command`` is SOME base command's own ``cmux-hook``
    adapter invocation for exactly this ``args`` tuple and ``timeout``.

    Matched by suffix, independent of which launcher path or
    ``--repo-root``/``--state-dir`` flags that base command carries --
    ``verify_managed_registration`` is deliberately independent of any
    particular install's configured ``HookCommandSet.cmux_hook``, so it
    can never assert the exact base string a given install used.

    Reviewer correction (packet 2c): the adapter invocation now also
    carries ``--timeout N`` (this event's own registered timeout,
    never a fixed constant) between the ``cmux-hook`` subcommand and
    its forwarded ``args`` -- included in the matched suffix so a
    stale adapter binding from before a timeout changed is reported
    as a genuine mismatch rather than a false "present" match.
    """

    suffix = " " + " ".join(
        (CMUX_HOOK_SUBCOMMAND, "--timeout", str(timeout), *args)
    )
    return command.endswith(suffix)


def verify_managed_registration(settings_path: Path) -> tuple[str, ...]:
    """Diagnostics for a managed profile's settings.json.

    Empty exactly when: exactly one Stop hook object (of any type) is
    registered and it is a ``command`` hook naming ``stop-callback``;
    every ``CMUX_EQUIVALENT_HOOKS`` binding is present under its exact
    event, matcher, timeout, and async flag; and
    ``preferredNotifChannel`` is ``"notifications_disabled"``. Never
    raises -- a missing/malformed file simply reports every expected
    binding missing.
    """

    diagnostics: list[str] = []
    settings = _settings_document(settings_path)
    hooks = _hooks_document(settings)

    diagnostics.extend(_stop_registration_diagnostics(hooks))

    for cmux_hook in CMUX_EQUIVALENT_HOOKS:
        match: dict[str, object] | None = None
        for matcher, hook in _bindings(hooks, cmux_hook.event):
            if matcher != cmux_hook.matcher:
                continue
            command = _command_of(hook)
            if command is None or not _cmux_equivalent_command_matches(
                command, cmux_hook.args, cmux_hook.timeout
            ):
                continue
            match = hook
            break
        label = f"{cmux_hook.event} matcher={cmux_hook.matcher!r}"
        if match is None:
            diagnostics.append(
                f"missing cmux-equivalent hook: {label} "
                f"args={cmux_hook.args!r}"
            )
            continue
        if match.get("timeout") != cmux_hook.timeout:
            diagnostics.append(
                f"{label} timeout is {match.get('timeout')!r}, expected "
                f"{cmux_hook.timeout!r}"
            )
        actual_async = bool(match.get("async", False))
        if actual_async != cmux_hook.is_async:
            diagnostics.append(
                f"{label} async is {actual_async!r}, expected "
                f"{cmux_hook.is_async!r}"
            )

    # INFRA-398: the review gate. The same one check
    # ``review_gate_diagnostics`` exposes on its own, so ``hooks-verify``
    # and the seat-bind refusal (Reviewer correction 7aab5ce7, packet 1)
    # can never disagree about whether a profile is gated. A launch is
    # never refused for it: ``hooks-verify`` prints this diagnostic and
    # ``hook_adoption`` reads it as ``SETTINGS_INVALID``; what IS refused
    # is binding a REVIEW SEAT to an ungated profile
    # (``reviewer_seats.refuse_missing_review_gate``).
    diagnostics.extend(_review_gate_diagnostics(hooks))

    notif = settings.get("preferredNotifChannel")
    if notif != MANAGED_PREFERRED_NOTIF_CHANNEL:
        diagnostics.append(
            f"preferredNotifChannel is {notif!r}, expected "
            f"{MANAGED_PREFERRED_NOTIF_CHANNEL!r}"
        )
    return tuple(diagnostics)

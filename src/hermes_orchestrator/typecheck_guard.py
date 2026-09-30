"""Typecheck guard: route hand-run TypeScript checks through the permit.

INFRA-612 (Reviewer correction 3b45406756b346c49eb52885ee02d455, option
a): a ``tsc --noEmit`` that a child runs directly through Bash bypassed
heavy-job admission entirely. Each one peaks around 4.1 GB, and several
at once drove a 25 GB peak on a 24 GB host.

Admission already exists and is NOT duplicated here (contract section 5:
extend the existing mechanism, never add a second counter).
``command-permit run --class typecheck`` (:mod:`hermes_orchestrator.
command_permits`) first takes one of the seat's INFRA-598 ``heavy``
slots (``seat_heavy_slots``, default 2 per lead session and its
children), then the host-wide exclusive ``typecheck`` lock. So a
typecheck routed through it counts toward the seat's heavy bound AND
runs one at a time across the machine.

Enforcement point, and why: the INFRA-558 checkout guard, the
``PreToolUse:Bash`` hook every managed seat already carries (installed by
``hook_install.managed_hook_commands`` on the stable launcher, not on a
commit-specific runtime path). Claude Code fires a session's PreToolUse
hooks for its sub-agents' tool calls too, so this is the one place that
sees a child's Bash command before it runs. ``checkout_guard.main`` asks
:func:`typecheck_refusal` first, before it loads any config, and blocks
with exit 2 when a segment of the command is an unwrapped TypeScript
check. The refusal names the exact permitted form (the same segment
wrapped in ``hermes-orchestrator command-permit run --class typecheck
--session <lead session>``), and a command already in that form passes.
The guard refuses rather than rewrites: rewriting through
``hookSpecificOutput.updatedInput`` requires ``permissionDecision:
allow``, which would also skip the permission check for the rewritten
command, and a rewrite inside a compound command is harder to get right
than a refusal the child can act on.

What the matcher catches, in any simple command of the Bash text (the
same :func:`hermes_orchestrator.shell_words.command_segments` splitter
both other Bash guards use, so every ``&&``/``;``/``|``/newline/subshell
and ``$(...)`` body is its own command):

* ``tsc`` / ``vue-tsc`` by basename, including ``./node_modules/.bin/tsc``;
* ``node <...>/tsc`` and ``node <...>/typescript/lib/tsc.js``;
* package runners: ``npx``/``pnpx``/``bunx`` (and ``-p``/``--package``),
  ``npm exec``/``npm x``, ``pnpm exec``/``pnpm dlx``, ``yarn exec``/
  ``yarn dlx``, ``bun x``, and the bare-binary forms ``pnpm tsc``,
  ``yarn tsc`` and ``bun tsc``;
* package scripts whose NAME says typecheck: ``npm run``/``pnpm run``/
  ``yarn run``/``bun run`` (and the bare ``pnpm``/``yarn`` forms, plus
  ``yarn workspace <name> ...``) of ``typecheck``, ``type-check``,
  ``tsc``, ``check-types``/``check:types``/``types:check``, optionally
  with a ``:suffix`` such as ``typecheck:web``;
* all of the above behind ``VAR=value`` assignments or the ``env``,
  ``time``, ``nice``, ``nohup``, ``command``, ``exec`` and ``timeout``
  prefixes, and inside ``bash -c``/``sh -c``/``zsh -c`` strings;
* ``command-permit run`` with a class OTHER than ``typecheck`` wrapping
  any of the above (a ``heavy`` slot alone skips the host-wide lock).

What it deliberately passes: ``tsc --version``/``-v``/``--help``/
``-h``/``--init``/``--showConfig`` alone (no program is checked), and
anything already under ``command-permit run --class typecheck``.

What it misses (known, accepted): a typecheck hidden behind a name that
does not say so -- ``npm test``, ``npm run build``, ``make check``, a
shell script, ``turbo``/``nx``/``lerna`` pipelines, lint-staged, or a
Vitest ``--typecheck`` run; a command assembled at run time (``$CMD``,
``eval``, ``xargs``); a tsc started by a background process the child
launched earlier; and anything the splitter cannot read. Like the
checkout guard it sits beside, this guard fails OPEN: unparseable text,
or any internal error, allows the command, because a false refusal
would block ordinary work. A seat whose settings lack the checkout-guard
hook entry gets no enforcement at all.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping, Sequence

from hermes_orchestrator.shell_words import command_segments

#: Executable basenames that ARE a TypeScript check.
TYPECHECK_EXECUTABLES = frozenset({"tsc", "vue-tsc"})

#: Package-script names that say they typecheck.
_TYPECHECK_SCRIPT_RE = re.compile(
    r"^(?:type-?check|tsc|check[-:]?types|types:check)(?::[\w:.-]+)?$"
)

#: ``tsc`` arguments that check no program; alone they are harmless.
_TRIVIAL_TSC_FLAGS = frozenset(
    {"--version", "-v", "--help", "-h", "--init", "--showConfig", "--all"}
)

_PERMIT_CLASS = "typecheck"
_PERMIT_VALUE_FLAGS = frozenset(
    {"--class", "--session", "--timeout", "--cwd", "--declared-class"}
)

_WRAPPERS = frozenset({"time", "nohup", "command", "exec", "builtin"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
_MAX_DEPTH = 4

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: Per-runner flags that take a value, so that value is never read as
#: the executable or script name.
_NPX_VALUE_FLAGS = frozenset({"-p", "--package", "-c", "--call", "-w"})
_NPM_VALUE_FLAGS = frozenset({"-w", "--workspace", "--prefix", "-C"})
_PNPM_VALUE_FLAGS = frozenset(
    {"-F", "--filter", "-C", "--dir", "--workspace-concurrency", "--reporter"}
)
_YARN_VALUE_FLAGS = frozenset({"--cwd"})
_NODE_VALUE_FLAGS = frozenset({"-r", "--require", "--import", "--loader"})


def _basename(token: str) -> str:
    return os.path.basename(token)


def _positionals(tokens: Sequence[str], value_flags: frozenset[str]) -> list[str]:
    """Positionals of ``tokens``, skipping flags and the value after a
    value-taking one; ``--`` ends flag parsing."""

    result: list[str] = []
    skip = False
    for index, token in enumerate(tokens):
        if skip:
            skip = False
            continue
        if token == "--":
            result.extend(tokens[index + 1 :])
            break
        if token in value_flags:
            skip = True
            continue
        if token.startswith("-") and token != "-":
            continue
        result.append(token)
    return result


def _strip_prefixes(tokens: list[str]) -> list[str]:
    """Drop ``VAR=value`` assignments and command prefixes that run the
    rest of the words as the real command."""

    while tokens:
        head = tokens[0]
        if _ASSIGNMENT_RE.match(head):
            tokens = tokens[1:]
            continue
        name = _basename(head)
        if name in _WRAPPERS:
            tokens = tokens[1:]
            while tokens and tokens[0].startswith("-"):
                tokens = tokens[1:]
            continue
        if name == "env":
            tokens = tokens[1:]
            while tokens and (
                tokens[0].startswith("-") or _ASSIGNMENT_RE.match(tokens[0])
            ):
                if tokens[0] in {"-u", "--unset", "-C", "--chdir"}:
                    tokens = tokens[1:]
                tokens = tokens[1:]
            continue
        if name == "nice":
            tokens = tokens[1:]
            while tokens and tokens[0].startswith("-"):
                if tokens[0] == "-n":
                    tokens = tokens[1:]
                tokens = tokens[1:]
            continue
        if name == "timeout":
            tokens = tokens[1:]
            while tokens and tokens[0].startswith("-"):
                if tokens[0] in {"-s", "--signal", "-k", "--kill-after"}:
                    tokens = tokens[1:]
                tokens = tokens[1:]
            tokens = tokens[1:]  # the duration
            continue
        break
    return tokens


def _tsc_is_trivial(arguments: Sequence[str]) -> bool:
    return bool(arguments) and all(arg in _TRIVIAL_TSC_FLAGS for arg in arguments)


def _is_typecheck_binary(name: str, arguments: Sequence[str]) -> bool:
    return _basename(name) in TYPECHECK_EXECUTABLES and not _tsc_is_trivial(arguments)


def _is_typecheck_script(name: str) -> bool:
    return bool(_TYPECHECK_SCRIPT_RE.match(name))


def _after(tokens: Sequence[str], first: str) -> list[str]:
    index = list(tokens).index(first)
    return list(tokens[index + 1 :])


def _binary_or_script(rest: Sequence[str], value_flags: frozenset[str]) -> bool:
    """``pnpm X`` / ``yarn X`` / ``bun X``: X is a script if one exists,
    else a binary -- either way a typecheck name counts."""

    positionals = _positionals(rest, value_flags)
    if not positionals:
        return False
    head = positionals[0]
    if _basename(head) in TYPECHECK_EXECUTABLES:
        return _is_typecheck_binary(head, _after(rest, head))
    return _is_typecheck_script(head)


def _runner_segment(verb: str, rest: list[str]) -> bool:
    if verb in {"npx", "pnpx", "bunx"}:
        positionals = _positionals(rest, _NPX_VALUE_FLAGS)
        return bool(positionals) and _is_typecheck_binary(
            positionals[0], _after(rest, positionals[0])
        )
    if verb == "npm":
        positionals = _positionals(rest, _NPM_VALUE_FLAGS)
        if len(positionals) < 2:
            return False
        sub, target = positionals[0], positionals[1]
        if sub in {"run", "run-script", "rum", "urn"}:
            return _is_typecheck_script(target)
        if sub in {"exec", "x"}:
            return _is_typecheck_binary(target, _after(rest, target))
        return False
    if verb in {"pnpm", "yarn", "bun"}:
        flags = {
            "pnpm": _PNPM_VALUE_FLAGS,
            "yarn": _YARN_VALUE_FLAGS,
            "bun": _YARN_VALUE_FLAGS,
        }[verb]
        positionals = _positionals(rest, flags)
        if not positionals:
            return False
        sub = positionals[0]
        after_sub = _after(rest, sub)
        if verb == "yarn" and sub == "workspace" and len(positionals) >= 2:
            return _runner_segment("yarn", _after(after_sub, positionals[1]))
        if sub in {"run", "run-script"}:
            targets = _positionals(after_sub, flags)
            return bool(targets) and _is_typecheck_script(targets[0])
        if sub in {"exec", "dlx", "x"}:
            targets = _positionals(after_sub, flags)
            return bool(targets) and _is_typecheck_binary(
                targets[0], _after(after_sub, targets[0])
            )
        return _binary_or_script(rest, flags)
    if verb in {"node", "nodejs"}:
        positionals = _positionals(rest, _NODE_VALUE_FLAGS)
        if not positionals:
            return False
        script = positionals[0].replace("\\", "/")
        if _basename(script) in TYPECHECK_EXECUTABLES or script.endswith(
            "typescript/lib/tsc.js"
        ):
            return not _tsc_is_trivial(_after(rest, positionals[0]))
    return False


def _permit_run_class(tokens: Sequence[str]) -> tuple[str | None, list[str]] | None:
    """For ``... command-permit run [flags] [--] argv``: the ``--class``
    value and the wrapped argv. ``None`` when this is not one."""

    for index in range(len(tokens) - 1):
        if tokens[index] == "command-permit" and tokens[index + 1] == "run":
            break
    else:
        return None
    rest = list(tokens[index + 2 :])
    command_class: str | None = None
    position = 0
    while position < len(rest):
        token = rest[position]
        if token == "--":
            position += 1
            break
        if token.startswith("--class="):
            command_class = token.split("=", 1)[1]
            position += 1
            continue
        if token in _PERMIT_VALUE_FLAGS:
            if token == "--class" and position + 1 < len(rest):
                command_class = rest[position + 1]
            position += 2
            continue
        if token.startswith("-"):
            position += 1
            continue
        break
    return command_class, rest[position:]


def _segment_is_unwrapped_typecheck(segment: Sequence[str], depth: int) -> bool:
    if depth > _MAX_DEPTH:
        return False
    permit = _permit_run_class(segment)
    if permit is not None:
        command_class, wrapped = permit
        if command_class == _PERMIT_CLASS:
            return False
        return _segment_is_unwrapped_typecheck(wrapped, depth + 1)
    tokens = _strip_prefixes(list(segment))
    if not tokens:
        return False
    verb = _basename(tokens[0])
    rest = tokens[1:]
    if verb in _SHELLS:
        if "-c" in rest:
            script_index = rest.index("-c") + 1
            if script_index < len(rest):
                nested = command_segments(rest[script_index])
                return bool(nested) and any(
                    _segment_is_unwrapped_typecheck(inner, depth + 1)
                    for inner in nested
                )
        return False
    if _is_typecheck_binary(verb, rest):
        return True
    return _runner_segment(verb, rest)


def unwrapped_typechecks(command: str) -> list[list[str]]:
    """Every simple command in ``command`` that is a TypeScript check
    not already running under ``command-permit run --class typecheck``.
    ``[]`` for unparseable text (fail open)."""

    segments = command_segments(command)
    if not segments:
        return []
    return [
        list(segment)
        for segment in segments
        if _segment_is_unwrapped_typecheck(segment, 0)
    ]


def permitted_form(segment: Sequence[str], session_id: str | None) -> str:
    """The one command that runs ``segment`` under the existing typecheck
    admission. Leading ``VAR=value`` words move behind ``env`` because
    the permit wrapper execs its argv directly, not through a shell."""

    argv = list(segment)
    if argv and _ASSIGNMENT_RE.match(argv[0]):
        argv = ["env", *argv]
    session = ""
    if session_id and _SAFE_SESSION_RE.match(session_id):
        session = f" --session {session_id}"
    return (
        f"hermes-orchestrator command-permit run --class {_PERMIT_CLASS}"
        f"{session} -- {shlex.join(argv)}"
    )


def typecheck_refusal(payload: Mapping[str, object]) -> str | None:
    """The refusal message for one PreToolUse payload whose Bash command
    runs an unwrapped TypeScript check, else ``None`` (allow)."""

    event = payload.get("hook_event_name")
    if event is not None and event != "PreToolUse":
        return None
    tool_name = payload.get("tool_name")
    if tool_name is not None and tool_name != "Bash":
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    found = unwrapped_typechecks(command)
    if not found:
        return None
    session_id = payload.get("session_id")
    session = session_id if isinstance(session_id, str) else None
    forms = "\n".join(f"  {permitted_form(segment, session)}" for segment in found)
    return (
        "typecheck-guard (INFRA-612): a TypeScript check uses about 4 GB and "
        "must take the host-wide typecheck permit (which also counts one of "
        "your seat's heavy slots). Run it through the permit instead, "
        "keeping any surrounding cd/&& as they are:\n" + forms
    )

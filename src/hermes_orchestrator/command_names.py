"""INFRA-394 stage 3: the one place a Harness command name is spelled.

The system is called Harness, and stage 5 will make ``harness <subcommand>``
the CLI through one dispatching program (operator decision on INFRA-394:
bare ``harness`` keeps running bring-up). Until then ``harness`` is NOT the
CLI anywhere an agent types: on this host and on every seat, bare
``harness`` resolves to ``~/.local/bin/harness``, the INFRA-341 bring-up
script, which ignores its arguments and restarts the orchestrator
(``launchctl kickstart -k``), and ``<state-dir>/bin/harness`` is the same
bring-up program. The ``harness`` console script exists only inside a
runtime venv, which is not on any seat's PATH (critique of 16181e8e, F1/F2).

So until stage 5, everything here that PRINTS or TRUSTS a launcher name
uses :data:`CLI_LAUNCHER`, which is :data:`LEGACY_LAUNCHER`:

* **Printing.** A clearing command in a refusal, a runbook line, a
  ``next_command`` -- anything a human or an agent will TYPE -- is spelled
  through :func:`render` / :func:`argv`, and says ``hermes-orchestrator``.
* **Trusting.** A PreToolUse gate that decides whether an ``argv[0]`` is
  this launcher (:func:`is_launcher`) accepts only ``hermes-orchestrator``;
  path matchers compare exactly against ``hook_install.stable_launcher_path``.

Stage 5 flips :data:`CLI_LAUNCHER` (and widens :func:`is_launcher`) in the
same change that installs the dispatching ``harness`` program, so the name
becomes printed and trusted exactly when it becomes true.

:data:`LAUNCHER_BASENAMES` names both spellings for the one matcher where
recognising MORE is a pure tightening: the review gate, which gates
``harness reviewer-fix`` exactly like ``hermes-orchestrator reviewer-fix``
(recognising the launcher can only turn "safe" into "gated" there).

Nothing here renames anything durable. Packet kinds, the runtime adapter
value, the Python package, the distribution, the state directory and the
installed hook command strings are stages 4 and 5. The third-party agent
CLI's own home override and chat verb are on the issue's keep-list and
are never touched -- see ``docs/infra-394-stage3-notes.md`` for the full
stayed-and-why list.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping

#: The launcher's stage-5 name. A console script inside the runtime venv
#: today, NOT the CLI on any seat's PATH (see the module docstring), so
#: nothing prints or trusts it until stage 5.
HARNESS_LAUNCHER = "harness"

#: The name the launcher shipped under. The console script every seat
#: reaches, the stable launcher's file name, what an installed hook says.
LEGACY_LAUNCHER = "hermes-orchestrator"

#: The ONE constant stage 5 flips: the launcher name this package prints
#: for an agent to type and trusts as ``argv[0]``.
CLI_LAUNCHER = LEGACY_LAUNCHER

#: Both basenames, for the review gate only (a pure tightening there).
LAUNCHER_BASENAMES: tuple[str, ...] = (HARNESS_LAUNCHER, LEGACY_LAUNCHER)

#: The strict JSON intent entry (``--json '{...}'``): new name, old name.
HARNESS_INTENT_COMMAND = "harness-command"
LEGACY_INTENT_COMMAND = "hermes-command"

#: Environment-variable prefixes. The runtime READS the Harness spelling
#: first and falls back to the Hermes one; where it SETS a variable for a
#: child or a sidecar it writes BOTH, so a process from either side of
#: this stage reads what it expects.
ENV_PREFIX = "HARNESS_"
LEGACY_ENV_PREFIX = "HERMES_"


def basename(token: str) -> str:
    """The last path segment of one ``argv[0]``-shaped token.

    Deliberately textual (``rsplit("/")``) rather than ``Path``: the
    token may be a bare program name, a relative path, or an absolute
    one, and every caller here only wants the trailing word.
    """

    return token.rsplit("/", 1)[-1]


def is_launcher(token: str) -> bool:
    """Whether one ``argv[0]``-shaped token names the trusted CLI launcher.

    Basename only: ``hermes-orchestrator`` and ``/x/bin/hermes-orchestrator``
    answer True; ``harness`` does not until stage 5 (it is the bring-up
    script on seats). Whether that particular PATH is trusted is a separate
    question every caller still asks for itself (``targets.launchers``).
    """

    return basename(token) == CLI_LAUNCHER


def render(*words: str) -> str:
    """One command line for a human or an agent to type.

    ``hermes-orchestrator ...`` until stage 5 (:data:`CLI_LAUNCHER`).
    """

    return " ".join((CLI_LAUNCHER, *words))


def argv(*words: str) -> list[str]:
    """The same thing as a ``next_command``-shaped argv list."""

    return [CLI_LAUNCHER, *words]


def command_ref(subcommand: str) -> str:
    """The DURABLE reference for one counted launcher transition.

    Deliberately the legacy spelling: this string is recorded against a
    permit and compared later, possibly by a process on the other side of
    this stage, so it is a protocol constant (stage 4), not a print.
    Read it back with :func:`is_command_ref`, never with a literal
    prefix test.
    """

    return f"{LEGACY_LAUNCHER} {subcommand}"


def is_command_ref(reference: str) -> bool:
    """Whether a recorded transition reference names a launcher subcommand."""

    return reference.startswith(f"{LEGACY_LAUNCHER} ")


def env_names(suffix: str) -> tuple[str, ...]:
    """The environment variable names for ``suffix``, preferred first.

    ``env_names("ORCH_SEAT") == ("HARNESS_ORCH_SEAT", "HERMES_ORCH_SEAT")``.
    """

    return (f"{ENV_PREFIX}{suffix}", f"{LEGACY_ENV_PREFIX}{suffix}")


def env(
    suffix: str,
    environ: Mapping[str, str] | None = None,
    default: str | None = None,
) -> str | None:
    """Read one Harness environment variable: new spelling, then old.

    A variable that is present but EMPTY still wins: "set to nothing" is
    a deliberate setting, and falling through to the other spelling on an
    empty value would make an operator's explicit blank unclearable.
    Callers that treat blank as unset keep doing their own ``.strip()``.
    """

    source = os.environ if environ is None else environ
    for name in env_names(suffix):
        if name in source:
            return source[name]
    return default


def export(suffix: str, value: str) -> dict[str, str]:
    """Both spellings of one variable, for an environment being composed.

    Setting both is what lets a child launched by this runtime be read by
    a process from either side of this stage.
    """

    return {name: value for name in env_names(suffix)}


def export_into(
    environment: MutableMapping[str, str], suffix: str, value: str
) -> MutableMapping[str, str]:
    """:func:`export`, applied to a mapping that is being built."""

    environment.update(export(suffix, value))
    return environment

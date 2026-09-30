"""The ONE canonicalisation of the control channel's presented names.

INFRA-394 stage 1. The system is called Harness; ``hermes`` names only
one of the runtimes an adapter can run a role on. The control channel
is part of what every worker and the operator sees -- the MCP server
key Harness generates into ``--mcp-config`` and the ``server:<name>``
token in the Claude Code development-channel dialog (which shows that
config key) -- so it presents as ``harness-control``, and the sidecar's
identity environment is written under both prefixes.

The sidecar's own bytes (``channels/hermes-control``: its manifest name,
``serverInfo`` name and the advertised ``hermes_acknowledge_intake``
tool) are deliberately UNCHANGED (critique of 16181e8e, F5): they are
inside the digested package root every live trust anchor holds, so
changing them would force a manual dialog confirmation on every seat.
That rename rides on the next sidecar change that forces re-trust
anyway.

Nothing about that presentation may break a seat that was launched, or a
trust anchor that was captured, under the old spelling. This module is
the single place where both spellings are reconciled:

* :data:`CHANNEL_ENTRY`, :data:`CHANNEL_SERVER_NAME` and
  :data:`CONTROL_ENV_PREFIX` are what Harness WRITES from now on;
* :data:`LEGACY_CHANNEL_ENTRY`, :data:`LEGACY_CHANNEL_SERVER_NAME` and
  :data:`LEGACY_CONTROL_ENV_PREFIX` are what it still READS;
* :func:`canonical_channel_entry` and :func:`canonical_server_name` map
  either accepted spelling onto the one canonical value, and ``None``
  onto anything else.

Every comparison anywhere in the tree -- trust-anchor capture, the
trust gate's re-derivation, the launch argv template, the dialog
screen scrape, the generated MCP config and its validators -- goes
through these functions, so capture and gate can never disagree about
what the same channel is called. Fail-closed is preserved: an
unrecognised ``server:<name>`` still canonicalises to ``None`` and
still refuses.

Deliberately dependency-free (stdlib only, no imports from this
package) so the modules that must not import each other --
``channel_trust`` never imports cmux, ``cmux`` never imports the trust
gate -- can share one definition instead of mirroring a literal by
value.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: The MCP server key Harness generates. (The sidecar's manifest and
#: ``serverInfo`` still say the legacy name until its next re-trusting
#: change; see the module docstring.)
CHANNEL_SERVER_NAME = "harness-control"

#: The pre-INFRA-394 spelling. Still accepted everywhere: a seat
#: launched before this change carries it in its generated
#: ``--mcp-config``, in its argv, and in its captured trust anchor.
LEGACY_CHANNEL_SERVER_NAME = "hermes-control"

#: Both accepted server names, canonical first.
CHANNEL_SERVER_NAMES: tuple[str, ...] = (
    CHANNEL_SERVER_NAME,
    LEGACY_CHANNEL_SERVER_NAME,
)

#: The development-channel entry token: what
#: ``--dangerously-load-development-channels`` carries on the launch
#: line and what the confirmation dialog displays.
CHANNEL_ENTRY = f"server:{CHANNEL_SERVER_NAME}"

#: The pre-INFRA-394 entry token, still accepted.
LEGACY_CHANNEL_ENTRY = f"server:{LEGACY_CHANNEL_SERVER_NAME}"

#: Both accepted channel entries, canonical first.
CHANNEL_ENTRIES: tuple[str, ...] = (CHANNEL_ENTRY, LEGACY_CHANNEL_ENTRY)

#: The environment-variable prefix the sidecar's identity is delivered
#: under from now on.
CONTROL_ENV_PREFIX = "HARNESS_CONTROL_"

#: The pre-INFRA-394 prefix, the one the sidecar build reads. Written
#: alongside the new one (so the sidecar finds its identity) and
#: read as a fallback (so a config generated before this change still
#: resolves).
LEGACY_CONTROL_ENV_PREFIX = "HERMES_CONTROL_"

#: The seven identity values the launcher writes into the session's
#: MCP config, by unprefixed suffix.
CONTROL_ENV_SUFFIXES: tuple[str, ...] = (
    "SOCKET",
    "PROJECT",
    "CELL",
    "SESSION",
    "PROFILE",
    "GENERATION",
    "CAPABILITY_FILE",
)


def canonical_server_name(value: object) -> str | None:
    """:data:`CHANNEL_SERVER_NAME` for either accepted spelling of the
    control channel's server/manifest name, ``None`` for anything
    else.

    ``None`` is the fail-closed answer: callers refuse on it exactly as
    they refused an unequal literal before."""

    if not isinstance(value, str):
        return None
    if value in CHANNEL_SERVER_NAMES:
        return CHANNEL_SERVER_NAME
    return None


def canonical_channel_entry(value: object) -> str | None:
    """:data:`CHANNEL_ENTRY` for either accepted spelling of the
    development-channel entry token, ``None`` for anything else.

    This is the single comparison the trust gate, the argv template
    matcher and the dialog scrape all use, so an anchor captured with
    ``server:hermes-control`` verifies a launch presenting
    ``server:harness-control`` and vice versa."""

    if not isinstance(value, str):
        return None
    if value in CHANNEL_ENTRIES:
        return CHANNEL_ENTRY
    return None


def is_channel_entry(value: object) -> bool:
    """Whether ``value`` is an accepted development-channel entry."""

    return canonical_channel_entry(value) is not None


def control_env(values: Mapping[str, str]) -> dict[str, str]:
    """The sidecar identity environment, written under BOTH prefixes.

    ``values`` is keyed by unprefixed suffix (``SOCKET``, ``CELL``, …).
    Every value is emitted twice -- once as ``HARNESS_CONTROL_<suffix>``
    and once as ``HERMES_CONTROL_<suffix>`` -- because the config a
    running Harness generates has to be readable by the sidecar build
    that is actually on disk, which may predate this change, and by the
    build that comes after it. The two spellings always carry the same
    value; nothing ever writes one without the other."""

    env: dict[str, str] = {}
    for suffix, value in values.items():
        env[f"{CONTROL_ENV_PREFIX}{suffix}"] = value
        env[f"{LEGACY_CONTROL_ENV_PREFIX}{suffix}"] = value
    return env


def read_control_env(env: Mapping[str, object], suffix: str) -> object | None:
    """One sidecar identity value out of ``env``, new spelling
    preferred, old spelling accepted, ``None`` when neither is
    present."""

    for prefix in (CONTROL_ENV_PREFIX, LEGACY_CONTROL_ENV_PREFIX):
        if f"{prefix}{suffix}" in env:
            return env[f"{prefix}{suffix}"]
    return None


def sole_control_server(servers: object) -> tuple[str, object] | None:
    """The one control-channel server an ``mcpServers`` map declares, as
    ``(key, entry)``, or ``None``.

    ``None`` when ``servers`` is not a mapping, or declares no server
    under an accepted control spelling, or declares more than one (both
    spellings) -- every one of those is a config Harness did not
    generate and must refuse.

    INFRA-511: any OTHER key is a standard MCP connector
    (``standard_mcp.render_standard_entries``) the launcher merged in
    beside the control server, and is ignored here -- a standard server
    can never be named with a control spelling (``StandardMcpServer``
    refuses it), so it can neither shadow nor duplicate this entry. A
    config generated before INFRA-511 (the control server alone) and one
    generated after it (plus standard servers) both answer the same
    control entry, so neither adoption nor restore of a surviving seat
    depends on which side of the change, or which standard list, wrote
    its config."""

    if not isinstance(servers, dict):
        return None
    keys = [key for key in servers if canonical_server_name(key) is not None]
    if len(keys) != 1:
        return None
    [key] = keys
    return key, servers[key]


def control_env_names(suffix: str) -> tuple[str, ...]:
    """Both spellings of one sidecar identity variable, new first."""

    return (
        f"{CONTROL_ENV_PREFIX}{suffix}",
        f"{LEGACY_CONTROL_ENV_PREFIX}{suffix}",
    )


def control_env_matches(env: object, values: Mapping[str, str]) -> bool:
    """Whether ``env`` is EXACTLY the sidecar identity ``values``
    describe, under either prefix.

    As strict as the literal dict comparison it replaces, in both
    directions: no key outside the two accepted spellings of the
    ``values`` suffixes may be present; every suffix must be carried by
    at least one spelling; and where both spellings are present they
    must carry the same value (``control_env`` never writes them
    differently). A config generated before INFRA-394, carrying only
    the ``HERMES_CONTROL_*`` half, matches; so does one generated
    after, carrying both."""

    if not isinstance(env, dict):
        return False
    allowed: set[str] = set()
    for suffix in values:
        allowed.update(control_env_names(suffix))
    if set(env) - allowed:
        return False
    for suffix, expected in values.items():
        present = [env[name] for name in control_env_names(suffix) if name in env]
        if not present or any(value != expected for value in present):
            return False
    return True


def channel_entry_pattern() -> str:
    """A regex source matching exactly one accepted channel entry.

    The ONE place a pattern over the entry token is built, so a
    composed launch command validated by regex accepts the same two
    spellings the trust gate's equality does -- and nothing else."""

    return "(?:" + "|".join(re.escape(entry) for entry in CHANNEL_ENTRIES) + ")"


#: The longest accepted channel entry, for command-length bounds.
CHANNEL_ENTRY_MAX_LENGTH = max(len(entry) for entry in CHANNEL_ENTRIES)

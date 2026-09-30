"""Resolve the Coordinator (Orchestrator) workspace identity (INFRA-287).

Before this module, ``runtime.open_runtime`` (the daemon) constructed
``OrchestratorWorkspaceLifecycle`` with no ``name``/``title``/
``session_name`` at all -- silently taking the legacy defaults
(``name="orchestrator"``, ``title="Orchestrator"``,
``session_name = session_name or name``) -- while the manual
``orchestrator-workspace ensure|smoke`` CLI boundary passed its own
``--name``/``--title``/``--session`` flags (same legacy defaults, but
independently derived). Nothing forced the two boundaries to agree, and
there was no validated, explicitly configured Coordinator workspace
identity either could bind to.

:func:`resolve_coordinator_identity` is now the ONLY place either launch
boundary derives the identity: given the loaded :class:`~hermes_orchestrator
.config.Settings` and each boundary's own explicit overrides (``None`` for
"caller did not ask"), it returns one :class:`ResolvedCoordinatorIdentity`.
When ``settings.coordinator_workspace`` is configured (a version-2 topology
whose global orchestrator template declared a ``workspace:`` block), every
explicit override must be absent or exactly equal to the configured value
-- a CLI operator may only ever repeat the configured identity, never
silently substitute a different one -- and the result is that configured
identity. When unconfigured, the legacy defaults resolve exactly as they
did before this module existed, so an unconfigured deployment's behavior
is unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_orchestrator.config import Settings

# Byte-identical to today's pre-INFRA-287 hard-coded defaults
# (``orchestrator_workspace.OrchestratorWorkspaceLifecycle.__init__``'s
# own ``name``/``title`` defaults, and the CLI's former ``--name``/
# ``--title`` argparse defaults).
LEGACY_WORKSPACE_NAME = "orchestrator"
LEGACY_WORKSPACE_TITLE = "Orchestrator"

# Mirrors ``config._SESSION_NAME`` / ``orchestrator_workspace._NAME`` /
# ``role_topology._WORKSPACE_TOKEN_PATTERN`` exactly -- duplicated
# locally rather than imported, so this module never has to import
# ``config.py`` at module scope (``Settings`` is a ``TYPE_CHECKING``-only
# import to avoid a cycle: ``config.py`` will hold a
# ``coordinator_workspace`` field but need not import this module).
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class CoordinatorIdentityConflict(ValueError):
    """An explicit override disagrees with the configured identity, or
    an unconfigured identity fails the bounded-token grammar."""


@dataclass(frozen=True, slots=True)
class ResolvedCoordinatorIdentity:
    """The one Coordinator workspace identity both launch boundaries
    compose ``OrchestratorWorkspaceLifecycle`` with."""

    name: str
    session_name: str
    title: str
    configured: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "session_name": self.session_name,
            "title": self.title,
            "configured": self.configured,
        }


def resolve_coordinator_identity(
    settings: Settings,
    *,
    name: str | None = None,
    title: str | None = None,
    session_name: str | None = None,
) -> ResolvedCoordinatorIdentity:
    """Resolve the Coordinator workspace identity for one launch.

    ``name``/``title``/``session_name`` are the caller's explicit
    overrides (the CLI's ``--name``/``--title``/``--session`` flags;
    the daemon passes none of them). ``None`` means "the caller did not
    ask" -- it never means "the caller asked for the empty string".
    """

    configured = settings.coordinator_workspace
    if configured is not None:
        conflicts: list[str] = []
        if name is not None and name != configured.name:
            conflicts.append(
                f"name (configured {configured.name!r}, requested {name!r})"
            )
        if title is not None and title != configured.title:
            conflicts.append(
                f"title (configured {configured.title!r}, requested {title!r})"
            )
        if session_name is not None and session_name != configured.session_name:
            conflicts.append(
                "session_name (configured "
                f"{configured.session_name!r}, requested {session_name!r})"
            )
        if conflicts:
            raise CoordinatorIdentityConflict(
                "requested Coordinator workspace identity conflicts with "
                "the configured identity in config/roles.yaml: "
                + "; ".join(conflicts)
            )
        return ResolvedCoordinatorIdentity(
            name=configured.name,
            session_name=configured.session_name,
            title=configured.title,
            configured=True,
        )

    resolved_name = name or LEGACY_WORKSPACE_NAME
    resolved_title = title or LEGACY_WORKSPACE_TITLE
    resolved_session = session_name or resolved_name
    if _TOKEN_PATTERN.fullmatch(resolved_name) is None:
        raise CoordinatorIdentityConflict(
            f"Coordinator workspace name {resolved_name!r} must be one "
            "bounded token"
        )
    if _TOKEN_PATTERN.fullmatch(resolved_session) is None:
        raise CoordinatorIdentityConflict(
            f"Coordinator workspace session_name {resolved_session!r} "
            "must be one bounded token"
        )
    return ResolvedCoordinatorIdentity(
        name=resolved_name,
        session_name=resolved_session,
        title=resolved_title,
        configured=False,
    )

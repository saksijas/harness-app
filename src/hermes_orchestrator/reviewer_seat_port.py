"""The runtime-neutral reviewing-seat surface (INFRA-393 Slice 2).

``codex_queue.CodexQueueDelivery`` today accepts an ``owner_start``
collaborator typed only as ``Any`` and duck-types it at call sites
(``getattr(owner, "thread_transcript", None)``,
``hasattr(owner, "thread_activity")``) -- there was never a declared
contract for what a "reviewing seat" needs to expose, only the one
concrete implementation (``codex_desktop_ipc.OwnerTurnStarter``) that
happens to satisfy whatever ``codex_queue.py`` reaches for.

:class:`ReviewerSeatPort` names that surface explicitly: discover the
desktop window (or, for a future non-Codex seat, whatever "owner"
means for that runtime) that owns a reviewing thread, read its live
activity and transcript, and start a turn on it. It changes no
behavior -- ``OwnerTurnStarter`` already satisfies it structurally
(see ``tests/test_role_runtime_adapters.py``'s conformance test) -- it
only gives ``owner_start`` a real type instead of ``Any``, so a future
non-Codex reviewing-seat adapter has a contract to implement rather
than a set of ``getattr`` calls to reverse-engineer.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from hermes_orchestrator.codex_desktop_ipc import (
    OwnerStartOutcome,
    ThreadActivity,
    ThreadTranscript,
)


@runtime_checkable
class ReviewerSeatPort(Protocol):
    """Exactly the surface ``codex_queue.CodexQueueDelivery`` uses from
    its ``owner_start`` collaborator today, read directly off
    ``codex_desktop_ipc.OwnerTurnStarter``'s public methods."""

    async def discover_owner(
        self, thread_id: str, *, register: bool = True
    ) -> str | None: ...

    async def thread_activity(
        self,
        thread_id: str,
        *,
        register: bool = True,
        owner_client_id: str | None = None,
    ) -> ThreadActivity: ...

    async def thread_transcript(
        self, thread_id: str, *, owner_client_id: str | None = None
    ) -> ThreadTranscript | None: ...

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome: ...

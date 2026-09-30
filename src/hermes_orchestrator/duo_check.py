"""One repeatable liveness check for a Builder/Merger pair.

Endpoint health and candidate handoff are deliberately separate facts.  The
former actively round-trips the Builder's registered sidecar and reads the
exact persisted Merger task through Codex App Server -- or, for a project
whose Merger is a seat (INFRA-417), proves the exact bound Reviewer seat
from its durable rows (``probe_merger_seat``).  The latter is a
read-only proof over one immutable candidate's durable submission, admission,
and review records.  A transport check can therefore never stand in for a
missing handoff again.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.channel_hub import MAX_LINE_BYTES, hub_socket_path
from hermes_orchestrator.codex_merger import AdmissionProof, admission_proof_defect
from hermes_orchestrator.codex_rpc import CodexRpcClient, app_server_command
from hermes_orchestrator.db import Database
from hermes_orchestrator.role_runtime_adapters import RoleRuntimeUnsupported
from hermes_orchestrator.role_runtime_adapters import (
    resolve as resolve_role_runtime_adapter,
)

# INFRA-397 correction: the remedy text this module used to own now
# lives in a leaf module ``roles status``' seat view can reach without
# dragging ``codex_rpc``/``channel_hub`` into a pure read. Re-exported
# under this module's own name: every caller and test is unchanged, and
# the two surfaces can no longer diverge.
from hermes_orchestrator.seat_remedies import seat_not_bound_remedy

_REQUIRE_RANK = {
    "endpoints": 0,
    "submitted": 1,
    "reviewer-admitted": 2,
    "reviewed": 3,
}


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: str
    detail: str
    required: bool
    evidence: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "required": self.required,
        }
        if self.evidence is not None:
            payload["evidence"] = dict(self.evidence)
        return payload


@dataclass(frozen=True, slots=True)
class ProbeResult:
    ok: bool
    detail: str
    evidence: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class DuoReport:
    project_key: str
    issue_id: str | None
    candidate_sha: str | None
    required_stage: str
    checks: tuple[Check, ...]

    @property
    def green(self) -> bool:
        return all(check.status == "PASS" for check in self.checks if check.required)

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "candidate_sha": self.candidate_sha,
            "required_stage": self.required_stage,
            "green": self.green,
            "checks": [check.as_dict() for check in self.checks],
        }


class RpcClient(Protocol):
    async def start(self) -> None: ...

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


BuilderProbe = Callable[[str, float], Awaitable[ProbeResult]]
MergerProbe = Callable[[str, int, str, str, float], Awaitable[ProbeResult]]


def _check(
    name: str,
    ok: bool,
    detail: str,
    *,
    required: bool,
    evidence: dict[str, object] | None = None,
) -> Check:
    return Check(
        name=name,
        status="PASS" if ok else "FAIL",
        detail=detail,
        required=required,
        evidence=evidence,
    )


def _blocked(name: str, detail: str, *, required: bool) -> Check:
    return Check(name=name, status="BLOCKED", detail=detail, required=required)


def _builder_identity(
    database: Database, project_key: str
) -> tuple[Check, dict[str, object] | None]:
    rows = database.execute(
        "SELECT DISTINCT c.cell_id, c.session_id, c.profile_alias, w.generation, "
        "w.cmux_surface_uuid, p.content_hash AS package_hash, "
        "r.role AS package_role "
        "FROM project_cells AS c "
        "JOIN worker_bindings AS w ON w.cell_id = c.cell_id "
        "AND w.session_id = c.session_id AND w.profile_alias = c.profile_alias "
        "AND w.state = 'active' "
        "JOIN cmux_surface_bindings AS s ON s.cell_id = c.cell_id "
        "AND s.session_id = c.session_id AND s.generation = w.generation "
        "AND s.profile_alias = c.profile_alias "
        "AND s.surface_uuid = w.cmux_surface_uuid AND s.state = 'active' "
        "JOIN seat_package_bindings AS p ON p.seat_id = c.cell_id "
        "AND p.generation = w.generation "
        "JOIN role_package_snapshots AS r ON r.content_hash = p.content_hash "
        "WHERE c.project_key = ? AND c.lane_role = 'development' "
        "AND c.state = 'active'",
        (project_key,),
    ).fetchall()
    if len(rows) != 1:
        return (
            _check(
                "builder_identity",
                False,
                f"expected one active packaged Builder identity; found {len(rows)}",
                required=True,
            ),
            None,
        )
    row = rows[0]
    evidence = {
        "cell_id": str(row["cell_id"]),
        "session_id": str(row["session_id"]),
        "generation": int(row["generation"]),
        "profile_alias": str(row["profile_alias"]),
        "surface_uuid": str(row["cmux_surface_uuid"]),
        "package_hash": str(row["package_hash"]),
    }
    packaged = row["package_role"] == "implementer"
    return (
        _check(
            "builder_identity",
            packaged,
            "one active Builder cell, worker, surface, and role package agree"
            if packaged
            else "the active Builder identity has no bound role package",
            required=True,
            evidence=evidence,
        ),
        evidence,
    )


#: Merger stack factories driven through an owner connection (the
#: Codex App Server). A merger package naming any other registered
#: runtime belongs to a seat that receives packets. Mirrors
#: ``cli._OWNER_DRIVEN_MERGER_FACTORIES``.
_OWNER_DRIVEN_MERGER_FACTORIES = frozenset({"build_codex_merger_stack"})

#: The runtime ``probe_merger_seat`` stamps on the :class:`SeatRef` it
#: hands to the deliverer's shared derivation -- the same value
#: ``merge_flow`` and ``cli`` build the real resolver with. Carried for
#: completeness only: ``seat_matches_channel`` (and so
#: ``seat_not_ready_reason``) proves cell, worker generation and session
#: and never reads the runtime string, and the probe only runs at all
#: for a seat-routed merger package (``_merger_is_seat``).
SEAT_ROUTED_RUNTIME = "claude-code"


def _merger_is_seat(database: Database, project_key: str) -> bool:
    """Is the project's reviewer channel bound to a SEAT merger package?
    Read from the durable package bound at the channel key -- ``duo-check``
    has no topology in hand. ``False`` for no channel, no package, or a
    Codex package, so a Codex project's report is unchanged."""

    row = database.execute(
        "SELECT r.canonical_json AS package_json FROM reviewer_channels AS c "
        "JOIN seat_package_bindings AS p ON p.seat_id = c.thread_id "
        "AND p.generation = c.generation "
        "JOIN role_package_snapshots AS r ON r.content_hash = p.content_hash "
        "WHERE c.project_key = ? AND r.role = 'merger'",
        (project_key,),
    ).fetchone()
    if row is None:
        return False
    try:
        package = json.loads(str(row["package_json"]))
        runtime = package["binding"]["runtime"]
        adapter = resolve_role_runtime_adapter("merger", str(runtime))
    except (KeyError, TypeError, ValueError, RoleRuntimeUnsupported):
        return False
    return adapter.factory_hook not in _OWNER_DRIVEN_MERGER_FACTORIES


def _merger_identity(
    database: Database, project_key: str
) -> tuple[Check, dict[str, object] | None]:
    row = database.execute(
        "SELECT c.thread_id, c.generation, c.state, c.model, c.provider, "
        "c.model_verified_at, c.contract_version, p.content_hash AS package_hash, "
        "r.role AS package_role, r.canonical_json AS package_json "
        "FROM reviewer_channels AS c "
        "JOIN seat_package_bindings AS p ON p.seat_id = c.thread_id "
        "AND p.generation = c.generation "
        "JOIN role_package_snapshots AS r ON r.content_hash = p.content_hash "
        "WHERE c.project_key = ?",
        (project_key,),
    ).fetchone()
    if row is None:
        return (
            _check(
                "merger_identity",
                False,
                "no reviewer channel is registered for the project",
                required=True,
            ),
            None,
        )
    evidence = {
        "thread_id": str(row["thread_id"]),
        "generation": int(row["generation"]),
        "state": str(row["state"]),
        "model": str(row["model"] or ""),
        "provider": str(row["provider"] or ""),
        "contract_version": str(row["contract_version"] or ""),
        "package_hash": str(row["package_hash"]),
    }
    package_matches = False
    try:
        package = json.loads(str(row["package_json"]))
        binding = package.get("binding") if isinstance(package, dict) else None
        binding_runtime = binding.get("runtime") if isinstance(binding, dict) else None
        try:
            resolve_role_runtime_adapter("merger", str(binding_runtime))
            runtime_registered = True
        except RoleRuntimeUnsupported:
            runtime_registered = False
        package_matches = (
            row["package_role"] == "merger"
            and isinstance(binding, dict)
            and runtime_registered
            and binding.get("model") == row["model"]
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        package_matches = False
    ready = (
        row["state"] == "ready"
        and bool(row["model"])
        and bool(row["provider"])
        and bool(row["model_verified_at"])
        and package_matches
    )
    return (
        _check(
            "merger_identity",
            ready,
            "the ready Merger task, generation, model, and role package agree"
            if ready
            else "the Merger channel is present but its identity is not fully proven",
            required=True,
            evidence=evidence,
        ),
        evidence,
    )


#: ``seat_handoff_outcome``'s fixed outcome strings (the third,
#: ``queued behind <event_id>``, names the holder).
SEAT_HANDOFF_DISPATCHED = "dispatched; admission pending the Reviewer's fetch"
SEAT_HANDOFF_WAITING = "waiting for a Reviewer seat"
SEAT_HANDOFF_QUEUED_PREFIX = "queued behind "


def seat_handoff_outcome(
    database: Database, *, project_key: str, event_id: str
) -> str | None:
    """For a SEAT-routed project: the legitimate state a registered,
    not-yet-admitted wake is waiting in, or ``None`` when it is in none
    (a real handoff failure). A pure read.

    A seat's admission is asynchronous by design -- the packet is
    dispatched, and the ``channel_receipt`` admission commits only after
    the Reviewer fetches it -- so "registered but not admitted" is the
    NORMAL result of a successful ``candidate submit``. Three durable
    shapes are a verified handoff, decided from exact identities only:

    * :data:`SEAT_HANDOFF_WAITING` -- the project has no ``ready``
      reviewer channel, or the channel's cell has no ACTIVE worker
      binding, or that binding is not the exact seat the channel
      generation was bound to (``seat_matches_channel``). These are the
      typed waits ``channel_unavailable``/``seat_unbound``/
      ``seat_generation_stale``: the wake is durably ``pending`` and
      ``reviewer-seat bind|rotate`` releases it.
    * :data:`SEAT_HANDOFF_DISPATCHED` -- the wake's dispatch receipt
      names the CURRENT channel ``(thread_id, generation)`` and a
      ``seat_packets`` row under that exact ``dispatch_key`` is
      ``published`` or ``received``.
    * ``queued behind <event_id>`` -- another wake holds the project's
      one-at-a-time reviewer: ``delivered``/``admitted``, an unexpired
      ``claimed``, or the seat dispatch holder
      (``codex_merger._seat_dispatch_holder``).

    Anything else -- a ``pending`` wake on a bound seat that is neither
    dispatched nor queued, a ``deferred``/``rejected`` one -- is ``None``.
    """

    from datetime import UTC, datetime

    from hermes_orchestrator.codex_merger import _seat_dispatch_holder
    from hermes_orchestrator.reviewer_channel_store import seat_matches_channel
    from hermes_orchestrator.transport_state import (
        WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED,
        WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY,
    )

    wake = database.execute(
        "SELECT state, dispatch_key, dispatch_thread_id, dispatch_generation "
        "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    if wake is None or str(wake["state"]) not in ("pending", "claimed"):
        return None
    channel = database.execute(
        "SELECT thread_id, generation, state FROM reviewer_channels "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if channel is None or str(channel["state"]) != "ready":
        return SEAT_HANDOFF_WAITING
    thread_id = str(channel["thread_id"])
    generation = int(channel["generation"])
    active = database.execute(
        "SELECT generation, session_id FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (thread_id,),
    ).fetchone()
    if active is None or not seat_matches_channel(
        database,
        project_key,
        thread_id=thread_id,
        channel_generation=generation,
        cell_id=thread_id,
        worker_generation=int(active["generation"]),
        session_id=str(active["session_id"]),
    ):
        return SEAT_HANDOFF_WAITING
    if (
        wake["dispatch_key"] is not None
        and wake["dispatch_thread_id"] == thread_id
        and wake["dispatch_generation"] == generation
        and database.execute(
            "SELECT 1 FROM seat_packets WHERE dispatch_key = ? "
            "AND project_key = ? AND state IN ('published', 'received')",
            (str(wake["dispatch_key"]), project_key),
        ).fetchone()
        is not None
    ):
        return SEAT_HANDOFF_DISPATCHED
    unconditional = tuple(sorted(WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY))
    conditional = tuple(sorted(WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED))
    holder = database.execute(
        "SELECT event_id FROM wake_deliveries WHERE project_key = ? "
        f"AND event_id != ? AND (state IN ({','.join('?' * len(unconditional))}) "
        f"OR (state IN ({','.join('?' * len(conditional))}) "
        "AND claim_expires_at IS NOT NULL AND claim_expires_at > ?)) "
        "ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (
            project_key,
            event_id,
            *unconditional,
            *conditional,
            datetime.now(UTC).isoformat(),
        ),
    ).fetchone()
    holder_id = (
        str(holder["event_id"])
        if holder is not None
        else _seat_dispatch_holder(database, project_key)  # type: ignore[arg-type]
    )
    if holder_id is not None and holder_id != event_id:
        return f"{SEAT_HANDOFF_QUEUED_PREFIX}{holder_id}"
    return None


def _candidate_checks(
    database: Database,
    *,
    project_key: str,
    issue_id: str | None,
    candidate_sha: str | None,
    merger: dict[str, object] | None,
    required_stage: str,
    seat_routed: bool = False,
) -> tuple[Check, Check, Check]:
    submitted_required = _REQUIRE_RANK[required_stage] >= 1
    admitted_required = _REQUIRE_RANK[required_stage] >= 2
    reviewed_required = _REQUIRE_RANK[required_stage] >= 3
    if issue_id is None or candidate_sha is None:
        detail = "pass both --issue and --candidate to assert a real handoff"
        return (
            _blocked("candidate_submitted", detail, required=submitted_required),
            _blocked("reviewer_admitted", detail, required=admitted_required),
            _blocked("review_recorded", detail, required=reviewed_required),
        )

    provenance = database.execute(
        "SELECT * FROM candidate_provenance WHERE project_key = ? "
        "AND issue_id = ? AND candidate_sha = ?",
        (project_key, issue_id, candidate_sha),
    ).fetchone()
    wake = None
    if provenance is not None:
        wake = database.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ? "
            "AND issue_id = ? AND candidate_sha = ?",
            (project_key, provenance["event_id"], issue_id, candidate_sha),
        ).fetchone()
    submitted = (
        wake is not None
        and provenance is not None
        and provenance["capture_state"] == "captured"
        and provenance["event_id"] == wake["event_id"]
    )
    event_id = str(wake["event_id"]) if wake is not None else None
    submission = _check(
        "candidate_submitted",
        submitted,
        "the exact candidate has an immutable wake and captured provenance"
        if submitted
        else "candidate_not_submitted: no complete durable submission for this SHA",
        required=submitted_required,
        evidence=(
            None
            if wake is None
            else {"event_id": event_id or "", "wake_state": str(wake["state"])}
        ),
    )

    if not submitted or merger is None:
        admitted = _blocked(
            "reviewer_admitted",
            "candidate submission and Merger identity must pass first",
            required=admitted_required,
        )
    else:
        proof_ok = False
        try:
            proof = AdmissionProof.from_json(str(wake["admission_proof_json"]))
            proof_ok = (
                admission_proof_defect(
                    proof,
                    project_key=project_key,
                    event_id=str(wake["event_id"]),
                    thread_id=str(merger["thread_id"]),
                    generation=int(merger["generation"]),
                )
                is None
                and proof.issue_id == issue_id
                and proof.candidate_sha == candidate_sha
                and proof.dispatch_key == wake["dispatch_key"]
                and proof.thread_id == wake["dispatch_thread_id"]
                and proof.generation == wake["dispatch_generation"]
                and proof.dispatched_at == wake["dispatched_at"]
                and proof.input_digest == wake["input_digest"]
                and proof.admitted_at == wake["admitted_at"]
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            proof_ok = False
        same_merger = (
            wake["thread_id"] == merger["thread_id"]
            and wake["generation"] == merger["generation"]
            and wake["dispatch_thread_id"] == merger["thread_id"]
            and wake["dispatch_generation"] == merger["generation"]
        )
        admitted_ok = (
            wake["state"] in ("delivered", "admitted", "completed")
            and bool(wake["admitted_at"])
            and bool(wake["admission_kind"])
            and proof_ok
            and same_merger
        )
        admitted = _check(
            "reviewer_admitted",
            admitted_ok,
            "the exact candidate was admitted by the current Merger identity"
            if admitted_ok
            else "the exact candidate has no matching Merger admission proof",
            required=admitted_required,
            evidence={"event_id": event_id or "", "wake_state": str(wake["state"])},
        )

    if seat_routed and submitted and admitted.status != "PASS":
        # A seat admits asynchronously: name the legitimate wait this
        # exact wake is in. The check itself stays unpassed -- it is not
        # admitted -- and ``candidate submit`` reads ``handoff_outcome``.
        assert event_id is not None
        handoff_outcome = seat_handoff_outcome(
            database, project_key=project_key, event_id=event_id
        )
        if handoff_outcome is not None:
            admitted = Check(
                name=admitted.name,
                status=admitted.status,
                detail=f"not admitted yet: {handoff_outcome}",
                required=admitted.required,
                evidence={
                    "event_id": event_id,
                    "wake_state": str(wake["state"]),
                    "handoff_outcome": handoff_outcome,
                },
            )

    review = None
    if event_id is not None:
        review = database.execute(
            "SELECT review_id, reviewed_sha, state, pr_number FROM reviews "
            "WHERE project_key = ? AND issue_id = ? AND event_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id, event_id),
        ).fetchone()
    reviewed_ok = review is not None and review["reviewed_sha"] == candidate_sha
    reviewed = _check(
        "review_recorded",
        reviewed_ok,
        "a review outcome is durably bound to the exact handoff event"
        if reviewed_ok
        else "no review record for this exact SHA is bound to the handoff event",
        required=reviewed_required,
        evidence=(
            None
            if review is None
            else {
                "review_id": str(review["review_id"]),
                "reviewed_sha": str(review["reviewed_sha"]),
                "state": str(review["state"]),
                "pr_number": int(review["pr_number"]),
            }
        ),
    )
    return submission, admitted, reviewed


def candidate_handoff_checks(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    candidate_sha: str,
    seat_routed: bool = False,
) -> tuple[Check, Check]:
    """Return the exact durable submission and current-Merger admission checks.

    ``seat_routed`` (the project's Merger is a seat that receives
    packets): an unadmitted wake's check additionally carries
    ``evidence["handoff_outcome"]`` when it is legitimately dispatched,
    queued or waiting for a seat (:func:`seat_handoff_outcome`).
    """

    # One deferred read transaction keeps the channel identity, provenance,
    # dispatch receipt, and admission proof on the same SQLite snapshot. A
    # savepoint also composes safely if a future caller already owns a
    # transaction on this connection.
    database.execute("SAVEPOINT duo_check_handoff")
    try:
        merger_check, merger = _merger_identity(database, project_key)
        submitted, admitted, _ = _candidate_checks(
            database,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            merger=merger if merger_check.status == "PASS" else None,
            required_stage="reviewer-admitted",
            seat_routed=seat_routed,
        )
    except BaseException:
        database.execute("ROLLBACK TO duo_check_handoff")
        database.execute("RELEASE duo_check_handoff")
        raise
    database.execute("RELEASE duo_check_handoff")
    return submitted, admitted


async def probe_builder_socket(
    socket_path: Path, project_key: str, timeout: float
) -> ProbeResult:
    nonce = uuid.uuid4().hex
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            request = {
                "op": "probe",
                "proto": 1,
                "project": project_key,
                "nonce": nonce,
                "timeout_ms": min(30_000, max(1, int(timeout * 1000))),
            }
            writer.write((json.dumps(request) + "\n").encode("utf-8"))
            await writer.drain()
            line = await reader.readline()
        if not line or len(line) > MAX_LINE_BYTES:
            return ProbeResult(False, "Builder probe returned no valid response")
        response = json.loads(line)
        if (
            not isinstance(response, dict)
            or response.get("op") != "probe_ok"
            or response.get("nonce") != nonce
            or response.get("project") != project_key
        ):
            reason = response.get("reason") if isinstance(response, dict) else None
            return ProbeResult(False, str(reason or "Builder probe was refused"))
        evidence = {
            key: response[key]
            for key in ("cell_id", "session_id", "generation")
            if key in response
        }
        return ProbeResult(
            True, "nonce returned through the live Builder sidecar", evidence
        )
    except (TimeoutError, OSError, ValueError, json.JSONDecodeError) as error:
        return ProbeResult(False, f"Builder channel probe failed: {error}")
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


async def probe_merger_task(
    thread_id: str,
    generation: int,
    expected_model: str,
    expected_provider: str,
    timeout: float,
    *,
    rpc_factory: Callable[[], RpcClient] | None = None,
) -> ProbeResult:
    client = (
        rpc_factory()
        if rpc_factory is not None
        else CodexRpcClient(app_server_command(), project_key="duo-check")
    )
    try:
        async with asyncio.timeout(timeout):
            await client.start()
            result = await client.request(
                "thread/read", {"threadId": thread_id}, timeout
            )
        if not isinstance(result, dict):
            return ProbeResult(False, "Merger task read returned an invalid result")
        thread = result.get("thread")
        if not isinstance(thread, dict):
            return ProbeResult(False, "Merger task read returned no thread")
        native_thread_id = thread.get("id")
        model = thread.get("model")
        provider = thread.get("modelProvider")
        if (
            native_thread_id != thread_id
            or model != expected_model
            or provider != expected_provider
        ):
            return ProbeResult(
                False,
                "Merger task identity differs from its durable channel: "
                f"observed {native_thread_id!r} {model!r}/{provider!r}, "
                f"expected {thread_id!r} {expected_model!r}/{expected_provider!r}",
                {
                    "thread_id": native_thread_id,
                    "generation": generation,
                    "model": model,
                    "provider": provider,
                },
            )
        return ProbeResult(
            True,
            "the exact Merger task answered through Codex App Server",
            {
                "thread_id": native_thread_id,
                "generation": generation,
                "status": str((thread.get("status") or {}).get("type", "unknown"))
                if isinstance(thread.get("status"), dict)
                else str(thread.get("status") or "unknown"),
            },
        )
    except (TimeoutError, OSError, RuntimeError, ValueError) as error:
        return ProbeResult(False, f"Merger task probe failed: {error}")
    finally:
        with suppress(TimeoutError, OSError, RuntimeError):
            await asyncio.wait_for(client.close(), timeout=0.5)


def probe_merger_seat(
    database: Database, project_key: str, thread_id: str, generation: int
) -> ProbeResult:
    """The Merger "transport" of a SEAT-routed project (INFRA-417): what
    the durable rows alone prove, with no process probe and no App Server.

    A seat receives durable packets, so its endpoint is healthy exactly
    when :func:`seat_handoff_outcome`'s own rule holds: the channel's cell
    has an ACTIVE ``worker_bindings`` row and that row is the exact seat
    this channel generation was bound to (``seat_matches_channel``).
    Anything else is the typed not-ready ``seat_unbound`` /
    ``seat_generation_stale`` a delivery would refuse with, naming the
    command that cures it. The last packet the seat fetched is evidence
    only -- an idle seat has fetched nothing and is still healthy.

    Correction c4d82b8f: both the ACTIVE-binding read and the staleness
    rule are the deliverer's own -- ``claude_merger_delivery``'s
    :func:`~hermes_orchestrator.claude_merger_delivery.active_seat_ref`
    and :func:`~hermes_orchestrator.claude_merger_delivery.seat_not_ready_reason`,
    the exact pair :meth:`ClaudeMergerDelivery._seat_refusal` classifies
    a delivery with -- so this probe cannot disagree with the refusal it
    predicts. Imported inside the function because
    ``claude_merger_delivery`` imports the Codex merger stack that
    imports this module's callers.
    """

    from hermes_orchestrator.claude_merger_delivery import (
        active_seat_ref,
        seat_not_ready_reason,
    )

    seat_ref = active_seat_ref(
        database,
        project_key,
        thread_id=thread_id,
        runtime=SEAT_ROUTED_RUNTIME,
    )
    reason = seat_not_ready_reason(
        database,
        project_key,
        thread_id=thread_id,
        generation=generation,
        seat_ref=seat_ref,
    )
    if reason == "seat_unbound":
        return ProbeResult(
            False,
            "seat_unbound: no active Reviewer seat is bound to the ready "
            f"channel; {seat_not_bound_remedy(project_key)}",
        )
    if reason is not None:
        assert seat_ref is not None
        return ProbeResult(
            False,
            f"{reason}: the active Reviewer seat is not the one "
            f"channel generation {generation} was bound to; "
            + seat_not_bound_remedy(
                project_key,
                session_id=seat_ref.session_id,
                generation=seat_ref.generation,
            ),
        )
    active = seat_ref
    assert active is not None
    fetched = database.execute(
        "SELECT MAX(received_at) AS received_at FROM seat_packets "
        "WHERE project_key = ? AND seat_id = ?",
        (project_key, thread_id),
    ).fetchone()
    return ProbeResult(
        True,
        "the exact Reviewer seat is bound to the ready channel",
        {
            "thread_id": thread_id,
            "generation": generation,
            "session_id": active.session_id,
            "worker_generation": active.generation,
            "last_packet_fetched_at": fetched["received_at"],
        },
    )


async def check_duo(
    database: Database,
    *,
    state_dir: Path,
    project_key: str,
    issue_id: str | None,
    candidate_sha: str | None,
    required_stage: str,
    timeout: float,
    builder_probe: BuilderProbe | None = None,
    merger_probe: MergerProbe | None = None,
) -> DuoReport:
    if required_stage not in _REQUIRE_RANK:
        raise ValueError(f"unknown required stage {required_stage!r}")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if (issue_id is None) != (candidate_sha is None):
        raise ValueError("--issue and --candidate must be supplied together")
    if _REQUIRE_RANK[required_stage] > 0 and candidate_sha is None:
        raise ValueError(f"--require {required_stage} needs --issue and --candidate")

    builder_check, builder = _builder_identity(database, project_key)
    merger_check, merger = _merger_identity(database, project_key)

    builder_result = ProbeResult(False, "Builder identity must pass first")
    merger_result = ProbeResult(False, "Merger identity must pass first")
    calls: list[Awaitable[ProbeResult]] = []
    labels: list[str] = []
    if builder is not None and builder_check.status == "PASS":
        labels.append("builder")
        if builder_probe is None:
            calls.append(
                probe_builder_socket(hub_socket_path(state_dir), project_key, timeout)
            )
        else:
            calls.append(builder_probe(project_key, timeout))
    # INFRA-417: a seat-routed project has no App Server task to read; its
    # Merger endpoint is answered from the durable seat rows instead. A
    # Codex-routed project probes exactly as before.
    seat_routed = _merger_is_seat(database, project_key)
    if merger is not None and merger_check.status == "PASS" and seat_routed:
        merger_result = probe_merger_seat(
            database,
            project_key,
            str(merger["thread_id"]),
            int(merger["generation"]),
        )
    elif merger is not None and merger_check.status == "PASS":
        labels.append("merger")
        probe = merger_probe or probe_merger_task
        calls.append(
            probe(
                str(merger["thread_id"]),
                int(merger["generation"]),
                str(merger["model"]),
                str(merger["provider"]),
                timeout,
            )
        )
    if calls:
        results = await asyncio.gather(*calls)
        for label, result in zip(labels, results, strict=True):
            if label == "builder":
                builder_result = result
            else:
                merger_result = result
    builder_after_check, builder_after = _builder_identity(database, project_key)
    merger_after_check, merger_after = _merger_identity(database, project_key)
    builder_transport_matches = bool(
        builder is not None
        and builder_result.evidence is not None
        and all(
            builder_result.evidence.get(key) == builder[key]
            for key in ("cell_id", "session_id", "generation")
        )
    )
    merger_transport_matches = bool(
        merger is not None
        and merger_result.evidence is not None
        and merger_result.evidence.get("thread_id") == merger["thread_id"]
        and merger_result.evidence.get("generation") == merger["generation"]
    )
    identities_stable = (
        builder_after_check.status == "PASS"
        and merger_after_check.status == "PASS"
        and builder_after == builder
        and merger_after == merger
        and builder_transport_matches
        and merger_transport_matches
    )
    round_trip_ok = builder_result.ok and merger_result.ok and identities_stable
    round_trip = _check(
        "round_trip",
        round_trip_ok,
        (
            "the Builder transport answered an active probe and the exact "
            "Reviewer seat is bound"
            if seat_routed
            else "both exact endpoint transports answered active probes"
        )
        if round_trip_ok
        else (
            f"Builder: {builder_result.detail}; Merger: {merger_result.detail}; "
            f"identities_stable={str(identities_stable).lower()}"
        ),
        required=True,
        evidence={
            "builder": builder_result.evidence or {},
            "merger": merger_result.evidence or {},
        },
    )
    handoff = _candidate_checks(
        database,
        project_key=project_key,
        issue_id=issue_id,
        candidate_sha=candidate_sha,
        merger=merger_after if merger_after_check.status == "PASS" else None,
        required_stage=required_stage,
        seat_routed=seat_routed,
    )
    return DuoReport(
        project_key=project_key,
        issue_id=issue_id,
        candidate_sha=candidate_sha,
        required_stage=required_stage,
        checks=(builder_check, merger_check, round_trip, *handoff),
    )

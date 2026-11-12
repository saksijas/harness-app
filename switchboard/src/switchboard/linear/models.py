"""Linear objects as Switchboard reads them (M4L spec §1, §4). Frozen; built
only by linear.client's parsers, which reject anything malformed."""

from dataclasses import dataclass

STATE_RANK = {
    "triage": 0,
    "backlog": 1,
    "unstarted": 2,
    "started": 3,
    "completed": 4,
    "canceled": 4,
}
CLOSED_TYPES = frozenset({"completed", "canceled"})


@dataclass(frozen=True)
class Viewer:
    id: str
    name: str
    email: str
    org_url_key: str
    org_name: str


@dataclass(frozen=True)
class Label:
    id: str
    name: str
    # M4L wave-1 fixes (I2): when the workspace label last changed (a
    # rename): provenance fails closed when it changed after the add. None
    # (unknown) fails closed too; the client always sets it.
    updated_at: str | None = None


@dataclass(frozen=True)
class TeamState:
    id: str
    name: str
    type: str
    position: float


@dataclass(frozen=True)
class IssueSummary:
    id: str
    identifier: str
    title: str
    url: str
    updated_at: str
    state_id: str
    state_name: str
    state_type: str
    team_id: str
    team_key: str
    project_id: str | None
    project_name: str | None
    assignee_id: str | None
    labels: tuple[Label, ...]

    def has_label(self, name: str) -> bool:
        return any(lb.name.casefold() == name.casefold() for lb in self.labels)

    def label_id(self, name: str) -> str | None:
        return next(
            (lb.id for lb in self.labels if lb.name.casefold() == name.casefold()),
            None,
        )


@dataclass(frozen=True)
class Comment:
    id: str
    body: str
    created_at: str
    user_id: str | None
    user_name: str
    bot: bool


@dataclass(frozen=True)
class HistoryEntry:
    id: str
    created_at: str
    actor_id: str | None
    added_label_ids: tuple[str, ...]
    actor_name: str | None = None  # for "labelled by Ana" (spec §5.1)


@dataclass(frozen=True)
class IssueDetail:
    summary: IssueSummary
    description: str
    comments: tuple[Comment, ...]  # oldest first
    history: tuple[HistoryEntry, ...]  # oldest first
    creator_id: str | None  # a label set at creation has no history entry
    # False when Linear said there is more history than we read (spec §5.1:
    # an unseen label add fails closed to needs_confirmation).
    history_complete: bool
    # M4L wave-1 fixes (I2): the issue's creation time, for a label set at
    # creation. None (unknown) fails closed.
    created_at: str | None = None


@dataclass(frozen=True)
class Page:
    nodes: tuple[IssueSummary, ...]
    has_next: bool
    end_cursor: str | None


@dataclass(frozen=True)
class Budget:
    remaining: int | None
    reset_at: str | None  # ISO-8601 UTC


# 082 (spec 2026-11-12-082 D3): one open issue the ticket judge may weigh
@dataclass(frozen=True)
class TicketCandidate:
    summary: IssueSummary
    description: str
    created_at: str


# end 082

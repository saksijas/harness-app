"""Scoped permission grants (yolo mode, widened; replaces task
t_a76a90244a0f "let the operator delegate permission approvals").

A grant is (repo or `*`, roles or `*`, request kinds or `*`, an optional
expiry). While one covers a Claude run's asked call, Core answers it inside
`runtimes/policy.decide` before any question is raised: no model, no
orchestrator, deterministic. Every call answered that way is a
`permission.auto_allowed` event on the run (grant id, tool, a short
summary).

Where grants come from:
- `repos.yaml` `yolo: true`: the config-level grant `(repo, *, *)`, id
  `yolo:<alias>` (never stored; editing the file is the only way);
- the operator: the dashboard's "Permission grants" card, `/grants` in
  Telegram, `POST /api/grants`, `switchboard grants add`;
- the orchestrator may only PROPOSE one (`propose_grant`): a `proposed`
  row the operator turns into a grant with Grant / Grant for 1 hour, or
  declines with No. Nothing the orchestrator does creates a grant.

What no grant covers is `policy.request_kind` returning None (web tools, a
Skill call, AskUserQuestion, edits outside the worktree, commands outside
the sandbox), plus Codex approvals (never consulted), the orchestrator's own
session (orchestrator/policy.py never reads grants) and every operator gate
(they are not permission questions).
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from switchboard.core.store import iso, new_id
from switchboard.runtimes.policy import REQUEST_KINDS

if TYPE_CHECKING:
    from switchboard.config import Config
    from switchboard.core.service import Core

ROLES = ("planner", "builder", "reviewer", "stack_reviewer", "manual")
KINDS = REQUEST_KINDS
ANY = "*"
STATUSES = ("proposed", "active", "revoked", "declined")
# persona snapshot role -> grant role (a run without a step is "manual")
PERSONA_ROLES = {
    "plan": "planner",
    "build": "builder",
    "review": "reviewer",
    "review_stack": "stack_reviewer",
}
ROLE_LABELS = {
    "planner": "Planner",
    "builder": "Builder",
    "reviewer": "Reviewer",
    "stack_reviewer": "Stack Reviewer",
    "manual": "manual",
}
KIND_LABELS = {
    "bash": "Bash",
    "edit_in_worktree": "edits inside the worktree",
    "read": "reads inside the worktree",
    "other_tool": "other tools (MCP)",
    "bash_read": "read-only commands inside the worktree",  # chat approvals
}
HOUR = timedelta(hours=1)
MAX_REASON = 500
YOLO_PREFIX = "yolo:"


class GrantError(ValueError):
    """A grant that cannot be made or changed; the message says why."""


@dataclass(frozen=True)
class Grant:
    id: str
    repo: str
    roles: tuple[str, ...]
    kinds: tuple[str, ...]
    expires_at: str | None
    status: str
    reason: str
    created_by: str
    created_at: str
    decided_at: str | None = None
    source: str = "db"  # "config" for a repos.yaml yolo grant

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Grant":
        return cls(
            id=row["id"],
            repo=row["repo"],
            roles=tuple(json.loads(row["roles_json"])),
            kinds=tuple(json.loads(row["kinds_json"])),
            expires_at=row["expires_at"],
            status=row["status"],
            reason=row["reason"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
        )

    def covers(self, repo: str, role: str, kind: str) -> bool:
        return (
            self.repo in (ANY, repo)
            and (ANY in self.roles or role in self.roles)
            and (ANY in self.kinds or kind in self.kinds)
        )

    def live(self, now: str) -> bool:
        return self.status == "active" and (
            self.expires_at is None or self.expires_at > now
        )

    def describe(self) -> str:
        """Plain words: "Bash for Planner runs on app"."""
        return f"{_kinds_text(self.kinds)} for {_roles_text(self.roles)} runs on " + (
            "every repo" if self.repo == ANY else self.repo
        )

    def question(self) -> str:
        """The proposal as the operator reads it."""
        return f"Allow {self.describe()} without asking?"

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo": self.repo,
            "roles": list(self.roles),
            "kinds": list(self.kinds),
            "expires_at": self.expires_at,
            "status": self.status,
            "reason": self.reason,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "source": self.source,
            "text": self.describe(),
        }


def _kinds_text(kinds: tuple[str, ...]) -> str:
    if ANY in kinds:
        return "every request (Bash, edits and reads inside the worktree, other tools)"
    # chat approvals: what an approval card's "Always allow reading code" makes
    if set(kinds) == {"read", "bash_read"}:
        return "reading code (read-only tools and commands inside the worktree)"
    return ", ".join(KIND_LABELS.get(k, k) for k in kinds)


def _roles_text(roles: tuple[str, ...]) -> str:
    if ANY in roles:
        return "all"
    return ", ".join(ROLE_LABELS.get(r, r) for r in roles)


def _scope(
    repo: str, roles: Any, kinds: Any, repos: tuple[str, ...] | None
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    if not isinstance(repo, str) or not repo:
        raise GrantError("a grant needs a repo alias or *")
    if repo != ANY and repos is not None and repo not in repos:
        raise GrantError(f"no repo {repo!r}; one of {sorted(repos)} or *")
    out = []
    for name, values, allowed in (("roles", roles, ROLES), ("kinds", kinds, KINDS)):
        if isinstance(values, str):
            values = [v.strip() for v in values.split(",") if v.strip()]
        if not isinstance(values, list | tuple) or not values:
            raise GrantError(f"a grant needs {name}: * or some of {list(allowed)}")
        values = tuple(dict.fromkeys(str(v) for v in values))
        if ANY in values:
            values = (ANY,)
        elif bad := [v for v in values if v not in allowed]:
            raise GrantError(f"unknown {name} {bad}; use * or {list(allowed)}")
        out.append(values)
    return repo, out[0], out[1]


def _insert(
    core: "Core",
    *,
    repo: str,
    roles: tuple[str, ...],
    kinds: tuple[str, ...],
    expires_at: str | None,
    status: str,
    reason: str,
    by: str,
    event: str,
) -> Grant:
    grant_id = new_id("gr")
    now = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO permission_grants (id, repo, roles_json, kinds_json,"
            " expires_at, status, reason, created_by, created_at, decided_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                grant_id,
                repo,
                json.dumps(list(roles)),
                json.dumps(list(kinds)),
                expires_at,
                status,
                reason[:MAX_REASON],
                by,
                now,
                now if status == "active" else None,
            ),
        )
        core._event(
            "grant", grant_id, event, repo=repo, roles=list(roles),
            kinds=list(kinds), expires_at=expires_at, by=by,
        )  # fmt: skip
    return get(core, grant_id)


def create(
    core: "Core",
    *,
    repo: str,
    roles: Any,
    kinds: Any,
    by: str,
    expires_at: datetime | None = None,
    reason: str = "",
    repos: tuple[str, ...] | None = None,
) -> Grant:
    """An active grant, made by the operator (`by`: the surface's name)."""
    if by == "orchestrator":
        raise GrantError("the orchestrator may only propose a grant")
    repo, roles, kinds = _scope(repo, roles, kinds, repos)
    expiry = None
    if expires_at is not None:
        if expires_at <= core.clock():
            raise GrantError("the expiry is in the past")
        expiry = iso(expires_at)
    return _insert(
        core, repo=repo, roles=roles, kinds=kinds, expires_at=expiry,
        status="active", reason=reason, by=by, event="grant.created",
    )  # fmt: skip


def propose(
    core: "Core",
    *,
    repo: str,
    roles: Any,
    kinds: Any,
    reason: str,
    repos: tuple[str, ...] | None = None,
) -> Grant:
    """A proposal (the orchestrator's `propose_grant`): grants nothing until
    the operator answers it (`answer_proposal`)."""
    repo, roles, kinds = _scope(repo, roles, kinds, repos)
    return _insert(
        core, repo=repo, roles=roles, kinds=kinds, expires_at=None,
        status="proposed", reason=reason, by="orchestrator",
        event="grant.proposed",
    )  # fmt: skip


ANSWERS = ("grant", "hour", "no")
ANSWER_LABELS = {"grant": "Grant", "hour": "Grant for 1 hour", "no": "No"}


def answer_proposal(core: "Core", grant_id: str, choice: str, *, by: str) -> Grant:
    """The operator's tap on a proposal (compare-and-set: only a pending
    proposal changes). `by` is the operator's surface, never the
    orchestrator."""
    if by == "orchestrator":
        raise GrantError("only the operator answers a grant proposal")
    if choice not in ANSWERS:
        raise GrantError(f"answer one of {list(ANSWERS)}")
    status = "declined" if choice == "no" else "active"
    expiry = iso(core.clock() + HOUR) if choice == "hour" else None
    now = core.now()
    with core.tx():
        cur = core.conn.execute(
            "UPDATE permission_grants SET status = ?, expires_at = ?,"
            " decided_at = ?, created_by = ? WHERE id = ? AND status = 'proposed'",
            (status, expiry, now, by, grant_id),
        )
        if cur.rowcount == 1:
            core._event(
                "grant", grant_id,
                "grant.declined" if status == "declined" else "grant.created",
                by=by, choice=choice, expires_at=expiry,
            )  # fmt: skip
    grant = get(core, grant_id)
    if cur.rowcount != 1:
        raise GrantError(f"grant {grant_id} is already {grant.status}")
    return grant


def revoke(core: "Core", grant_id: str, *, by: str) -> Grant:
    if grant_id.startswith(YOLO_PREFIX):
        # Pair Task 20: yolo may be inherited from switchboard.yaml
        alias = grant_id.removeprefix(YOLO_PREFIX)
        raise GrantError(
            f"{grant_id} comes from the config: set yolo: false on {alias} in"
            " repos.yaml to revoke it"
        )
        # end Pair Task 20
    now = core.now()
    with core.tx():
        cur = core.conn.execute(
            "UPDATE permission_grants SET status = 'revoked', decided_at = ?"
            " WHERE id = ? AND status IN ('active', 'proposed')",
            (now, grant_id),
        )
        if cur.rowcount == 1:
            core._event("grant", grant_id, "grant.revoked", by=by)
    grant = get(core, grant_id)
    if cur.rowcount != 1:
        raise GrantError(f"grant {grant_id} is already {grant.status}")
    return grant


def get(core: "Core", grant_id: str) -> Grant:
    row = core.conn.execute(
        "SELECT * FROM permission_grants WHERE id = ?", (grant_id,)
    ).fetchone()
    if row is None:
        raise GrantError(f"no grant {grant_id}")
    return Grant.from_row(row)


def stored(core: "Core", statuses: tuple[str, ...] = STATUSES) -> list[Grant]:
    marks = ",".join("?" * len(statuses))
    rows = core.conn.execute(
        f"SELECT * FROM permission_grants WHERE status IN ({marks}) ORDER BY rowid",
        statuses,
    )
    return [Grant.from_row(r) for r in rows]


def config_grants(config: "Config") -> list[Grant]:
    """repos.yaml `yolo: true`, as the grant (repo, *, *).
    Pair Task 20: or switchboard.yaml's `yolo` inherited (config.repo_yolo);
    the reason names the source."""
    from switchboard.config import repo_yolo

    return [
        Grant(
            id=f"{YOLO_PREFIX}{r.alias}",
            repo=r.alias,
            roles=(ANY,),
            kinds=(ANY,),
            expires_at=None,
            status="active",
            reason=(  # Pair Task 20
                "repos.yaml yolo: true"
                if r.yolo is not None
                else "switchboard.yaml yolo: true (inherited)"
            ),
            created_by="config",
            created_at="",
            source="config",
        )
        for r in config.repos
        if repo_yolo(config, r.alias)  # Pair Task 20
    ]


def active(core: "Core", config: "Config | None" = None) -> list[Grant]:
    """Every grant in force now: the config's first, then the stored ones
    that are active and not expired."""
    now = core.now()
    out = config_grants(config) if config is not None else []
    return out + [g for g in stored(core, ("active",)) if g.live(now)]


def proposals(core: "Core") -> list[Grant]:
    return stored(core, ("proposed",))


def find(
    core: "Core", config: "Config | None", repo: str, role: str, kind: str
) -> str | None:
    """The id of the first grant in force covering (repo, role, kind)."""
    for grant in active(core, config):
        if grant.covers(repo, role, kind):
            return grant.id
    return None


def summarize(tool: str, tool_input: Any) -> str:
    """A short, single-line summary of a request for the audit event."""
    data = tool_input if isinstance(tool_input, dict) else {}
    for key in ("command", "file_path", "notebook_path", "path", "pattern"):
        value = data.get(key)
        if isinstance(value, str) and value:
            text = " ".join(value.split())
            return f"{tool}: {text[:200]}"
    return tool

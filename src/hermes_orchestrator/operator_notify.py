"""INFRA-622: operator notifications off-screen.

One notifier pass tells the operator, away from the dashboard, that
something needs them: a decision is waiting, a merge landed green or the
integration branch went red, a seat stalled or is short of workers, the
daemon or the dashboard is down, or host pressure is blocking work. Every
message links to the dashboard.

Nothing here detects a condition on its own. Each kind reads the
authority that already owns it:

==================== =====================================================
kind                 source
==================== =====================================================
decision_needed      pending ``operator_decisions`` rows (INFRA-190/604)
candidate_merged     ``ci_merge_ledger`` rows ``resolved`` (merged, CI
                     green) for the projects named in ``merged_projects``
integration_ci_red   :func:`hermes_orchestrator.red_run.open_red_rows`,
                     one notice per open red run
seat_stalled         the stall surface's ``lead_idle`` stalls
                     (:func:`hermes_orchestrator.stall_surface.build_stall_summary`)
worker_shortfall     the latest ``lead_seat.worker_shortfall`` event per
                     seat when it says short (INFRA-606)
daemon_down          the ``daemon_tick`` dispatch block
                     (:func:`hermes_orchestrator.explain.dispatch_blocks`),
                     only from a pass run outside the daemon
dashboard_down       the supervised console's ``background_jobs`` row
                     (INFRA-559) not running past a grace period
host_pressure        :func:`hermes_orchestrator.resources.read_host_pressure`
                     holding children, or free disk below the heavy-job
                     floor
==================== =====================================================

The outbox is the existing ``external_effects`` table (adapter
:data:`ADAPTER`, operation = the kind), with the execution-claim columns
migration 0111 added. No table is added.

Review contract (docs/review-contract.md section 1):

* **Entry point.** The daemon's maintenance pass
  (``cli._daemon_operator_notify_tick``) and ``tools notify``, which a
  scheduler outside the daemon runs so a dead daemon is still reported.
  Both call :meth:`OperatorNotifier.run_pass`.
* **State change.** Record: one transaction inserts one ``pending`` row
  per new notice (``INSERT OR IGNORE`` on the effect id), turns a row
  completed as ``cleared`` back into ``pending`` when its condition
  returns, and completes, as ``cleared``, the unclaimed pending rows
  whose condition is gone or whose kind is disabled.
  Send: per kind, one transaction claims every due pending row under one
  ``send:<send_id>`` claim, then one message goes to the sink, then one
  transaction completes those rows as ``sent``. A failed send clears the
  claim and records ``attempts``/``last_error``/``next_attempt_at`` on
  the row, which stays ``pending``.
* **Identity.** The effect id is ``operator_notify:<kind>:<sha256 of the
  stable key>``: a decision id, a merge sha, a red run's root merge, a
  stall's identity and start, a shortfall event id, a stale tick's last
  sample, a console failure run, a pressure episode's first sample. The
  same condition always maps to the same row.
* **Retry and recovery.** A replay of the same evidence inserts nothing
  (the effect id exists) and sends nothing (the row is no longer
  pending). A crash after the record and before the send leaves the row
  ``pending``; the next pass sends it once. A crash after the claim
  leaves a ``send:<id>`` claim; once it expires the next pass takes it
  over with a compare-and-set on the expiry (same owner, a new expiry)
  and resends THAT batch under the same send id, rate limit aside (the
  send was already counted). Two passes recovering the same expired
  claim cannot both send: the loser's compare-and-set matches nothing.
  The journal sink skips a send id it already wrote, so it converges on
  one line; an HTTP transport cannot be asked, so a crash after the
  HTTP call succeeded and before the completion commit can repeat that
  one message. A competing pass loses the claim
  compare-and-set and leaves the rows as found.
* **Rate limit.** At most one message per kind per window
  (``kinds.<kind>.window_seconds``, :data:`DEFAULT_WINDOWS`). Rows that
  arrive inside the window stay ``pending`` and go out together as one
  message when it opens. Nothing is dropped.
* **Refusal.** None. A missing credential or a transport error is a
  failed attempt on the row, retried with capped backoff; it never
  gates other work (wind-down and project decommission ignore this
  adapter).

Credentials are never in the config: a transport names an environment
variable or a file, read at send time, checked against the bot-token
shape before any URL is built and scrubbed from any error text. The only
subprocess a pass can start is the ``sysctl`` memory-pressure probe
:func:`hermes_orchestrator.resources.read_host_pressure` may run for
``host_pressure``; it carries no credential, so none can reach an argv.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol
from urllib.parse import quote

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from hermes_orchestrator.config import PolicyConfig
    from hermes_orchestrator.db import Database

NOTIFICATIONS_CONFIG_FILENAME = "notifications.yaml"
ADAPTER = "operator_notify"

Kind = Literal[
    "decision_needed",
    "candidate_merged",
    "integration_ci_red",
    "seat_stalled",
    "worker_shortfall",
    "daemon_down",
    "dashboard_down",
    "host_pressure",
]
KINDS: tuple[str, ...] = (
    "decision_needed",
    "candidate_merged",
    "integration_ci_red",
    "seat_stalled",
    "worker_shortfall",
    "daemon_down",
    "dashboard_down",
    "host_pressure",
)

#: Minimum seconds between two messages of one kind.
DEFAULT_WINDOWS: Mapping[str, int] = {
    "decision_needed": 300,
    "candidate_merged": 900,
    "integration_ci_red": 1800,
    "seat_stalled": 1800,
    "worker_shortfall": 3600,
    "daemon_down": 3600,
    "dashboard_down": 3600,
    "host_pressure": 3600,
}

TITLES: Mapping[str, str] = {
    "decision_needed": "Decision needed",
    "candidate_merged": "Merged, CI green",
    "integration_ci_red": "Integration CI red",
    "seat_stalled": "Seat stalled",
    "worker_shortfall": "Seat short of workers",
    "daemon_down": "Daemon down",
    "dashboard_down": "Dashboard down",
    "host_pressure": "Host pressure blocking work",
}

#: A console that has not been running for this long is down.
DASHBOARD_DOWN_GRACE = timedelta(seconds=120)
#: Resource samples walked back to find where a pressure episode began.
_EPISODE_SCAN_LIMIT = 2000
#: Lines listed in one message before "and N more".
_LINES_SHOWN = 5
_LINE_LIMIT = 300
_BATCH_LIMIT = 50
BACKOFF_BASE_SECONDS = 60.0
BACKOFF_MAX_SECONDS = 1800.0
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CHAT_ID = re.compile(r"^(-?[0-9]{1,20}|@[A-Za-z0-9_]{5,64})$")
#: A Telegram bot token; anything else never reaches a URL.
_BOT_TOKEN = re.compile(r"^[0-9]+:[A-Za-z0-9_-]+$")
TELEGRAM_API = "https://api.telegram.org"


# -- configuration -------------------------------------------------------------


class NotifyKindConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    window_seconds: int | None = Field(default=None, ge=0)


class JournalSinkConfig(BaseModel):
    """Append each message to a local JSONL file (the default sink)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["journal"] = "journal"
    #: Default ``<state_dir>/notifications/sent.jsonl``.
    path: str | None = None

    @model_validator(mode="after")
    def _absolute_path(self) -> JournalSinkConfig:
        if self.path is not None and not Path(self.path).is_absolute():
            raise ValueError("journal sink path must be an absolute path")
        return self


class TelegramSinkConfig(BaseModel):
    """Telegram Bot API ``sendMessage``. The bot token is referenced,
    never stored: ``credential_env`` names an environment variable of the
    process running the pass, or ``credential_file`` an absolute path
    whose content is the token."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["telegram"]
    chat_id: str
    credential_env: str | None = None
    credential_file: str | None = None

    @model_validator(mode="after")
    def _one_credential_reference(self) -> TelegramSinkConfig:
        if (self.credential_env is None) == (self.credential_file is None):
            raise ValueError(
                "telegram sink needs exactly one of credential_env or credential_file"
            )
        if self.credential_env is not None and not _ENV_NAME.fullmatch(
            self.credential_env
        ):
            raise ValueError("credential_env must be an environment variable name")
        if (
            self.credential_file is not None
            and not Path(self.credential_file).is_absolute()
        ):
            raise ValueError("credential_file must be an absolute path")
        if not _CHAT_ID.fullmatch(self.chat_id):
            raise ValueError("chat_id must be a numeric id or an @channel name")
        return self


SinkConfig = Annotated[
    JournalSinkConfig | TelegramSinkConfig, Field(discriminator="kind")
]


class NotificationsConfig(BaseModel):
    """``config/notifications.yaml``. Absent (the default) sends nothing
    and writes nothing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    #: The dashboard as the operator's phone reaches it, e.g.
    #: ``https://host.tailnet.ts.net/dashboard``. Default: the loopback
    #: console (``orchestrator_workspace.default_console_url``).
    dashboard_url: str | None = None
    sink: SinkConfig = Field(default_factory=JournalSinkConfig)
    kinds: dict[Kind, NotifyKindConfig] = Field(default_factory=dict)
    #: Projects whose green merges are important enough to announce.
    #: Empty: ``candidate_merged`` never fires.
    merged_projects: tuple[str, ...] = ()
    #: How far back an event-shaped source (a merge, a shortfall flip)
    #: is still announced; also bounds the first pass after enabling.
    lookback_hours: int = Field(default=24, ge=1, le=24 * 14)
    claim_ttl_seconds: int = Field(default=300, ge=30)

    @model_validator(mode="after")
    def _url_shape(self) -> NotificationsConfig:
        if self.dashboard_url is not None and not re.match(
            r"^https?://[^\s/]+", self.dashboard_url
        ):
            raise ValueError("dashboard_url must be an http(s) URL")
        return self

    def kind_enabled(self, kind: str) -> bool:
        entry = self.kinds.get(kind)  # type: ignore[call-overload]
        return entry is None or entry.enabled

    def window(self, kind: str) -> timedelta:
        entry = self.kinds.get(kind)  # type: ignore[call-overload]
        seconds = (
            entry.window_seconds
            if entry is not None and entry.window_seconds is not None
            else DEFAULT_WINDOWS[kind]
        )
        return timedelta(seconds=seconds)


class NotificationsConfigError(ValueError):
    """``config/notifications.yaml`` exists but does not validate."""


def load_notifications_config(config_dir: Path) -> NotificationsConfig:
    """Load ``<config_dir>/notifications.yaml``; absent means disabled."""

    path = config_dir / NOTIFICATIONS_CONFIG_FILENAME
    if not path.exists():
        return NotificationsConfig()
    try:
        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        return NotificationsConfig.model_validate(document or {})
    except (OSError, yaml.YAMLError, ValueError) as error:
        raise NotificationsConfigError(
            f"{path}: {' '.join(str(error).split())}"
        ) from None


# -- notices -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Notice:
    """One condition worth a message, with its stable identity."""

    kind: str
    key: str
    subject: str
    line: str
    #: ``(project_key, issue_id)`` for an issue-scoped notice.
    issue: tuple[str, str] | None = None

    @property
    def effect_id(self) -> str:
        digest = hashlib.sha256(self.key.encode("utf-8")).hexdigest()[:32]
        return f"{ADAPTER}:{self.kind}:{digest}"

    def request(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key": self.key,
            "subject": self.subject,
            "line": self.line,
            "issue": None if self.issue is None else list(self.issue),
        }


class Reader(Protocol):
    def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> sqlite3.Cursor: ...


@dataclass(frozen=True, slots=True)
class CollectContext:
    now: datetime
    config: NotificationsConfig
    policy: PolicyConfig | None
    detect_daemon_down: bool
    os_pressure: Callable[[], str | None] | None
    #: Whether ``config/jobs.yaml`` supervises the console at all.
    console_supervised: bool = False


def _parse(stamp: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _clip(text: str, limit: int = _LINE_LIMIT) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _collect_decisions(reader: Reader, ctx: CollectContext) -> list[Notice]:
    rows = reader.execute(
        "SELECT decision_id, project_key, issue_id, "
        "COALESCE(question, choice) AS asked FROM operator_decisions "
        "WHERE status = 'pending' ORDER BY recorded_at, decision_id"
    ).fetchall()
    return [
        Notice(
            kind="decision_needed",
            key=str(row["decision_id"]),
            subject=f"{row['project_key']}/{row['issue_id']}",
            line=_clip(
                f"{row['project_key']}/{row['issue_id']}: {row['asked']} "
                f"(decision {row['decision_id']})"
            ),
            issue=(str(row["project_key"]), str(row["issue_id"])),
        )
        for row in rows
    ]


def _collect_merged(reader: Reader, ctx: CollectContext) -> list[Notice]:
    projects = ctx.config.merged_projects
    if not projects:
        return []
    cutoff = ctx.now - timedelta(hours=ctx.config.lookback_hours)
    placeholders = ",".join("?" for _ in projects)
    rows = reader.execute(
        "SELECT project_key, merge_sha, repository, pr_number, updated_at "
        "FROM ci_merge_ledger WHERE state = 'resolved' "
        f"AND project_key IN ({placeholders}) ORDER BY updated_at, merge_sha",
        tuple(projects),
    ).fetchall()
    notices = []
    for row in rows:
        resolved_at = _parse(row["updated_at"])
        if resolved_at is None or resolved_at < cutoff:
            continue
        notices.append(
            Notice(
                kind="candidate_merged",
                key=f"{row['project_key']}:{row['merge_sha']}",
                subject=str(row["project_key"]),
                line=_clip(
                    f"{row['project_key']} {row['repository']}#{row['pr_number']} "
                    f"merged {str(row['merge_sha'])[:10]}, integration CI green"
                ),
            )
        )
    return notices


def _collect_ci_red(reader: Reader, ctx: CollectContext) -> list[Notice]:
    from hermes_orchestrator.red_run import open_red_rows

    runs: dict[tuple[str, str, str], list[Any]] = {}
    for row in open_red_rows(reader):
        run = (
            str(row["project_key"]),
            str(row["repository"]),
            str(row["integration_branch"]),
        )
        runs.setdefault(run, []).append(row)
    notices = []
    for (project, repository, branch), rows in runs.items():
        root = rows[0]
        notices.append(
            Notice(
                kind="integration_ci_red",
                key=f"{project}:{repository}:{branch}:{root['merge_sha']}",
                subject=project,
                line=_clip(
                    f"{project} {repository}@{branch} red since "
                    f"{str(root['merge_sha'])[:10]} (PR #{root['pr_number']}); "
                    f"{len(rows)} merge(s) in the red run: "
                    f"{root['reason'] or 'CI failed'}"
                ),
            )
        )
    return notices


def _collect_stalls(reader: Reader, ctx: CollectContext) -> list[Notice]:
    from hermes_orchestrator.stall_surface import build_stall_summary

    summary = build_stall_summary(reader, now=ctx.now)
    return [
        Notice(
            kind="seat_stalled",
            key=f"{stall.identity}@{stall.since}",
            subject=stall.identity.split(" ", 1)[0],
            line=_clip(
                f"{stall.identity} for {int(stall.age_seconds // 60)}m; {stall.hint}"
            ),
        )
        for stall in summary.stalls
        if stall.trigger == "lead_idle"
    ]


def _collect_shortfalls(reader: Reader, ctx: CollectContext) -> list[Notice]:
    from hermes_orchestrator.worker_shortfall import AGGREGATE_TYPE, EVENT

    rows = reader.execute(
        "SELECT event_id, aggregate_id, occurred_at, payload_json FROM events "
        "WHERE sequence IN (SELECT MAX(sequence) FROM events "
        "WHERE event_type = ? AND aggregate_type = ? GROUP BY aggregate_id) "
        "ORDER BY sequence",
        (EVENT, AGGREGATE_TYPE),
    ).fetchall()
    cutoff = ctx.now - timedelta(hours=ctx.config.lookback_hours)
    notices = []
    for row in rows:
        at = _parse(row["occurred_at"])
        payload = json.loads(str(row["payload_json"]))
        if not payload.get("shortfall") or at is None or at < cutoff:
            continue
        project = str(payload.get("project_key") or "?")
        waiting = payload.get("waiting") or []
        notices.append(
            Notice(
                kind="worker_shortfall",
                key=str(row["event_id"]),
                subject=project,
                line=_clip(
                    f"{project} seat {payload.get('cell_id') or row['aggregate_id']}: "
                    f"{payload.get('active')}/{payload.get('target')} workers "
                    f"while {len(waiting)} target(s) wait"
                ),
            )
        )
    return notices


def _collect_daemon_down(reader: Reader, ctx: CollectContext) -> list[Notice]:
    if not ctx.detect_daemon_down:
        return []
    from hermes_orchestrator.explain import dispatch_blocks
    from hermes_orchestrator.resources import latest_resource_sample
    from hermes_orchestrator.system_winddown import current_system_state

    if current_system_state(reader).intent != "on":
        # Wound down on purpose: a quiet daemon is expected.
        return []
    sample = latest_resource_sample(reader, now=ctx.now)
    blocks = dispatch_blocks(reader, now=ctx.now, policy=ctx.policy)
    stale = [block for block in blocks if block.name == "daemon_tick"]
    if sample is None or not stale:
        return []
    return [
        Notice(
            kind="daemon_down",
            key=f"daemon_tick:{sample.sampled_at.isoformat()}",
            subject="daemon",
            line=_clip(f"{stale[0].detail}; clear: {stale[0].clear}"),
        )
    ]


def _collect_dashboard_down(reader: Reader, ctx: CollectContext) -> list[Notice]:
    from hermes_orchestrator.background_jobs import CONSOLE_JOB_NAME

    if not ctx.console_supervised:
        # Nobody keeps the console up, so its row says nothing.
        return []
    rows = reader.execute(
        "SELECT name, run_count, consecutive_failures, last_outcome, "
        "last_finished_at FROM background_jobs WHERE kind = 'supervised' "
        "AND name = ?",
        (CONSOLE_JOB_NAME,),
    ).fetchall()
    notices = []
    for row in rows:
        if row["last_outcome"] == "running":
            continue
        finished = _parse(row["last_finished_at"])
        if finished is None or ctx.now - finished < DASHBOARD_DOWN_GRACE:
            continue
        # The failure run began at the first restart that did not stay up.
        episode = int(row["run_count"]) - int(row["consecutive_failures"])
        notices.append(
            Notice(
                kind="dashboard_down",
                key=f"{row['name']}:{episode}",
                subject=str(row["name"]),
                line=_clip(
                    f"supervised {row['name']} not running since "
                    f"{finished.isoformat(timespec='seconds')} "
                    f"({row['last_outcome']}, {row['consecutive_failures']} "
                    "failed restart(s))"
                ),
            )
        )
    return notices


def _episode_start(reader: Reader, blocking: Callable[[Any], bool]) -> str | None:
    """The first sample of the newest unbroken run of blocking samples."""

    start = None
    for row in reader.execute(
        "SELECT sampled_at, pressure, disk_json FROM resource_samples "
        "ORDER BY sampled_at DESC LIMIT ?",
        (_EPISODE_SCAN_LIMIT,),
    ):
        if not blocking(row):
            break
        start = str(row["sampled_at"])
    return start


def _collect_host_pressure(reader: Reader, ctx: CollectContext) -> list[Notice]:
    from hermes_orchestrator.config import PolicyConfig
    from hermes_orchestrator.resources import (
        fresh_min_disk_free_gib,
        known_disk_free,
        read_host_pressure,
    )

    policy = ctx.policy or PolicyConfig()
    notices = []
    reading = read_host_pressure(
        reader, now=ctx.now, policy=policy, os_pressure=ctx.os_pressure
    )
    # No fresh sample means the daemon is not ticking: daemon_down owns it.
    if reading.held is not None and reading.pressure is not None:
        start = _episode_start(
            reader, lambda row: str(row["pressure"]) in {"yellow", "red"}
        )
        if start is not None:
            notices.append(
                Notice(
                    kind="host_pressure",
                    key=f"memory:{start}",
                    subject="host",
                    line=_clip(f"{reading.held}; new workers are held"),
                )
            )
    floor = policy.resource_thresholds.heavy_job_disk_floor_gib
    free = fresh_min_disk_free_gib(reader, now=ctx.now, policy=policy)
    if free is not None and free < floor:

        def disk_low(row: Any) -> bool:
            try:
                disks = known_disk_free(json.loads(str(row["disk_json"])))
            except (ValueError, TypeError, AttributeError):
                return False
            return bool(disks) and min(disks) / 1024**3 < floor

        start = _episode_start(reader, disk_low)
        if start is not None:
            notices.append(
                Notice(
                    kind="host_pressure",
                    key=f"disk:{start}",
                    subject="host",
                    line=_clip(
                        f"free disk {free:.1f} GiB, below the {floor:g} GiB "
                        "heavy-job floor; heavy work is blocked"
                    ),
                )
            )
    return notices


COLLECTORS: Mapping[str, Callable[[Reader, CollectContext], list[Notice]]] = {
    "decision_needed": _collect_decisions,
    "candidate_merged": _collect_merged,
    "integration_ci_red": _collect_ci_red,
    "seat_stalled": _collect_stalls,
    "worker_shortfall": _collect_shortfalls,
    "daemon_down": _collect_daemon_down,
    "dashboard_down": _collect_dashboard_down,
    "host_pressure": _collect_host_pressure,
}


# -- messages and sinks --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Message:
    send_id: str
    kind: str
    text: str
    link: str
    effect_ids: tuple[str, ...]


class NotifySendError(RuntimeError):
    """A sink could not deliver; the text is safe to record."""


class Sink(Protocol):
    def deliver(self, message: Message) -> None: ...


def dashboard_link(base: str, issue: tuple[str, str] | None) -> str:
    root = base.rstrip("/")
    if issue is None:
        return root
    project, issue_id = issue
    return f"{root}/tasks/{quote(project, safe='')}/{quote(issue_id, safe='')}"


def render_message(
    send_id: str, kind: str, requests: Sequence[Mapping[str, Any]], dashboard: str
) -> Message:
    lines = [str(request["line"]) for request in requests]
    issues = {tuple(request["issue"]) for request in requests if request.get("issue")}
    link = dashboard_link(
        dashboard,
        next(iter(issues)) if len(requests) == 1 and len(issues) == 1 else None,  # type: ignore[arg-type]
    )
    title = TITLES[kind]
    if len(lines) == 1:
        body = [f"Harness: {title}: {lines[0]}"]
    else:
        body = [f"Harness: {title} ({len(lines)})"]
        body += [f"- {line}" for line in lines[:_LINES_SHOWN]]
        if len(lines) > _LINES_SHOWN:
            body.append(f"- and {len(lines) - _LINES_SHOWN} more")
    body.append(f"Dashboard: {link}")
    return Message(
        send_id=send_id,
        kind=kind,
        text="\n".join(body),
        link=link,
        effect_ids=tuple(str(request["effect_id"]) for request in requests),
    )


class JournalSink:
    """Appends one JSON line per message; a send id already in the file is
    not written again, so a resent batch converges on one line."""

    def __init__(self, path: Path, *, now: Callable[[], datetime]) -> None:
        self.path = path
        self._now = now

    def _written(self, send_id: str) -> bool:
        if not self.path.exists():
            return False
        with self.path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    if json.loads(line).get("send_id") == send_id:
                        return True
                except ValueError:
                    continue
        return False

    def deliver(self, message: Message) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._written(message.send_id):
                return
            record = {
                "send_id": message.send_id,
                "kind": message.kind,
                "sent_at": self._now().isoformat(),
                "text": message.text,
                "link": message.link,
            }
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as error:
            raise NotifySendError(f"journal write failed: {error}") from None


#: ``(url, body, headers) -> (status, response body)``; raises on a
#: transport failure.
HttpPost = Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]]


def _urllib_post(
    url: str, body: bytes, headers: Mapping[str, str]
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as error:
        return int(error.code), error.read()


def _scrub(text: str, secret: str | None) -> str:
    flat = " ".join(str(text).split())
    if secret:
        flat = flat.replace(secret, "[redacted]")
    return flat[:_LINE_LIMIT]


class TelegramSink:
    """Telegram Bot API ``sendMessage`` over an injectable HTTP boundary.
    The token is read at send time and appears only in the request URL
    handed to that boundary -- never in a log, a row or an argv."""

    def __init__(
        self,
        config: TelegramSinkConfig,
        *,
        http_post: HttpPost | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._post = http_post or _urllib_post
        self._environ = os.environ if environ is None else environ

    def _token(self) -> str:
        if self._config.credential_env is not None:
            token = self._environ.get(self._config.credential_env, "").strip()
            if not token:
                raise NotifySendError(
                    f"credential env {self._config.credential_env} is not set"
                )
            return token
        assert self._config.credential_file is not None
        try:
            token = (
                Path(self._config.credential_file).read_text(encoding="utf-8").strip()
            )
        except OSError:
            raise NotifySendError(
                f"credential file {self._config.credential_file} is unreadable"
            ) from None
        if not token:
            raise NotifySendError(
                f"credential file {self._config.credential_file} is empty"
            )
        return token

    def deliver(self, message: Message) -> None:
        token = self._token()
        if not _BOT_TOKEN.fullmatch(token):
            # Fixed text: a malformed token (an embedded newline, a pasted
            # URL) is never quoted, so no scrub can miss a piece of it.
            raise NotifySendError(
                "telegram credential is not a bot token (<digits>:<token>)"
            )
        body = json.dumps(
            {
                "chat_id": self._config.chat_id,
                "text": message.text,
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        try:
            status, raw = self._post(
                f"{TELEGRAM_API}/bot{token}/sendMessage",
                body,
                {"Content-Type": "application/json"},
            )
        except Exception as error:
            raise NotifySendError(
                _scrub(f"telegram transport failed: {error}", token)
            ) from None
        try:
            reply = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            reply = {}
        if status != 200 or not reply.get("ok"):
            raise NotifySendError(
                _scrub(
                    f"telegram HTTP {status}: {reply.get('description', '')}",
                    token,
                )
            )


def build_sink(
    config: NotificationsConfig,
    *,
    state_dir: Path,
    now: Callable[[], datetime],
    http_post: HttpPost | None = None,
    environ: Mapping[str, str] | None = None,
) -> Sink:
    sink = config.sink
    if isinstance(sink, TelegramSinkConfig):
        return TelegramSink(sink, http_post=http_post, environ=environ)
    path = (
        Path(sink.path)
        if sink.path is not None
        else state_dir / "notifications" / "sent.jsonl"
    )
    return JournalSink(path, now=now)


# -- the pass ------------------------------------------------------------------


@dataclass(slots=True)
class PassReport:
    collected: dict[str, int] = field(default_factory=dict)
    recorded: int = 0
    cleared: int = 0
    sent: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "collected": dict(self.collected),
            "recorded": self.recorded,
            "cleared": self.cleared,
            "sent": list(self.sent),
            "deferred": list(self.deferred),
            "failed": list(self.failed),
            "errors": list(self.errors),
        }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class OperatorNotifier:
    def __init__(
        self,
        database: Database,
        *,
        config: NotificationsConfig,
        sink: Sink,
        policy: PolicyConfig | None = None,
        detect_daemon_down: bool = False,
        console_supervised: bool = False,
        now: Callable[[], datetime] | None = None,
        os_pressure: Callable[[], str | None] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._database = database
        self._config = config
        self._sink = sink
        self._policy = policy
        self._detect_daemon_down = detect_daemon_down
        self._console_supervised = console_supervised
        self._now = now or (lambda: datetime.now(UTC))
        self._os_pressure = os_pressure
        self._log = log or (lambda _line: None)

    @property
    def dashboard(self) -> str:
        if self._config.dashboard_url is not None:
            return self._config.dashboard_url
        from hermes_orchestrator.orchestrator_workspace import default_console_url

        return f"{default_console_url()}dashboard"

    def run_pass(self) -> PassReport:
        report = PassReport()
        now = self._now()
        notices, healthy = self._collect(now, report)
        self._record(notices, healthy, now, report)
        self._drain(now, report)
        return report

    # -- collect and record ----------------------------------------------------

    def _collect(
        self, now: datetime, report: PassReport
    ) -> tuple[list[Notice], set[str]]:
        ctx = CollectContext(
            now=now,
            config=self._config,
            policy=self._policy,
            detect_daemon_down=self._detect_daemon_down,
            os_pressure=self._os_pressure,
            console_supervised=self._console_supervised,
        )
        notices: list[Notice] = []
        healthy: set[str] = set()
        for kind in KINDS:
            if not self._config.kind_enabled(kind):
                continue
            try:
                found = COLLECTORS[kind](self._database, ctx)
            except Exception as error:
                report.errors.append(f"{kind}: {type(error).__name__}: {error}")
                continue
            healthy.add(kind)
            report.collected[kind] = len(found)
            notices.extend(found)
        return notices, healthy

    def _record(
        self,
        notices: Iterable[Notice],
        healthy: set[str],
        now: datetime,
        report: PassReport,
    ) -> None:
        stamp = now.isoformat()
        current = {notice.effect_id for notice in notices}
        with self._database.transaction() as connection:
            for notice in notices:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO external_effects(effect_id, adapter, "
                    "operation, target, state, request_json, response_json, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, "
                    "NULL, ?, ?)",
                    (
                        notice.effect_id,
                        ADAPTER,
                        notice.kind,
                        notice.subject,
                        _canonical(notice.request()),
                        stamp,
                        stamp,
                    ),
                )
                if cursor.rowcount == 0:
                    # The condition came back after it was cleared unsent:
                    # the same row is due again, from a clean slate.
                    cursor = connection.execute(
                        "UPDATE external_effects SET state = 'pending', "
                        "response_json = NULL, request_json = ?, "
                        "updated_at = ? WHERE effect_id = ? "
                        "AND state = 'completed' "
                        "AND json_extract(response_json, '$.outcome') = 'cleared'",
                        (_canonical(notice.request()), stamp, notice.effect_id),
                    )
                report.recorded += cursor.rowcount
            # A condition that has gone before its message went out is not
            # sent late (only kinds whose source was read this pass), and a
            # disabled kind is not sent at all -- including a batch whose
            # claim expired, which no pass recovers for a disabled kind.
            for row in connection.execute(
                "SELECT effect_id, operation, claim_owner, claim_expires_at "
                "FROM external_effects WHERE adapter = ? AND state = 'pending'",
                (ADAPTER,),
            ).fetchall():
                operation = str(row["operation"])
                disabled = not self._config.kind_enabled(operation)
                if row["claim_owner"] is not None and not (
                    disabled and str(row["claim_expires_at"]) <= stamp
                ):
                    continue
                gone = operation in healthy and row["effect_id"] not in current
                if not (disabled or gone):
                    continue
                connection.execute(
                    "UPDATE external_effects SET state = 'completed', "
                    "response_json = ?, updated_at = ?, claim_owner = NULL, "
                    "claim_expires_at = NULL WHERE effect_id = ? "
                    "AND state = 'pending' AND (claim_owner IS NULL "
                    "OR claim_expires_at <= ?)",
                    (
                        _canonical({"outcome": "cleared"}),
                        stamp,
                        row["effect_id"],
                        stamp,
                    ),
                )
                report.cleared += 1

    # -- send ------------------------------------------------------------------

    def _drain(self, now: datetime, report: PassReport) -> None:
        for owner in self._expired_claims(now):
            if self._take_over(owner, now):
                self._send_claimed(owner, now, report)
        kinds = [
            str(row["operation"])
            for row in self._database.execute(
                "SELECT DISTINCT operation FROM external_effects "
                "WHERE adapter = ? AND state = 'pending' AND claim_owner IS NULL",
                (ADAPTER,),
            ).fetchall()
            if self._config.kind_enabled(str(row["operation"]))
        ]
        for kind in sorted(
            kinds, key=lambda name: KINDS.index(name) if name in KINDS else 99
        ):
            owner = self._claim(kind, now, report)
            if owner is not None:
                self._send_claimed(owner, now, report)

    def _expired_claims(self, now: datetime) -> list[str]:
        return [
            str(row["claim_owner"])
            for row in self._database.execute(
                "SELECT DISTINCT claim_owner, operation FROM external_effects "
                "WHERE adapter = ? AND state = 'pending' "
                "AND claim_owner IS NOT NULL AND claim_expires_at <= ?",
                (ADAPTER, now.isoformat()),
            ).fetchall()
            if self._config.kind_enabled(str(row["operation"]))
        ]

    def _take_over(self, owner: str, now: datetime) -> bool:
        """Compare-and-set an expired claim to a fresh expiry, keeping its
        owner (and so its send id). Only the pass whose update matched
        sends; a pass that saw the same expired claim a moment earlier or
        later matches nothing, because the expiry is no longer due."""

        stamp = now.isoformat()
        expires = (now + timedelta(seconds=self._config.claim_ttl_seconds)).isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE external_effects SET claim_expires_at = ?, updated_at = ? "
                "WHERE adapter = ? AND claim_owner = ? AND state = 'pending' "
                "AND claim_expires_at <= ?",
                (expires, stamp, ADAPTER, owner, stamp),
            )
            return cursor.rowcount > 0

    def _claim(self, kind: str, now: datetime, report: PassReport) -> str | None:
        """Claim every due pending row of ``kind`` under one send id, if
        the kind's window is open. One compare-and-set transaction."""

        stamp = now.isoformat()
        send_id = uuid.uuid4().hex
        owner = f"send:{send_id}"
        with self._database.transaction() as connection:
            busy = connection.execute(
                "SELECT 1 FROM external_effects WHERE adapter = ? "
                "AND operation = ? AND state = 'pending' "
                "AND claim_owner IS NOT NULL LIMIT 1",
                (ADAPTER, kind),
            ).fetchone()
            if busy is not None:
                return None
            last = connection.execute(
                "SELECT MAX(updated_at) FROM external_effects WHERE adapter = ? "
                "AND operation = ? AND state = 'completed' "
                "AND json_extract(response_json, '$.outcome') = 'sent'",
                (ADAPTER, kind),
            ).fetchone()[0]
            last_sent = _parse(last) if last is not None else None
            if last_sent is not None and now - last_sent < self._config.window(kind):
                report.deferred.append(kind)
                return None
            due = [
                str(row["effect_id"])
                for row in connection.execute(
                    "SELECT effect_id, response_json FROM external_effects "
                    "WHERE adapter = ? AND operation = ? AND state = 'pending' "
                    "AND claim_owner IS NULL ORDER BY created_at, effect_id",
                    (ADAPTER, kind),
                ).fetchall()
                if _due(row["response_json"], now)
            ][:_BATCH_LIMIT]
            if not due:
                return None
            expires = (
                now + timedelta(seconds=self._config.claim_ttl_seconds)
            ).isoformat()
            for effect_id in due:
                connection.execute(
                    "UPDATE external_effects SET claim_owner = ?, "
                    "claim_expires_at = ?, updated_at = ? WHERE effect_id = ? "
                    "AND state = 'pending' AND claim_owner IS NULL",
                    (owner, expires, stamp, effect_id),
                )
        return owner

    def _send_claimed(self, owner: str, now: datetime, report: PassReport) -> None:
        rows = self._database.execute(
            "SELECT effect_id, operation, request_json, response_json "
            "FROM external_effects WHERE adapter = ? AND claim_owner = ? "
            "AND state = 'pending' ORDER BY created_at, effect_id",
            (ADAPTER, owner),
        ).fetchall()
        if not rows:
            return
        kind = str(rows[0]["operation"])
        requests = [
            {**json.loads(str(row["request_json"])), "effect_id": row["effect_id"]}
            for row in rows
        ]
        send_id = owner.removeprefix("send:")
        message = render_message(send_id, kind, requests, self.dashboard)
        try:
            self._sink.deliver(message)
        except Exception as error:
            detail = (
                str(error)
                if isinstance(error, NotifySendError)
                else f"{type(error).__name__}"
            )
            self._release(owner, rows, now, detail)
            report.failed.append(kind)
            self._log(f"operator-notify: {kind} send failed: {detail}")
            return
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET state = 'completed', "
                "response_json = ?, updated_at = ?, claim_owner = NULL, "
                "claim_expires_at = NULL WHERE adapter = ? AND claim_owner = ? "
                "AND state = 'pending'",
                (
                    _canonical(
                        {
                            "outcome": "sent",
                            "send_id": send_id,
                            "sent_at": stamp,
                            "batch": len(rows),
                        }
                    ),
                    stamp,
                    ADAPTER,
                    owner,
                ),
            )
        report.sent.append(kind)

    def _release(
        self, owner: str, rows: Sequence[Any], now: datetime, detail: str
    ) -> None:
        with self._database.transaction() as connection:
            for row in rows:
                previous = json.loads(str(row["response_json"] or "{}"))
                attempts = int(previous.get("attempts", 0)) + 1
                delay = min(
                    BACKOFF_BASE_SECONDS * 2 ** (attempts - 1), BACKOFF_MAX_SECONDS
                )
                connection.execute(
                    "UPDATE external_effects SET claim_owner = NULL, "
                    "claim_expires_at = NULL, response_json = ?, updated_at = ? "
                    "WHERE effect_id = ? AND claim_owner = ? AND state = 'pending'",
                    (
                        _canonical(
                            {
                                "attempts": attempts,
                                "last_error": detail,
                                "next_attempt_at": (
                                    now + timedelta(seconds=delay)
                                ).isoformat(),
                            }
                        ),
                        now.isoformat(),
                        row["effect_id"],
                        owner,
                    ),
                )


def _due(response_json: object, now: datetime) -> bool:
    if response_json is None:
        return True
    try:
        next_at = _parse(json.loads(str(response_json)).get("next_attempt_at"))
    except (ValueError, AttributeError):
        return True
    return next_at is None or next_at <= now


def notifier_from_settings(
    database: Database,
    *,
    config: NotificationsConfig,
    state_dir: Path,
    policy: PolicyConfig | None,
    detect_daemon_down: bool,
    console_supervised: bool = False,
    now: Callable[[], datetime] | None = None,
    http_post: HttpPost | None = None,
    environ: Mapping[str, str] | None = None,
    os_pressure: Callable[[], str | None] | None = None,
    log: Callable[[str], None] | None = None,
) -> OperatorNotifier | None:
    """The one composition both entry points use; ``None`` when disabled."""

    if not config.enabled:
        return None
    clock = now or (lambda: datetime.now(UTC))
    return OperatorNotifier(
        database,
        config=config,
        sink=build_sink(
            config, state_dir=state_dir, now=clock, http_post=http_post, environ=environ
        ),
        policy=policy,
        detect_daemon_down=detect_daemon_down,
        console_supervised=console_supervised,
        now=clock,
        os_pressure=os_pressure,
        log=log,
    )

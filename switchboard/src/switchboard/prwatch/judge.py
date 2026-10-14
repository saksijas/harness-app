"""The cheap-model judge (P2 Task 7, CC1): was each human review comment on
a watched PR addressed? Switchboard's only model call outside an agent run.

Queueing is the poller's, after a successful pass (`queue_after_pass`). The
items in play are root `review_comment`s with a path that are not `fixed`,
not ignored and not baseline-only (a baseline root counts once a new reply
lands on its thread). One judgement per head collects:

(a) a root whose thread has a reply newer than the last one queued for it
    (kv `pr_watch.judge.replies.<watch>`: root id -> newest reply id queued);
(b) when the head moved since the last pass that checked it (kv
    `pr_watch.judge.head.<watch>`), a root whose path the compare from its
    last verdict's head (else its `commit_id`) to the head touches.

A compare that fails queues nothing and moves no marker: the next pass tries
again. The per-item diff (the file's patches from `commit_id` to the head,
cut at `judge_diff_max_lines`) is read at queue time and kept, with the
reply marks before the queue (which replies are [new]), in kv
`pr_watch.judge.material.<judgement>`, so `run_next` needs no GitHub.

`run_next` takes the oldest queued judgement, one at a time, and asks the
model (`JudgeClient`) with every comment, reply and diff inside
`prompting.fence`. The answer is bound: bad JSON, another head SHA, a watch
head that moved, an unknown, duplicate or missing id each discard the whole
answer (`pr_watch.judge_discarded {reason}`), and no verdict changes. `fixed`
is sticky: a later `not_fixed` or `unclear` never overwrites it. When every
root review comment the judge can rule is `fixed`, one `all_addressed:<head7>`
notice goes out; the watch keeps going until merge.

A daemon restart puts a `running` judgement back to `queued`
(`requeue_running`); a done judgement and its markers survive, so nothing is
re-judged.
"""

import asyncio
import json
import logging
import os
import sqlite3
import tempfile
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from importlib import resources
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any, Literal, Protocol

from switchboard.config import PrWatchSettings
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.prwatch import gh_reads, notices, store
from switchboard.prwatch.gh_reads import CommitInfo, RateLimited, ReadError
from switchboard.workflow.prompting import fence

if TYPE_CHECKING:
    from switchboard.config import Config

log = logging.getLogger(__name__)

Outcome = Literal["idle", "done", "failed", "discarded", "waiting"]
Verdict = Literal["fixed", "not_fixed", "unclear"]
VERDICTS = frozenset({"fixed", "not_fixed", "unclear"})
TEMPLATE = "judge-v1"
EVERY = timedelta(seconds=10)
SYSTEM_PROMPT = (
    "You rule whether review comments on a pull request were addressed. Answer"
    " with the JSON the user message asks for, nothing else."
)
NOTE_MAX = 300
DIFF_MAX_CHARS = 20_000  # per item, besides `judge_diff_max_lines`
PROMPT_MAX_CHARS = 120_000  # items past this go to a later judgement
ERROR_MAX = 200

HEAD_KEY = "pr_watch.judge.head.{}"
REPLIES_KEY = "pr_watch.judge.replies.{}"
MATERIAL_KEY = "pr_watch.judge.material.{}"


class JudgeClient(Protocol):
    def account(self) -> str | None:
        """The account the next call would use; None when none is usable
        (the judgement then waits, queued, with nothing written)."""
        ...

    async def judge(self, prompt: str, *, model: str, timeout_s: float) -> str: ...


class NoAccount(Exception):
    """No Claude account can take the call now: the judgement stays queued."""


# --- rows --------------------------------------------------------------------


@dataclass(frozen=True)
class _Item:
    gh_id: int
    author: str
    body: str
    path: str | None
    line: int | None
    commit_id: str | None
    baseline: bool
    verdict: str | None
    verdict_head: str | None

    @property
    def key(self) -> str:
        return f"review_comment:{self.gh_id}"


def _item(r: sqlite3.Row) -> _Item:
    return _Item(
        r["gh_id"], r["author"], r["body"], r["path"], r["line"], r["commit_id"],
        bool(r["baseline"]), r["verdict"], r["verdict_head"],
    )  # fmt: skip


_ROOTS = (
    "SELECT * FROM pr_watch_items r WHERE r.watch_id = ? AND r.kind = 'review_comment'"
    " AND r.in_reply_to IS NULL AND r.path IS NOT NULL AND r.ignored = 0"
    " AND (r.baseline = 0 OR EXISTS (SELECT 1 FROM pr_watch_items x"
    " WHERE x.watch_id = r.watch_id AND x.kind = 'review_comment'"
    " AND x.in_reply_to = r.gh_id AND x.baseline = 0))"
)


def _rulable(conn: sqlite3.Connection, watch_id: str) -> list[_Item]:
    """Every root review comment the judge can rule (fixed ones included)."""
    rows = conn.execute(_ROOTS + " ORDER BY r.gh_id", (watch_id,))
    return [_item(r) for r in rows]


def _in_play(conn: sqlite3.Connection, watch_id: str) -> list[_Item]:
    return [i for i in _rulable(conn, watch_id) if i.verdict != "fixed"]


def _replies(conn: sqlite3.Connection, watch_id: str, root: int) -> list[_Item]:
    rows = conn.execute(
        "SELECT * FROM pr_watch_items WHERE watch_id = ? AND kind = 'review_comment'"
        " AND in_reply_to = ? ORDER BY gh_id",
        (watch_id, root),
    )
    return [_item(r) for r in rows]


def _kv_set_tx(conn: sqlite3.Connection, key: str, value: str, now: datetime) -> None:
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
        " updated_at = excluded.updated_at",
        (key, value, iso(now)),
    )


def _reply_marks(core: Core, watch_id: str) -> dict[str, int]:
    raw = core.get_kv(REPLIES_KEY.format(watch_id))
    try:
        marks = json.loads(raw) if raw else {}
    except ValueError:
        marks = {}
    return marks if isinstance(marks, dict) else {}


# --- queueing ----------------------------------------------------------------


def queue_judgement_tx(
    conn: sqlite3.Connection,
    watch_id: str,
    head_sha: str,
    keys: list[str],
    *,
    now: datetime,
) -> int | None:
    """Queue one judgement of `keys` (item keys `review_comment:<id>`) at
    `head_sha`; None when the same (watch, head, keys) is already queued,
    running or done."""
    store._in_tx(conn, "queue_judgement_tx")
    keys_json = json.dumps(sorted(set(keys)))
    dup = conn.execute(
        "SELECT id FROM pr_watch_judgements WHERE watch_id = ? AND head_sha = ?"
        " AND item_keys_json = ? AND state IN ('queued', 'running', 'done')",
        (watch_id, head_sha, keys_json),
    ).fetchone()
    if dup is not None:
        return None
    cur = conn.execute(
        "INSERT INTO pr_watch_judgements (watch_id, head_sha, item_keys_json, state,"
        " created_at, updated_at) VALUES (?, ?, ?, 'queued', ?, ?)",
        (watch_id, head_sha, keys_json, iso(now), iso(now)),
    )
    jid = int(cur.lastrowid or 0)
    store._event(
        conn, now, watch_id, "pr_watch.judge_queued",
        judgement=jid, head_sha=head_sha, items=json.loads(keys_json),
    )  # fmt: skip
    return jid


def _diff(commits: list[CommitInfo], path: str, max_lines: int) -> str:
    """The file's patches over `commits` (oldest first), cut at `max_lines`."""
    lines: list[str] = []
    for c in commits:
        for p, patch in c.files:
            if p != path:
                continue
            lines.append(f"commit {c.sha[:7]}")
            lines.extend((patch or "(no patch: binary or too large)").splitlines())
    if not lines:
        return "(no change to this file since the comment)"
    if len(lines) > max_lines:
        lines = [*lines[:max_lines], f"(diff cut at {max_lines} lines)"]
    text = "\n".join(lines)
    if len(text) > DIFF_MAX_CHARS:
        text = text[:DIFF_MAX_CHARS] + f"\n(diff cut at {DIFF_MAX_CHARS} characters)"
    return text


async def queue_after_pass(
    core: Core,
    watch_id: str,
    settings: PrWatchSettings,
    auth: GitHubAuth,
    *,
    now: datetime,
    runner: Runner = run_cmd,
) -> int | None:
    """After a successful poll pass: queue at most one judgement for the
    watch's head (triggers (a) and (b) above); its id, or None."""
    if not settings.judge_enabled:
        return None
    w = store.get_watch(core.conn, watch_id)
    if w is None or w.state != "watching" or w.head_sha is None:
        return None
    head = w.head_sha
    roots = _in_play(core.conn, watch_id)
    marks = _reply_marks(core, watch_id)
    new_marks = dict(marks)
    picked: dict[int, _Item] = {}
    for r in roots:
        fresh = [
            x.gh_id
            for x in _replies(core.conn, watch_id, r.gh_id)
            if not x.baseline and x.gh_id > int(marks.get(str(r.gh_id), 0))
        ]
        if fresh:
            picked[r.gh_id] = r
            new_marks[str(r.gh_id)] = max(fresh)
    cache: dict[str, list[CommitInfo]] = {}

    async def commits(base: str) -> list[CommitInfo]:
        if base not in cache:
            cache[base] = await gh_reads.compare(
                auth, w.slug, base, head, runner=runner
            )
        return cache[base]

    diffs: dict[str, str] = {}
    try:
        if core.get_kv(HEAD_KEY.format(watch_id)) != head:
            for r in roots:
                base = r.verdict_head or r.commit_id
                if r.gh_id in picked or not base or base == head:
                    continue
                infos = await commits(base)
                touched = any(p == r.path for c in infos for p, _ in c.files)
                if touched or len(infos) >= gh_reads.COMPARE_CAP:
                    picked[r.gh_id] = r
        for r in picked.values():
            assert r.path is not None
            if r.commit_id and r.commit_id != head:
                diffs[r.key] = _diff(
                    await commits(r.commit_id), r.path, settings.judge_diff_max_lines
                )
            else:
                diffs[r.key] = "(no change to this file since the comment)"
    except (ReadError, RateLimited) as exc:
        log.warning("judge compare for watch %s failed: %s", watch_id, exc)
        with core.tx():
            store._event(
                core.conn, now, watch_id, "pr_watch.judge_compare_failed",
                error=getattr(exc, "kind", "rate_limited"),
            )  # fmt: skip
        return None
    jid = None
    with core.tx():
        current = store.get_watch(core.conn, watch_id)
        if current is None or current.state != "watching" or current.head_sha != head:
            return None
        if picked:
            keys = [r.key for r in picked.values()]
            jid = queue_judgement_tx(core.conn, watch_id, head, keys, now=now)
            if jid is not None:
                material = {"diffs": diffs, "seen": marks}
                _kv_set_tx(
                    core.conn, MATERIAL_KEY.format(jid),
                    json.dumps(material, sort_keys=True), now,
                )  # fmt: skip
        _kv_set_tx(core.conn, HEAD_KEY.format(watch_id), head, now)
        _kv_set_tx(
            core.conn, REPLIES_KEY.format(watch_id),
            json.dumps(new_marks, sort_keys=True), now,
        )  # fmt: skip
    return jid


# --- the prompt --------------------------------------------------------------


@cache
def _template() -> str:
    path = resources.files("switchboard") / "prwatch" / "prompts" / f"{TEMPLATE}.md"
    return path.read_text(encoding="utf-8")


def build_prompt(
    conn: sqlite3.Connection,
    w: store.WatchRow,
    head_sha: str,
    keys: list[str],
    diffs: dict[str, str],
    reply_marks: dict[str, int],
) -> tuple[str, list[str]]:
    """The judge-v1 prompt and the keys it holds. Core values (ids, the head
    SHA, slug and number) are outside the fences; everything from GitHub is
    inside. Items that would take the prompt past PROMPT_MAX_CHARS are left
    out (the caller queues them again); no key back means even the first
    item does not fit."""
    pr = f"{w.slug}#{w.number}"
    size = len(render_prompt(pr, head_sha, []))
    blocks: list[str] = []
    kept: list[str] = []
    for key in keys:
        gh_id = int(key.split(":", 1)[1])
        row = conn.execute(
            "SELECT * FROM pr_watch_items WHERE watch_id = ?"
            " AND kind = 'review_comment' AND gh_id = ?",
            (w.id, gh_id),
        ).fetchone()
        if row is None:
            continue
        it = _item(row)
        part = [f"## Comment C{gh_id}"]
        where = f"file: {it.path}" + (f" line {it.line}" if it.line else "")
        part.append(fence("comment", f"{where}\nby: {it.author}\n\n{it.body}"))
        seen = int(reply_marks.get(str(gh_id), 0))
        for x in _replies(conn, w.id, gh_id):
            mark = "[new] " if not x.baseline and x.gh_id > seen else ""
            part.append(f"Reply {mark}".rstrip())
            part.append(fence("reply", f"by: {x.author}\n\n{x.body}"))
        part.append(f"Diff of the file for C{gh_id}:")
        part.append(fence("diff", diffs.get(key, "(no diff recorded)")))
        block = "\n".join(part)
        if size + len(block) + 2 > PROMPT_MAX_CHARS:
            continue
        size += len(block) + 2
        blocks.append(block)
        kept.append(key)
    return render_prompt(pr, head_sha, blocks), kept


def render_prompt(pr: str, head_sha: str, blocks: list[str]) -> str:
    """judge-v1 with Core's values and the fenced per-comment blocks."""
    return Template(_template()).substitute(
        pr=pr, head_sha=head_sha, findings="\n\n".join(blocks)
    )


# --- the answer --------------------------------------------------------------

def parse_answer(text: str) -> dict[str, Any] | None:
    """The first JSON object in `text` (prose or a code fence around it is
    tolerated) as {head_sha, findings: [{id, verdict, evidence, note}]},
    else None. Strict where binding needs it: `head_sha` and every `id` are
    text and every verdict is one of VERDICTS. Unknown keys are ignored;
    `evidence` and `note` are coerced to text."""
    decoder = json.JSONDecoder()
    at = text.find("{")
    while at != -1:
        try:
            data, _ = decoder.raw_decode(text, at)
        except ValueError:
            at = text.find("{", at + 1)
            continue
        break
    else:
        return None
    if not isinstance(data, dict):
        return None
    head, findings = data.get("head_sha"), data.get("findings")
    if not isinstance(head, str) or not isinstance(findings, list):
        return None
    out = []
    for f in findings:
        if not isinstance(f, dict) or not isinstance(f.get("id"), str):
            return None
        if f.get("verdict") not in VERDICTS:
            return None
        out.append(
            {
                "id": f["id"],
                "verdict": f["verdict"],
                "evidence": str(f.get("evidence") or ""),
                "note": str(f.get("note") or ""),
            }
        )
    return {"head_sha": head, "findings": out}


def _bind(
    answer: dict[str, Any] | None,
    head_sha: str,
    current_head: str | None,
    ids: set[str],
) -> str | None:
    """Why the answer is discarded, or None when it binds."""
    if answer is None:
        return "bad_json"
    if answer["head_sha"] != head_sha:
        return "wrong_head"
    if current_head != head_sha:
        return "head_moved"
    got = [f["id"] for f in answer["findings"]]
    if any(i not in ids for i in got):
        return "unknown_id"
    if len(set(got)) != len(got):
        return "duplicate_id"
    if set(got) != ids:
        return "missing_id"
    return None


# --- running -----------------------------------------------------------------


def requeue_running(core: Core) -> int:
    """At daemon start: a judgement left `running` goes back to `queued`."""
    now = core.clock()
    with core.tx():
        rows = core.conn.execute(
            "SELECT id, watch_id FROM pr_watch_judgements WHERE state = 'running'"
        ).fetchall()
        for r in rows:
            core.conn.execute(
                "UPDATE pr_watch_judgements SET state = 'queued', updated_at = ?"
                " WHERE id = ?",
                (iso(now), r["id"]),
            )
            store._event(
                core.conn, now, r["watch_id"], "pr_watch.judge_requeued",
                judgement=r["id"],
            )  # fmt: skip
    return len(rows)


def _end_tx(
    core: Core,
    jid: int,
    watch_id: str,
    state: Literal["done", "failed", "discarded"],
    now: datetime,
    *,
    error: str | None = None,
) -> None:
    core.conn.execute(
        "UPDATE pr_watch_judgements SET state = ?, error = ?, updated_at = ?"
        " WHERE id = ?",
        (state, error, iso(now), jid),
    )
    core.conn.execute("DELETE FROM kv WHERE key = ?", (MATERIAL_KEY.format(jid),))
    if state == "discarded":
        store._event(
            core.conn, now, watch_id, "pr_watch.judge_discarded",
            judgement=jid, reason=error,
        )  # fmt: skip
    elif state == "failed":
        store._event(
            core.conn, now, watch_id, "pr_watch.judge_failed",
            judgement=jid, error=error,
        )  # fmt: skip


def _forget_stopped(core: Core) -> None:
    """Drop the judge's per-watch kv markers of stopped watches."""
    stale = core.conn.execute(
        "SELECT key FROM kv WHERE key IN (SELECT ? || id FROM pr_watches"
        " WHERE state = 'stopped' UNION ALL SELECT ? || id FROM pr_watches"
        " WHERE state = 'stopped')",
        (HEAD_KEY.format(""), REPLIES_KEY.format("")),
    ).fetchall()
    if stale:
        with core.tx():
            core.conn.executemany(
                "DELETE FROM kv WHERE key = ?", [(r["key"],) for r in stale]
            )


async def run_next(
    core: Core, client: JudgeClient, settings: PrWatchSettings, *, now: datetime
) -> Outcome:
    """Judge the oldest queued judgement (FIFO, one at a time). With no
    usable account it returns "waiting" and writes nothing."""
    s = settings
    _forget_stopped(core)
    if core.conn.execute(
        "SELECT 1 FROM pr_watch_judgements WHERE state = 'queued' LIMIT 1"
    ).fetchone() is None:
        return "idle"
    alias = client.account()
    if alias is None:
        return "waiting"
    with core.tx():
        row = core.conn.execute(
            "SELECT * FROM pr_watch_judgements WHERE state = 'queued'"
            " ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return "idle"
        jid, head = int(row["id"]), str(row["head_sha"])
        keys: list[str] = json.loads(row["item_keys_json"])
        w = store.get_watch(core.conn, row["watch_id"])
        if w is None or w.state == "stopped":
            _end_tx(core, jid, row["watch_id"], "discarded", now, error="watch_stopped")
            return "discarded"
        if w.head_sha != head:
            _end_tx(core, jid, w.id, "discarded", now, error="head_moved")
            return "discarded"
        raw = core.get_kv(MATERIAL_KEY.format(jid))
        material = json.loads(raw) if raw else {}
        prompt, kept = build_prompt(
            core.conn, w, head, keys,
            material.get("diffs", {}), material.get("seen", {}),
        )  # fmt: skip
        if not kept:
            _end_tx(
                core, jid, w.id, "failed", now,
                error=f"prompt too large: one comment is over {PROMPT_MAX_CHARS}"
                " characters",
            )  # fmt: skip
            return "failed"
        rest = [k for k in keys if k not in kept]
        if rest:  # too long for one prompt: the rest is judged next
            keys = sorted(kept)
            core.conn.execute(
                "UPDATE pr_watch_judgements SET item_keys_json = ? WHERE id = ?",
                (json.dumps(keys), jid),
            )
            later = queue_judgement_tx(core.conn, w.id, head, rest, now=now)
            if later is not None and raw:
                _kv_set_tx(core.conn, MATERIAL_KEY.format(later), raw, now)
        core.conn.execute(
            "UPDATE pr_watch_judgements SET state = 'running', updated_at = ?"
            " WHERE id = ?",
            (iso(now), jid),
        )
        store._event(
            core.conn, now, w.id, "pr_watch.judge_started",
            judgement=jid, account=alias,
        )  # fmt: skip
    timeout_s = float(s.judge_timeout_minutes * 60)
    try:
        async with asyncio.timeout(timeout_s):
            text = await client.judge(prompt, model=s.judge_model, timeout_s=timeout_s)
    except NoAccount:  # the account went away between account() and the call
        with core.tx():
            core.conn.execute(
                "UPDATE pr_watch_judgements SET state = 'queued', updated_at = ?"
                " WHERE id = ? AND state = 'running'",
                (iso(core.clock()), jid),
            )
        return "waiting"
    except TimeoutError:
        with core.tx():
            _end_tx(
                core, jid, w.id, "failed", core.clock(),
                error=f"timeout: no answer within {s.judge_timeout_minutes} minutes",
            )  # fmt: skip
        return "failed"
    except Exception as exc:
        log.exception("judgement %s failed", jid)
        with core.tx():
            _end_tx(
                core, jid, w.id, "failed", core.clock(),
                error=f"{type(exc).__name__}: {exc}"[:ERROR_MAX],
            )  # fmt: skip
        return "failed"
    return _apply(core, jid, w.id, head, keys, text, core.clock())


def _apply(
    core: Core,
    jid: int,
    watch_id: str,
    head: str,
    keys: list[str],
    text: str,
    now: datetime,
) -> Outcome:
    answer = parse_answer(text)
    ids = {f"C{k.split(':', 1)[1]}": k for k in keys}
    message_id = None
    with core.tx():
        state = core.conn.execute(
            "SELECT state FROM pr_watch_judgements WHERE id = ?", (jid,)
        ).fetchone()["state"]
        if state != "running":
            return "discarded"
        w = store.get_watch(core.conn, watch_id)
        reason = _bind(answer, head, w.head_sha if w else None, set(ids))
        if reason is not None or answer is None or w is None:
            _end_tx(core, jid, watch_id, "discarded", now, error=reason)
            return "discarded"
        counts = {"fixed": 0, "not_fixed": 0, "unclear": 0}
        for f in answer["findings"]:
            gh_id = int(ids[f["id"]].split(":", 1)[1])
            counts[f["verdict"]] += 1
            # `fixed` is sticky: nothing overwrites it. The note is the model's
            # text (it may echo comment bodies): untrusted, never in a notice.
            core.conn.execute(
                "UPDATE pr_watch_items SET verdict = ?, verdict_head = ?,"
                " verdict_note = ? WHERE watch_id = ? AND kind = 'review_comment'"
                " AND gh_id = ? AND COALESCE(verdict, '') != 'fixed'",
                (f["verdict"], head, f["note"][:NOTE_MAX], watch_id, gh_id),
            )
        _end_tx(core, jid, watch_id, "done", now)
        store._event(
            core.conn, now, watch_id, "pr_watch.judged", judgement=jid, **counts
        )
        rulable = _rulable(core.conn, watch_id)
        if rulable and all(i.verdict == "fixed" for i in rulable):
            head7 = head[:7]
            line = (
                f"All {len(rulable)} review comments look addressed on"
                f" PR #{w.number} ({head7})"
            )
            message_id = notices.notify_once_tx(
                core, watch_id, f"all_addressed:{head7}", f"{line}\n{w.url}", now=now
            )
    notices.post(core, message_id)
    return "done"


# --- the real model ----------------------------------------------------------


class ClaudeSdkJudge:
    """One tool-less, one-turn `claude_agent_sdk` call in an empty temp dir,
    on the Claude account `capacity.select_account` ranks first, isolated
    like the orchestrator (account env, read-only egress, denied reads)."""

    def __init__(self, core: Core, config: "Config") -> None:
        self.core = core
        self.config = config

    def _account(self) -> Any:
        from switchboard.core import capacity

        sel = capacity.select_account(self.core, "claude", ignore_busy=True)
        for a in self.config.accounts:
            if a.provider == "claude" and a.alias == sel.alias:
                return a
        raise NoAccount("no Claude account is usable for the judge")

    def account(self) -> str | None:
        try:
            return str(self._account().alias)
        except NoAccount:
            return None

    async def judge(self, prompt: str, *, model: str, timeout_s: float) -> str:
        from switchboard.runtimes.egress import plan_for
        from switchboard.runtimes.env import model_key_envs
        from switchboard.runtimes.home_confine import home_confinement
        from switchboard.runtimes.sandbox import isolation_options

        account = self._account()
        s = self.config.settings
        isolation = isolation_options(
            account.config_dir,
            s.sandbox,
            deny_read=self.config.sandbox_deny_read(),
            home=home_confinement(self.config),
            egress=plan_for("read_only", None, self.config),
            keep_env=model_key_envs(self.config).get(account.config_dir, ()),
        )
        return await ask_model(
            prompt, model=model, timeout_s=timeout_s, cli_path=s.worker_cli,
            isolation=isolation,
        )  # fmt: skip


async def ask_model(
    prompt: str,
    *,
    model: str,
    timeout_s: float,
    cli_path: Path | None,
    isolation: dict[str, Any],
) -> str:
    """One tool-less, one-turn call in an empty temp dir; the result text.
    `isolation` is `isolation_options(...)` of the account to use."""
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    with tempfile.TemporaryDirectory(prefix="sb-judge-") as cwd:
        os.chmod(cwd, 0o755)  # worker_cli runs the CLI as the worker user
        options = ClaudeAgentOptions(
            model=model,
            cwd=cwd,
            cli_path=cli_path,
            tools=[],
            allowed_tools=[],
            mcp_servers={},
            strict_mcp_config=True,
            setting_sources=[],
            max_turns=1,
            system_prompt=SYSTEM_PROMPT,
            **isolation,
        )
        async with asyncio.timeout(timeout_s):
            async with aclosing(query(prompt=prompt, options=options)) as stream:
                async for msg in stream:
                    if isinstance(msg, ResultMessage):
                        if msg.is_error:
                            raise RuntimeError("the judge's model call failed")
                        return msg.result or ""
    raise RuntimeError("the judge's stream ended without a result")

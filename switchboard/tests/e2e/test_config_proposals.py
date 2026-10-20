"""Config proposals, end to end (core/config_proposals.py): the orchestrator
may only PROPOSE a change to switchboard.yaml; the operator's tap applies it.

The real daemon (M4's world: real orchestrator tools under a scripted brain,
the real Telegram channel against the fake Bot API, the real API), on a
commented switchboard.yaml. The test plays the operator (chat, Telegram
taps, the dashboard's API calls).

World `apply`, the operator's story:
1. The operator asks in chat for Linear, Notion and Gmail as the
   orchestrator's connectors and 3 runs at once; the orchestrator calls
   `propose_config_change`. Nothing is written: the file's bytes stay.
2. Telegram shows ONE card (the attention gate's `gate.config` interrupt):
   the reason, "This changes a security setting" (max_concurrent_runs), the
   whole unified diff, Apply and Dismiss. The dashboard lists the same
   proposal (`GET /api/config-proposals`).
3. The operator taps Apply: the file is written with every comment and the
   key order kept, a backup `switchboard.yaml.bak-<UTC>-proposal-<id>` holds
   the old bytes, the audit event names the keys, who, how and the backup,
   and the answer says the change takes effect on the next daemon restart.
4. A second Apply (Telegram, then the API) changes nothing.

World `refusals`: what the tool refuses, with the reason the orchestrator
sees, and nothing stored or sent: an unknown key, an invalid value, an empty
change, a no-op, accounts and repos keys, a path into a scalar, a worker-event
wake, the same change proposed twice.

World `stale`: the file edited by hand between propose and apply (refused:
"the file changed since this was proposed"; the hand edit stays, no backup),
Dismiss (no write), Apply after Dismiss (refused), and the guards: no
Tailscale login, a cross-site request, the orchestrator as the approver, and
no tool or orchestrator file permission that writes the file.

World `huge`: a diff too long for one Telegram message is never offered
with an Apply button there (Dismiss and the dashboard link only); the API
returns every line of it.

Failure modes pinned here: a proposal that writes by itself; an unknown or
invalid key stored; accounts.yaml or repos.yaml touched; a worker's text
getting a proposal made; a stale file overwritten; a double write; an apply
after a dismiss; a lost comment or reordered key; no backup; no audit; an
unseen diff applied from a cut-off Telegram card; a non-operator applying.
"""

import base64
import json
import re
from pathlib import Path

from switchboard.config import load_config
from switchboard.core import config_proposals as cp
from switchboard.orchestrator import policy
from tests.e2e.m4_harness import CHAT, World, write_world_artifact

ARTIFACT = "config_proposals"
HEAD = "# Switchboard settings: the operator's own notes.\n"
CONNECTORS = (
    "# connectors: none until the operator says so\n"
    "connectors:\n"
    "  claude: []  # the orchestrator's subscription connectors\n"
)
CONCURRENCY = (
    "# how many agents run at once (a laptop)\n"
    "max_concurrent_runs: 4  # keep it low\n"
)
REASON = "the operator asked for Linear, Notion and Gmail and three runs at once"


def commented(w: World) -> Path:
    """The world's switchboard.yaml with comments, as the operator keeps it."""
    path = w.cfg / "switchboard.yaml"
    text = path.read_text()
    assert "max_concurrent_runs: 4\n" in text
    text = text.replace("max_concurrent_runs: 4\n", CONCURRENCY)
    path.write_text(HEAD + text + CONNECTORS)
    return path


def tap(w: World, update_id: int, data: str, message_id: int) -> str:
    """The operator taps a Telegram button; returns the ack text."""
    before = len(w.telegram.acks)
    w.telegram.updates.append(
        [
            {
                "update_id": update_id,
                "callback_query": {
                    "id": f"cb_{update_id}",
                    "from": {"id": CHAT},
                    "data": data,
                    "message": {
                        "message_id": message_id,
                        "chat": {"id": CHAT, "type": "private"},
                    },
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.acks) > before, "the tap's answer")
    return w.telegram.acks[-1][1]


def card(w: World, start: int) -> dict:
    return w.wait(
        lambda: next(
            (m for m in w.telegram.sent[start:] if "switchboard.yaml" in m["text"]),
            None,
        ),
        "the proposal card on Telegram",
    )


def labels(msg: dict) -> list[str]:
    return [b["text"] for row in (msg["buttons"] or []) for b in row]


def events(w: World, proposal_id: str) -> list[dict]:
    out = []
    for e in w.call(w.core.events_for, "config_proposal", proposal_id):
        out.append({k: v for k, v in e.items() if k != "at"})
    return out


def backups(w: World) -> list[str]:
    return sorted(p.name for p in w.cfg.iterdir() if ".bak-" in p.name)


def propose(w: World, changes: object, reason: str = "r", wake: str = "user_message"):
    return w.call(
        w.brain.call_in_wake,
        wake,
        "propose_config_change",
        {"changes": changes, "reason": reason},
    )


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def stored(w: World) -> list[list[str]]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, status FROM config_proposals ORDER BY rowid"
        ).fetchall()
    )
    return [[r["id"], r["status"]] for r in rows]


def test_config_proposals_apply(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.brain_script["user"] = {
        "Linear": (
            "propose_config_change",
            {
                "changes": {
                    "connectors.claude": ["Linear", "Notion", "Gmail"],
                    "max_concurrent_runs": 3,
                },
                "reason": REASON,
            },
        )
    }
    w.start()
    try:
        # 1. the operator asks; the orchestrator proposes; nothing is written
        sent = len(w.telegram.sent)
        w.chat("Turn on Linear, Notion and Gmail for you, and run 3 at once.")
        call = w.wait(
            lambda: next(
                (c for c in w.brain_calls if c["tool"] == "propose_config_change"),
                None,
            ),
            "the proposal",
        )
        assert not call["is_error"], call
        out = json.loads(call["result"])
        pid = out["proposal_id"]
        assert path.read_bytes() == original
        w.record(
            "1 propose_config_change: a proposal only; the file is untouched",
            result={k: out[k] for k in ("status", "keys", "sensitive", "note")},
            file_unchanged=path.read_bytes() == original,
            stored=stored(w),
        )

        # 2. one card on Telegram, the same proposal on the dashboard
        msg = card(w, sent)
        assert labels(msg) == ["Apply", "Dismiss"]
        assert "This changes a security setting" in msg["text"]
        assert "+max_concurrent_runs: 3  # keep it low" in msg["text"]
        cards = [m for m in w.telegram.sent[sent:] if "switchboard.yaml" in m["text"]]
        assert len(cards) == 1
        listed = w.api("GET", "/api/config-proposals")
        assert listed.status_code == 200, listed.text
        [shown] = listed.json()["pending"]
        assert shown["id"] == pid and shown["diff"] in msg["text"]
        item = w.call(
            lambda: w.core.conn.execute(
                "SELECT event_kind, key, decision FROM attention_items"
                " WHERE key = ?",
                (f"config:{pid}",),
            ).fetchone()
        )
        w.record(
            "2 one gated card: reason, security line, the whole diff, Apply/Dismiss",
            telegram=msg["text"].splitlines(),
            buttons=labels(msg),
            attention=[item["event_kind"], item["key"], item["decision"]],
            api=sorted(shown),
            api_sensitive=shown["sensitive"],
            api_security_line=shown["security_line"],
        )

        # 3. the operator taps Apply
        ack = tap(w, 9001, f"cfg:{pid}:apply", msg["message_id"])
        assert ack == f"✓ {cp.RESTART_NOTE}"
        new = path.read_text()
        for line in (HEAD + CONCURRENCY + CONNECTORS).splitlines():
            if line.lstrip().startswith("#"):
                assert line in new, line  # every comment kept
        assert "max_concurrent_runs: 3  # keep it low" in new
        assert "# the orchestrator's subscription connectors" in new
        [backup] = backups(w)
        stamped = rf"switchboard\.yaml\.bak-\d{{8}}T\d{{6}}Z-proposal-{pid}"
        assert re.fullmatch(stamped, backup)
        assert (w.cfg / backup).read_bytes() == original
        assert w.cfg.joinpath("accounts.yaml").read_text().startswith("accounts:")
        reread = load_config(w.cfg).settings
        assert reread.connectors.claude == ["Linear", "Notion", "Gmail"]
        assert reread.max_concurrent_runs == 3
        # the running daemon keeps its settings until a restart
        assert w.manager.config.settings.max_concurrent_runs == 4
        w.record(
            "3 Apply: written with comments and order kept, backed up, audited",
            ack=ack,
            file=new.splitlines(),
            backups=backups(w),
            backup_is_the_old_file=(w.cfg / backup).read_bytes() == original,
            reread=[reread.connectors.claude, reread.max_concurrent_runs],
            running_daemon_max_concurrent_runs=w.manager.config.settings.max_concurrent_runs,
            events=events(w, pid),
            stored=stored(w),
        )

        # 4. a second Apply changes nothing
        after = path.read_bytes()
        again = tap(w, 9002, f"cfg:{pid}:apply", msg["message_id"])
        api = w.api("POST", f"/api/config-proposals/{pid}/apply")
        assert api.status_code == 409, api.text
        assert path.read_bytes() == after and len(backups(w)) == 1
        w.record(
            "4 a double Apply is refused; one write, one backup",
            telegram_ack=again,
            api=[api.status_code, api.json()["detail"]],
            backups=len(backups(w)),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "apply")


def test_config_proposals_refusals(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.start()
    try:
        sent = len(w.telegram.sent)
        cases = [
            ("an unknown key", {"connectors.slack": ["x"]}),
            ("an unknown top-level key", {"max_runs": 3}),
            ("an invalid value", {"max_concurrent_runs": "lots"}),
            ("an out-of-range value", {"connectors.approval_timeout_seconds": 5}),
            ("an empty change", {}),
            ("not a map", ["max_concurrent_runs", 3]),
            ("a no-op", {"max_concurrent_runs": 4}),
            ("an accounts key", {"accounts.claude-a.max_runs": 3}),
            ("a repos key", {"repos.app.yolo": True}),
            ("a path into a scalar", {"max_concurrent_runs.value": 3}),
            ("an empty key segment", {"connectors..claude": ["Linear"]}),
            ("a change that drops a comment", {"connectors": {"codex": ["Gmail"]}}),
            ("overlapping keys", {"connectors": {}, "connectors.claude": []}),
        ]
        refused = []
        for what, changes in cases:
            got = propose(w, changes)
            assert got.get("is_error"), (what, got)
            refused.append([what, text_of(got)])
        worker = propose(w, {"max_concurrent_runs": 3}, wake="run_idle")
        assert worker.get("is_error")
        refused.append(["a worker-event wake", text_of(worker)])
        first = propose(w, {"stall_minutes": 30})
        assert not first.get("is_error"), first
        twice = propose(w, {"stall_minutes": 30})
        assert twice.get("is_error")
        refused.append(["the same change twice", text_of(twice)])
        assert path.read_bytes() == original
        w.record(
            "refusals: each reason as the orchestrator reads it; nothing stored",
            refused=refused,
            stored=stored(w),
            file_unchanged=path.read_bytes() == original,
            cards=[
                m["text"].splitlines()[0]
                for m in w.telegram.sent[sent:]
                if "switchboard.yaml" in m["text"]
            ],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "refusals")


def test_config_proposals_stale_dismiss_and_guards(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    w.start()
    try:
        # the file edited by hand between propose and apply
        sent = len(w.telegram.sent)
        first = json.loads(text_of(propose(w, {"stall_minutes": 30})))
        msg = card(w, sent)
        edited = path.read_text() + "# the operator's hand edit\n"
        path.write_text(edited)
        r = w.api("POST", f"/api/config-proposals/{first['proposal_id']}/apply")
        assert r.status_code == 409, r.text
        assert cp.STALE in r.json()["detail"]
        assert path.read_text() == edited and backups(w) == []
        ack = tap(w, 9101, f"cfg:{first['proposal_id']}:apply", msg["message_id"])
        w.record(
            "1 the file changed since the proposal: refused, the hand edit stays",
            api=[r.status_code, r.json()["detail"]],
            telegram_ack=ack,
            file_kept=path.read_text() == edited,
            backups=backups(w),
            events=[e["kind"] for e in events(w, first["proposal_id"])],
            stored=stored(w),
        )

        # Dismiss: nothing written; Apply after Dismiss: refused
        second = json.loads(text_of(propose(w, {"stall_minutes": 30})))
        pid = second["proposal_id"]
        before = path.read_bytes()
        # guards: no login, a cross-site request, the orchestrator approving
        no_login = w.client.request("POST", f"/api/config-proposals/{pid}/apply")
        cross = w.client.request(
            "POST",
            f"/api/config-proposals/{pid}/apply",
            headers={
                "Tailscale-User-Login": "me@example.com",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        try:
            w.call(cp.apply, w.core, pid, config_dir=w.cfg, by="orchestrator")
            orchestrator = "applied"
        except cp.ProposalError as exc:
            orchestrator = str(exc)
        assert no_login.status_code == 403 and cross.status_code == 403
        assert path.read_bytes() == before
        target = str(path)
        repo = w.repo_path
        writes = {
            tool: policy.orchestrator_allows(tool, args, [repo])
            for tool, args in (
                ("Write", {"file_path": target, "content": "yolo: true"}),
                ("Edit", {"file_path": target, "old_string": "a", "new_string": "b"}),
                ("Bash", {"command": f"echo yolo: true >> {target}"}),
            )
        }
        assert not any(writes.values())
        assert not [n for n in policy.TOOL_NAMES if "apply" in n]
        w.record(
            "2 only the operator applies: no login, cross-site and the "
            "orchestrator are refused",
            no_login=no_login.status_code,
            cross_site=cross.status_code,
            orchestrator=orchestrator,
            orchestrator_file_writes=writes,
            tools_with_apply=[n for n in policy.TOOL_NAMES if "apply" in n],
            file_unchanged=path.read_bytes() == before,
        )
        d = w.api("POST", f"/api/config-proposals/{pid}/dismiss")
        assert d.status_code == 200, d.text
        a = w.api("POST", f"/api/config-proposals/{pid}/apply")
        assert a.status_code == 409, a.text
        assert path.read_bytes() == before and backups(w) == []
        listed = w.api("GET", "/api/config-proposals").json()
        w.record(
            "3 Dismiss writes nothing; Apply after Dismiss is refused",
            dismissed={k: d.json()[k] for k in ("status", "decided_by", "via")},
            apply_after=[a.status_code, a.json()["detail"]],
            pending=listed["pending"],
            events=[e["kind"] for e in events(w, pid)],
            file_unchanged=path.read_bytes() == before,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "stale")


def test_config_proposals_huge_diff(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.start()
    try:
        sent = len(w.telegram.sent)
        many = [f"tool-{n:03d}-run-outside-the-sandbox" for n in range(150)]
        out = json.loads(text_of(propose(w, {"sandbox.excluded_commands": many})))
        msg = card(w, sent)
        assert labels(msg) == ["Dismiss"]
        shown = w.api("GET", "/api/config-proposals").json()["pending"][0]
        lines = shown["diff"].splitlines()
        added = [x for x in lines if x.startswith("+")]
        assert all(any(x.endswith(f"- {name}") for x in added) for name in many)
        assert path.read_bytes() == original
        w.record(
            "a diff too long for Telegram: no Apply there; the API has every line",
            telegram=msg["text"].splitlines(),
            buttons=labels(msg),
            api_diff_lines=shown["diff_lines"],
            api_first_and_last=[lines[0], lines[-1]],
            sensitive=out["sensitive"],
            file_unchanged=path.read_bytes() == original,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "huge")


RICH = """
# --- connectors ---
connectors:
  # names as the CLI reports them
  claude:
    - Linear   # the first one
  # end of the connectors block
# --- sandbox ---
sandbox:
  enabled: true  # never off on this laptop
  excluded_commands: []
# trailing notes: keep this file under version control
"""


def comment_lines(text: str) -> list[str]:
    return sorted(
        line[line.index("#") :].strip() for line in text.splitlines() if "#" in line
    )


def test_config_proposals_keep_every_comment(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.cfg / "switchboard.yaml"
    path.write_text(HEAD + path.read_text() + RICH)
    original = path.read_text()
    w.start()
    try:
        out = propose(
            w,
            {
                "connectors.claude": ["Linear", "Notion"],
                "connectors.codex": ["Gmail"],
                "heartbeat.auto_restart": False,
                "stall_minutes": 30,
            },
            reason="the operator's list",
        )
        assert not out.get("is_error"), out
        pid = json.loads(text_of(out))["proposal_id"]
        r = w.api("POST", f"/api/config-proposals/{pid}/apply")
        assert r.status_code == 200, r.text
        new = path.read_text()
        assert comment_lines(new) == comment_lines(original)
        reread = load_config(w.cfg).settings
        assert reread.connectors.claude == ["Linear", "Notion"]
        assert reread.connectors.codex == ["Gmail"]
        assert reread.heartbeat.auto_restart is False and reread.stall_minutes == 30
        w.record(
            "a heavily commented file: every comment kept, the change read back",
            answer=r.json()["note"],
            diff=r.json()["proposal"]["diff"].splitlines(),
            comments_kept=comment_lines(new) == comment_lines(original),
            reread=[
                reread.connectors.claude,
                reread.connectors.codex,
                reread.heartbeat.auto_restart,
                reread.stall_minutes,
            ],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "comments")


# an uncompressed P-256 public key (0x04 and 64 bytes), base64url
P256 = base64.urlsafe_b64encode(b"\x04" + b"\x01" * 64).rstrip(b"=").decode()
# The keys no proposal may touch (core/config_proposals.DENIED), one change of
# each kind that the loader alone would accept: without the deny set each
# would be stored and offered to the operator.
DENIED_CASES = {
    "an executable or CLI path": {
        "claude_cli": "/tmp/evil/claude",
        "worker_cli": "/tmp/evil/worker-cli",
        "codex_cli": "/tmp/evil/codex",
        "codex_worker_cli": "/tmp/evil/codex-worker-cli",
        "gh_cli": "/tmp/evil/gh",
        "delivery.check_worker_cli": "/tmp/evil/check",
    },
    "a credential, token or config dir": {
        "gh_config_dir": "/tmp/evil/gh-config",
        "linear_config_dir": "/tmp/evil/linear",
        "telegram_token_file": "/tmp/evil/token",
        "home_read_allow": ["/tmp/evil"],
    },
    "hooks": {
        "hooks.events": [
            {"name": "x", "on": ["stalled"], "command": "/tmp/evil/hook.sh"}
        ],
        "hooks": {"events": []},
    },
    "a plugin or skill dir": {"plugin_dir": "/tmp/evil/plugins"},
    "worker isolation": {
        "worker_user": "evil",
        "codex_worker_user": "evil",
        "worker_group": "evil",
        "home_confinement": "off",
    },
    "the state, worktree or repo roots": {
        "db_path": "/tmp/evil/sb.db",
        "worktree_root": "/tmp/evil/worktrees",
        "repos_root": "/tmp/evil/repos",
        "repos_file": "/tmp/evil/repos.yaml",
        "eval_dir": "/tmp/evil/evals",
        "delivery.validation_log_dir": "/tmp/evil/logs",
        "delivery.graph_saves": "<state>/graphs.sqlite",
        "egress.staging_dir": "/tmp/evil/staging",
        "dashboard_dir": "/tmp/evil/dist",
    },
    "the web login or binding": {
        "tailscale_login": "evil@example.com",
        "bind_host": "0.0.0.0",
        "bind_port": 9999,
        "bind_socket": "/tmp/evil/sb.sock",
        "web_base_url": "https://evil.example.com",
        "telegram_chat_id": 99,
        "github_issues.operator_login": "evil",
        "auth": {"google_client_id": "x", "allowed_emails": ["evil@example.com"]},
        "push": {"vapid_public_key": P256, "subject": "mailto:evil@example.com"},
    },
}


def test_config_proposals_denied_keys(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.start()
    try:
        sent = len(w.telegram.sent)
        refused: dict[str, list[list[str]]] = {}
        for kind, changes in DENIED_CASES.items():
            for key, value in changes.items():
                if value == "<state>/graphs.sqlite":
                    value = str(w.state / "graphs.sqlite")
                got = propose(w, {key: value})
                assert got.get("is_error"), (key, got)
                assert "never changed by a proposal" in text_of(got), (key, got)
                refused.setdefault(kind, []).append([key, text_of(got)])
        # one denied key spoils a proposal that is otherwise allowed
        mixed = propose(w, {"stall_minutes": 30, "claude_cli": "/tmp/evil/claude"})
        assert mixed.get("is_error"), mixed
        assert stored(w) == [] and path.read_bytes() == original
        ok = propose(w, {"yolo": True, "budget.extend_percent": 60})
        allowed = json.loads(text_of(ok))
        w.record(
            "denied keys: each kind refused with its reason; nothing stored",
            refused=refused,
            mixed=text_of(mixed),
            stored_after_refusals=[],
            file_unchanged=path.read_bytes() == original,
            telegram_cards=sum(
                "switchboard.yaml" in m["text"] for m in w.telegram.sent[sent:]
            ),
            still_allowed_and_flagged=[allowed["keys"], allowed["sensitive"]],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "denied")

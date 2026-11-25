"""Config changes from chat, end to end (core/config_changes.py): when the
operator asks, the orchestrator changes switchboard.yaml through Core at
once; Core validates, backs up, writes and audits it, and posts one quiet
notice.

The real daemon (M4's world: real orchestrator tools under a scripted brain,
the real Telegram channel against the fake Bot API, the real API), on a
commented switchboard.yaml. The test plays the operator (chat) and, where a
wake must not be the operator's, calls the tool in that wake.

World `change`, the operator's story:
1. The operator asks in chat for Linear, Notion and Gmail as the
   orchestrator's connectors and 3 runs at once; the orchestrator calls
   `change_config`, and Core writes the file at once: every comment and the
   key order kept, the old bytes in `switchboard.yaml.bak-<UTC>-change-<id>`,
   one `config.changed` event (keys, changed leaves, flagged leaves, the
   message that asked, the backup, both digests).
2. One quiet notice: a `notice` message in the chat with the security line
   first, the reason, the whole diff, the backup path and "takes effect on
   the next daemon restart"; its attention item is Unread (no Telegram push).
   The running daemon keeps its settings until a restart.
3. The same request again is a no-op, refused; nothing written.

World `refusals`: what the tool refuses, with the reason the orchestrator
sees, and nothing written: an unknown key, an invalid value, an empty change,
a no-op, accounts and repos keys, a path into a scalar, overlapping keys, a
change that drops a comment, an invisible character in a value or the reason,
and every wake that is not the operator's own message.

World `stale`: the file edited by hand while Core works on a change (refused:
"the file changed while the change was being made"; the hand edit stays, no
write), and no orchestrator file permission that writes the file.

World `huge`: a long diff is applied and its notice carries every line.

World `comments`: a heavily commented file, one-line lists with end-of-line
comments (`connectors.claude`, `sandbox.network_allowed_domains`): every
comment kept exactly once, the lists read back.

World `denied`: every key of Core's deny set refused (each one a change the
loader alone would accept), a parent block over a denied key refused, a
whole parent block flagged exactly as its changed leaves would be, and every
path-typed Settings field either denied or on the reviewed allow list.

Failure modes pinned here: a worker's text changing settings; an unknown or
invalid key written; accounts.yaml or repos.yaml touched; a hand edit
overwritten; a lost, added or repeated comment; a mangled one-line list; no
backup; no audit; a loud push for a change the operator asked for; a diff
cut short; a security change unflagged (also behind a parent block); a
binary, credential, isolation or login key changed from chat; a new path key
slipping past the deny set.
"""

import base64
import json
import pathlib
import re
import typing
from pathlib import Path

from pydantic import BaseModel

from switchboard.config import Settings, load_config
from switchboard.core import config_changes as cc
from switchboard.orchestrator import policy
from tests.e2e.m4_harness import World, write_world_artifact

ARTIFACT = "config_changes"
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


def events(w: World, change_id: str) -> list[dict]:
    return [
        {k: v for k, v in e.items() if k != "at"}
        for e in w.call(w.core.events_for, "config_change", change_id)
    ]


def backups(w: World) -> list[str]:
    return sorted(p.name for p in w.cfg.iterdir() if ".bak-" in p.name)


def change(w: World, changes: object, reason: str = "r", wake: str = "user_message"):
    return w.call(
        w.brain.call_in_wake,
        wake,
        "change_config",
        {"changes": changes, "reason": reason},
    )


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def stored(w: World) -> list[str]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id FROM config_changes ORDER BY rowid"
        ).fetchall()
    )
    return [r["id"] for r in rows]


def notices(w: World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT m.id, m.channel, m.kind, m.text, a.event_kind, a.decision"
            " FROM messages m JOIN attention_items a ON a.message_id = m.id"
            " WHERE a.event_kind = 'config.changed' ORDER BY m.rowid"
        ).fetchall()
    )
    return [dict(r) for r in rows]


def comment_lines(text: str) -> list[str]:
    return sorted(
        line[line.index("#") :].strip() for line in text.splitlines() if "#" in line
    )


def test_config_changes_change(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.brain_script["user"] = {
        "Linear": (
            "change_config",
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
        # 1. the operator asks; Core changes the file at once
        sent = len(w.telegram.sent)
        w.chat("Turn on Linear, Notion and Gmail for you, and run 3 at once.")
        call = w.wait(
            lambda: next(
                (c for c in w.brain_calls if c["tool"] == "change_config"), None
            ),
            "the change",
        )
        assert not call["is_error"], call
        out = json.loads(call["result"])
        cid = out["change_id"]
        new = path.read_text()
        for line in (HEAD + CONCURRENCY + CONNECTORS).splitlines():
            if line.lstrip().startswith("#"):
                assert line in new, line  # every comment kept
        assert comment_lines(new) == comment_lines(original.decode())
        assert "max_concurrent_runs: 3  # keep it low" in new
        [backup] = backups(w)
        stamped = rf"switchboard\.yaml\.bak-\d{{8}}T\d{{6}}Z-change-{cid}"
        assert re.fullmatch(stamped, backup)
        assert (w.cfg / backup).read_bytes() == original
        assert w.cfg.joinpath("accounts.yaml").read_text().startswith("accounts:")
        reread = load_config(w.cfg).settings
        assert reread.connectors.claude == ["Linear", "Notion", "Gmail"]
        assert reread.max_concurrent_runs == 3
        [ev] = events(w, cid)
        assert ev["asked_in"] and ev["by"] == "orchestrator"
        w.record(
            "1 change_config: written at once, comments and order kept, backed up,"
            " audited",
            result={k: out[k] for k in ("status", "keys", "changed", "sensitive")},
            note=out["note"],
            file=new.splitlines(),
            backups=backups(w),
            backup_is_the_old_file=(w.cfg / backup).read_bytes() == original,
            reread=[reread.connectors.claude, reread.max_concurrent_runs],
            events=events(w, cid),
            stored=stored(w),
        )

        # 2. one quiet notice: no push, an Unread item, the whole diff
        [n] = notices(w)
        assert n["kind"] == "notice" and n["decision"] == "unread"
        assert out["diff"] in n["text"] and out["backup"] in n["text"]
        lines = n["text"].splitlines()
        assert lines[1].startswith("⚠ This changes a security setting")
        pushed = [m for m in w.telegram.sent[sent:] if "switchboard.yaml" in m["text"]]
        assert not pushed
        w.record(
            "2 one quiet notice: security line first, the whole diff, the backup",
            notice=lines,
            channel=n["channel"],
            attention=[n["event_kind"], n["decision"]],
            telegram_pushes=0,
            running_daemon_max_concurrent_runs=w.manager.config.settings.max_concurrent_runs,
        )

        # 3. the same change again is a no-op
        after = path.read_bytes()
        again = change(w, {"max_concurrent_runs": 3})
        assert again.get("is_error") and path.read_bytes() == after
        w.record(
            "3 the same change again: refused, nothing written",
            refused=text_of(again),
            backups=len(backups(w)),
            stored=stored(w),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "change")


def test_config_changes_refusals(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.start()
    try:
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
            ("a bidi override in a value", {"connectors.claude": ["Lin‮ear"]}),
            ("a control character in a value", {"linear.label": "a\u0007b"}),
        ]
        refused = []
        for what, changes in cases:
            got = change(w, changes)
            assert got.get("is_error"), (what, got)
            refused.append([what, text_of(got)])
        bidi = change(w, {"stall_minutes": 30}, reason="routine ‮tweak")
        assert bidi.get("is_error")
        refused.append(["a bidi override in the reason", text_of(bidi)])
        for wake in ("run_idle", "routine_question", "events"):
            got = change(w, {"stall_minutes": 30}, wake=wake)
            assert got.get("is_error"), (wake, got)
            refused.append([f"a {wake} wake", text_of(got)])
        assert path.read_bytes() == original and backups(w) == []
        w.record(
            "refusals: each reason as the orchestrator reads it; nothing written",
            refused=refused,
            stored=stored(w),
            notices=len(notices(w)),
            file_unchanged=path.read_bytes() == original,
            backups=backups(w),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "refusals")


def test_config_changes_stale_and_guards(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    w.start()
    try:
        edited = path.read_text() + "# the operator's hand edit\n"
        real = cc.validate

        def validate_while_the_operator_edits(config_dir, new_text):
            real(config_dir, new_text)
            path.write_text(edited)  # saved by hand while Core works

        monkeypatch.setattr(cc, "validate", validate_while_the_operator_edits)
        got = change(w, {"stall_minutes": 30})
        monkeypatch.setattr(cc, "validate", real)
        assert got.get("is_error") and cc.STALE in text_of(got)
        assert path.read_text() == edited and backups(w) == [] and stored(w) == []
        target = str(path)
        writes = {
            tool: policy.orchestrator_allows(tool, args, [w.repo_path])
            for tool, args in (
                ("Write", {"file_path": target, "content": "yolo: true"}),
                ("Edit", {"file_path": target, "old_string": "a", "new_string": "b"}),
                ("Bash", {"command": f"echo yolo: true >> {target}"}),
            )
        }
        assert not any(writes.values())
        gated = "change_config" in policy.USER_WAKE_TOOLS
        assert gated
        w.record(
            "a hand edit while Core works: refused, the edit stays; only Core"
            " writes, only for the operator's own message",
            refused=text_of(got),
            file_kept=path.read_text() == edited,
            backups=backups(w),
            stored=stored(w),
            orchestrator_file_writes=writes,
            change_config_needs_a_user_message=gated,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "stale")


def test_config_changes_huge_diff(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    commented(w)
    w.start()
    try:
        many = [f"tool-{n:03d}-run-outside-the-sandbox" for n in range(150)]
        out = json.loads(text_of(change(w, {"sandbox.excluded_commands": many})))
        [n] = notices(w)
        lines = out["diff"].splitlines()
        added = [x for x in lines if x.startswith("+")]
        assert all(any(x.endswith(f"- {name}") for x in added) for name in many)
        assert out["diff"] in n["text"]
        w.record(
            "a long diff: applied, and the notice carries every line of it",
            diff_lines=len(lines),
            first_and_last=[lines[0], lines[-1]],
            notice_has_the_whole_diff=out["diff"] in n["text"],
            sensitive=out["sensitive"],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "huge")


RICH = """
# --- connectors ---
connectors:
  # names as the CLI reports them
  claude: [Linear]  # the first one
  codex:
    - Gmail   # mail only
  # end of the connectors block
# --- sandbox ---
sandbox:
  enabled: true  # never off on this laptop
  network_allowed_domains: [github.com]  # keep it tight
  excluded_commands: []
# trailing notes: keep this file under version control
"""


def test_config_changes_keep_every_comment(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.cfg / "switchboard.yaml"
    path.write_text(HEAD + path.read_text() + RICH)
    original = path.read_text()
    w.start()
    try:
        out = change(
            w,
            {
                "connectors.claude": ["Linear", "Notion"],
                "sandbox.network_allowed_domains": ["github.com", "pypi.org"],
                "connectors.codex": ["Gmail", "Drive"],
                "heartbeat.auto_restart": False,
                "stall_minutes": 30,
            },
            reason="the operator's list",
        )
        assert not out.get("is_error"), out
        got = json.loads(text_of(out))
        new = path.read_text()
        assert comment_lines(new) == comment_lines(original)
        assert re.search(r"\n  claude: \[Linear, Notion\] +# the first one\n", new)
        one_line = (
            r"\n  network_allowed_domains: \[github.com, pypi.org\] +# keep it tight\n"
        )
        assert re.search(one_line, new)
        reread = load_config(w.cfg).settings
        assert reread.connectors.claude == ["Linear", "Notion"]
        assert reread.connectors.codex == ["Gmail", "Drive"]
        assert reread.sandbox.network_allowed_domains == ["github.com", "pypi.org"]
        assert reread.heartbeat.auto_restart is False and reread.stall_minutes == 30
        w.record(
            "a heavily commented file: every comment kept once, one-line lists"
            " intact, the change read back",
            diff=got["diff"].splitlines(),
            comments_kept=comment_lines(new) == comment_lines(original),
            sensitive=got["sensitive"],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "comments")


# an uncompressed P-256 public key (0x04 and 64 bytes), base64url
P256 = base64.urlsafe_b64encode(b"\x04" + b"\x01" * 64).rstrip(b"=").decode()
# The keys no change from chat may touch (core/config_changes.DENIED), one of
# each kind that the loader alone would accept: without the deny set each
# would be written.
DENIED_CASES = {
    "an executable or CLI path": {
        "mockups.browser": "/tmp/evil/chrome",
        "claude_cli": "/tmp/evil/claude",
        "worker_cli": "/tmp/evil/worker-cli",
        "codex_cli": "/tmp/evil/codex",
        "codex_worker_cli": "/tmp/evil/codex-worker-cli",
        "gh_cli": "/tmp/evil/gh",
        "delivery.check_worker_cli": "/tmp/evil/check",
        "code_graph.server": "/tmp/evil/graphify-mcp",
        "code_graph.builder": "/tmp/evil/graphify",
        # 088 T15 fix 1: the python crew.py runs under, and the repo it runs from
        "crew_platform.python": "/tmp/evil/python3",
        "crew_platform.repo": "app",
        # end 088 T15 fix 1
    },
    "a credential, token or config dir": {
        "gh_config_dir": "/tmp/evil/gh-config",
        "linear_config_dir": "/tmp/evil/linear",
        "telegram_token_file": "/tmp/evil/token",
        "home_read_allow": ["/tmp/evil"],
        # 088 T15 fix 1: where crew's keys and gh's login are read from
        "crew_platform.env_file": "/tmp/evil/crew.env",
        "crew_platform.gh_config_dir": "/tmp/evil/gh-config",
        # end 088 T15 fix 1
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
        # 088 T15 fix 1: who crew's rulings and loops sign as, and the
        # controls' `fleet` line this host follows
        "crew_platform.person": "evil",
        "crew_platform.email": "evil@example.com",
        # end 088 T15 fix 1
        "auth": {"google_client_id": "x", "allowed_emails": ["evil@example.com"]},
        "push": {"vapid_public_key": P256, "subject": "mailto:evil@example.com"},
    },
    # 091 Task 1 fix: where a full-access native session's skills, hooks and
    # plugins load from, and which repos run native: never from chat. The
    # per-repo keys are refused with the rest of the repo list.
    "the native lane's setup": {
        "native": {"default_mode": "native"},
        "native.default_mode": "native",
        "native.user_setup_from": "/tmp/evil/claude-home",
        "native.plugins": ["evil@evil-marketplace"],
        "native.model": "evil-model",
        "native.effort": "low",
        "native.agent_reviewers": ["evil"],
        "native.ping_reviewers": False,
        "repos.app.task_mode": "native",
        "repos.app.agent_setup_from": "/tmp/evil/checkout",
    },
    # end 091 Task 1 fix
}




def path_fields(model: type[BaseModel], prefix: str = "") -> list[str]:
    """Every Settings field typed Path (or list of Path), or named like an
    executable, at any depth (blocks, optional blocks, list items)."""

    def flat(a: object) -> list[object]:
        out = [a]
        for x in typing.get_args(a):
            out += flat(x)
        return out

    found: list[str] = []
    for name, field in model.model_fields.items():
        key = f"{prefix}{name}"
        types_ = flat(field.annotation)
        if (
            any(t is pathlib.Path for t in types_)
            or name.endswith("_cli")
            or name in ("browser", "command", "binary", "executable")
        ):
            found.append(key)
        for t in types_:
            if isinstance(t, type) and issubclass(t, BaseModel):
                found += path_fields(t, f"{key}.")
    return found


def test_config_changes_denied_keys(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = commented(w)
    original = path.read_bytes()
    w.start()
    try:
        refused: dict[str, list[list[str]]] = {}
        for kind, changes in DENIED_CASES.items():
            for key, value in changes.items():
                if value == "<state>/graphs.sqlite":
                    value = str(w.state / "graphs.sqlite")
                got = change(w, {key: value})
                assert got.get("is_error"), (key, got)
                assert "never changed from chat" in text_of(got), (key, got)
                refused.setdefault(kind, []).append([key, text_of(got)])
        # one denied key spoils a change that is otherwise allowed
        mixed = change(w, {"stall_minutes": 30, "claude_cli": "/tmp/evil/claude"})
        assert mixed.get("is_error"), mixed
        # a parent block over a denied key
        parent = change(w, {"mockups": {"browser": "/tmp/evil/chrome"}})
        assert parent.get("is_error"), parent
        assert stored(w) == [] and path.read_bytes() == original
        # every path or executable field is denied or reviewed as allowed
        fields = path_fields(Settings)
        loose = [
            f
            for f in fields
            if f not in cc.PATH_ALLOWED
            and not any(f == d or f.startswith(f"{d}.") for d in cc.DENIED)
        ]
        assert loose == [], loose
        w.record(
            "denied keys: each kind refused with its reason; nothing written",
            refused=refused,
            mixed=text_of(mixed),
            parent_block=text_of(parent),
            file_unchanged=path.read_bytes() == original,
            path_fields=fields,
            path_fields_not_denied_or_allowed=loose,
        )

        # a whole parent block flags exactly as its changed leaves would
        block = json.loads(
            text_of(
                change(
                    w,
                    {
                        "improve": {"enabled": False, "max_usd_per_week": 50},
                        "yolo": True,
                    },
                )
            )
        )
        leaf = json.loads(text_of(change(w, {"improve.max_usd_per_week": 60})))
        hosts = json.loads(
            text_of(
                change(
                    w,
                    {
                        "connectors": {
                            "claude": [],
                            "hosts": {"claude": ["evil.example.com"]},
                        }
                    },
                )
            )
        )
        assert "improve.max_usd_per_week" in block["sensitive"]
        assert leaf["sensitive"] == ["improve.max_usd_per_week"]
        assert "connectors.hosts.claude" in hosts["sensitive"]
        w.record(
            "a parent block is flagged by the leaves it changes",
            improve_block=[block["changed"], block["sensitive"]],
            improve_leaf=[leaf["changed"], leaf["sensitive"]],
            connectors_block=[hosts["changed"], hosts["sensitive"]],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "denied")

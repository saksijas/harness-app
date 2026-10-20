"""Config proposals: the orchestrator may only PROPOSE a change to
switchboard.yaml; the operator's tap applies it (the grants pattern,
core/grants.py, for the settings file).

- `propose` (the orchestrator's `propose_config_change`): `changes` maps a
  dotted key path of switchboard.yaml (`connectors.claude`) to its new value.
  Core reads the file, applies the changes in memory with comments and key
  order kept (ruamel.yaml round trip), and validates the WHOLE result with
  the daemon's own loader (`config.load_config(settings_text=...)`). Refused,
  with the reason the orchestrator reads: an unknown key (every part must be
  a Settings field), a key of accounts.yaml or the repo list, an invalid
  value, an empty change, a no-op, a change already waiting. A stored
  proposal keeps the file's SHA-256 at proposal time, the SHA-256 of the
  exact bytes it would write, the unified diff, the reason and who proposed.
- The operator sees ONE card through the attention gate (`gate.config`):
  the reason, "This changes a security setting" when a key is in SENSITIVE,
  the whole diff, Apply and Dismiss (dashboard: Chat and Home; Telegram:
  channels/config_telegram.py, which offers no Apply on a diff too long to
  show in one message).
- `apply` (the operator only): the file is read again; a different SHA-256
  refuses it ("the file changed since this was proposed") and closes the
  proposal `stale`. Otherwise the change is rendered and validated again, the
  bytes must be the ones proposed, the old file is copied to
  `switchboard.yaml.bak-<UTC stamp>-proposal-<id>` (kept, never deleted) and
  the new bytes replace it atomically (temp file in the same directory,
  fsync, os.replace, the old mode). The `config_proposal.applied` event names
  the keys, who, through what and the backup.
- `dismiss` closes it with no write. Every answer is a compare-and-set on a
  `pending` row: a second Apply, or an Apply after Dismiss, changes nothing.

The daemon reads switchboard.yaml once, at startup (only the repo list is
re-read while it runs), so an applied change takes effect on the next daemon
restart (RESTART_NOTE). accounts.yaml and the repo list are never read for
writing here.
"""

import collections
import contextlib
import difflib
import hashlib
import io
import itertools
import json
import os
import re
import sqlite3
import stat
import time
import types
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import CommentMark
from ruamel.yaml.error import YAMLError as RuamelError
from ruamel.yaml.scalarstring import SingleQuotedScalarString
from ruamel.yaml.tokens import CommentToken
from ruamel.yaml.util import load_yaml_guess_indent

from switchboard.config import Settings, config_error_text, load_config
from switchboard.core.store import new_id

if TYPE_CHECKING:
    from switchboard.core.service import Core

FILE = "switchboard.yaml"
SUBJECT = "config_proposal"
STATUSES = ("pending", "applied", "dismissed", "stale")
MAX_REASON = 500  # grants.MAX_REASON
MAX_CHANGES = 20
MAX_KEY = 200
MAX_VALUE = 8000  # characters of a value's JSON
MAX_DIFF_LINES = 600
STALE = "the file changed since this was proposed"
RESTART_NOTE = "Saved. Takes effect on the next daemon restart."
SECURITY_LINE = "This changes a security setting"
REFUSED_ROOTS = ("accounts", "repos")
# Keys no proposal may touch, whatever the operator would tap: they name what
# the daemon executes or trusts (a binary, a credential, a hook, a plugin), the
# state it keeps, or who may reach it. Refused at proposal time and again at
# Apply, with the kind as the reason; a key above one of them (`delivery`,
# `egress`, `github_issues` whole) is refused too. The operator edits these
# by hand.
DENIED: dict[str, str] = {
    # executables and CLI paths
    "claude_cli": "an executable or CLI path",
    "worker_cli": "an executable or CLI path",
    "codex_cli": "an executable or CLI path",
    "codex_worker_cli": "an executable or CLI path",
    "gh_cli": "an executable or CLI path",
    "delivery.check_worker_cli": "an executable or CLI path",
    # credentials, tokens and config dirs (account homes live in accounts.yaml)
    "gh_config_dir": "a credential, token or config dir",
    "linear_config_dir": "a credential, token or config dir",
    "telegram_token_file": "a credential, token or config dir",
    "home_read_allow": "a credential, token or config dir",
    # worker isolation: the OS users runs execute as and the laptop's home
    # confinement (unsetting them weakens isolation)
    "worker_user": "worker isolation",
    "codex_worker_user": "worker isolation",
    "worker_group": "worker isolation",
    "home_confinement": "worker isolation",
    # hooks (operator commands Switchboard runs)
    "hooks": "hooks",
    # plugins and skills
    "plugin_dir": "a plugin or skill dir",
    # the state, worktree and repo roots
    "db_path": "the state, worktree or repo roots",
    "worktree_root": "the state, worktree or repo roots",
    "repos_root": "the state, worktree or repo roots",
    "repos_file": "the state, worktree or repo roots",
    "eval_dir": "the state, worktree or repo roots",
    "delivery.validation_log_dir": "the state, worktree or repo roots",
    "delivery.graph_saves": "the state, worktree or repo roots",
    "egress.staging_dir": "the state, worktree or repo roots",
    "dashboard_dir": "the state, worktree or repo roots",
    # the web login and binding (and who the operator is on Telegram, GitHub)
    "tailscale_login": "the web login or binding",
    "bind_host": "the web login or binding",
    "bind_port": "the web login or binding",
    "bind_socket": "the web login or binding",
    "web_base_url": "the web login or binding",
    "auth": "the web login or binding",
    "push": "the web login or binding",
    "telegram_chat_id": "the web login or binding",
    "github_issues.operator_login": "the web login or binding",
}
# Keys a proposal may change that weaken or move a security boundary: the
# card says so in one plain line. A key matches itself and everything under it.
SENSITIVE = (
    "yolo",
    "sandbox",
    "egress",
    "connectors.hosts",
    # budget and caps
    "budget",
    "max_concurrent_runs",
    "delivery.max_correction_cycles",
    "delivery.fixup_cap",
    "delivery.rebuild_cap",
    "improve.max_usd_per_week",
    # accounts
    "orchestrator_account",
    "auto_move_on_limit",
    "usage_skip_percent",
)


class ProposalError(ValueError):
    """A proposal refused, or an answer that cannot be made; says why."""


class AlreadyDecided(ProposalError):
    pass


class StaleFile(ProposalError):
    pass


class Missing(ProposalError):
    pass


@dataclass(frozen=True)
class Proposal:
    id: str
    changes: dict[str, Any]
    reason: str
    diff: str
    base_sha256: str
    new_sha256: str
    sensitive: tuple[str, ...]
    status: str
    proposed_by: str
    created_at: str
    decided_at: str | None
    decided_by: str | None
    via: str | None
    backup_path: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Proposal":
        return cls(
            id=row["id"],
            changes=json.loads(row["changes_json"]),
            reason=row["reason"],
            diff=row["diff"],
            base_sha256=row["base_sha256"],
            new_sha256=row["new_sha256"],
            sensitive=tuple(json.loads(row["sensitive_json"])),
            status=row["status"],
            proposed_by=row["proposed_by"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            decided_by=row["decided_by"],
            via=row["via"],
            backup_path=row["backup_path"],
        )

    @property
    def keys(self) -> list[str]:
        return list(self.changes)

    @property
    def diff_lines(self) -> int:
        return len(self.diff.splitlines())

    @property
    def security_line(self) -> str | None:
        return SECURITY_LINE if self.sensitive else None

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "keys": self.keys,
            "changes": self.changes,
            "reason": self.reason,
            "diff": self.diff,
            "diff_lines": self.diff_lines,
            "sensitive": list(self.sensitive),
            "security_line": self.security_line,
            "status": self.status,
            "proposed_by": self.proposed_by,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "decided_by": self.decided_by,
            "via": self.via,
            "backup_path": self.backup_path,
        }


# --- the change, in memory ---------------------------------------------------


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _model_of(annotation: Any) -> type[BaseModel] | None:
    """The settings block a field holds (`X` or `X | None`), else None (a
    single value, a list or a map: set whole)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        for arg in typing.get_args(annotation):
            if (got := _model_of(arg)) is not None:
                return got
    return None


def check_key(key: Any) -> list[str]:
    """The key's parts; ProposalError unless every part is a Settings field."""
    if not isinstance(key, str) or not key.strip():
        raise ProposalError("each key is a dotted path of switchboard.yaml")
    if len(key) > MAX_KEY:
        raise ProposalError(f"key {key[:40]!r}... is too long")
    parts = key.split(".")
    if any(not p for p in parts):
        raise ProposalError(f"key {key!r} has an empty part")
    if parts[0] in REFUSED_ROOTS:
        raise ProposalError(
            f"{key}: accounts.yaml and the repo list are never changed by a "
            "proposal; the operator edits them"
        )
    for denied, kind in DENIED.items():
        covers = denied.startswith(f"{key}.")
        if key == denied or key.startswith(f"{denied}.") or covers:
            what = f"{key} (covers {denied})" if covers else key
            raise ProposalError(
                f"{what}: {kind}, never changed by a proposal; the operator edits "
                f"{FILE} by hand"
            )
    model: type[BaseModel] | None = Settings
    for i, part in enumerate(parts):
        if model is None:
            whole = ".".join(parts[:i])
            raise ProposalError(f"{key}: {whole} is one value; set {whole} whole")
        fields = model.model_fields
        if part not in fields:
            where = ".".join(parts[:i]) or "switchboard.yaml"
            close = difflib.get_close_matches(part, list(fields), n=3)
            hint = f"; did you mean {', '.join(close)}?" if close else ""
            raise ProposalError(f"unknown key {key!r} (no {part!r} in {where}){hint}")
        model = _model_of(fields[part].annotation)
    return parts


def sensitive_keys(keys: list[str]) -> tuple[str, ...]:
    return tuple(
        k for k in keys if any(k == s or k.startswith(f"{s}.") for s in SENSITIVE)
    )


_BLOCK_KEY = re.compile(r"""^[^#'"]*:\s*(#.*)?$""")


def _mapping_indent(text: str) -> int | None:
    """How far the file indents a nested mapping (the first one it has)."""
    opener: int | None = None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s == "---":
            continue
        indent = len(line) - len(line.lstrip(" "))
        if opener is not None and indent > opener and not s.startswith("-"):
            return indent - opener
        opener = indent if _BLOCK_KEY.match(s) and not s.startswith("-") else None
    return None


def _yaml(text: str) -> YAML:
    """A round-trip YAML that writes the file's own indentation back."""
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096  # never re-wrap a long line
    mapping = _mapping_indent(text) or 2
    try:
        _, seq, offset = load_yaml_guess_indent(text)
    except Exception:
        seq, offset = None, None
    if offset is None or seq is None:  # no block sequence in the file
        seq, offset = mapping, 0
    y.indent(mapping=mapping, sequence=seq, offset=offset)
    return y


def _commented(value: Any) -> Any:
    """Plain data as ruamel's commented types (so a comment can hang on it)."""
    if isinstance(value, dict) and not isinstance(value, CommentedMap):
        return CommentedMap((_commented(k), _commented(v)) for k, v in value.items())
    if isinstance(value, list) and not isinstance(value, CommentedSeq):
        return CommentedSeq(_commented(v) for v in value)
    if isinstance(value, str) and _reads_as(value) != value:
        # the daemon reads YAML 1.1 (PyYAML): "off", "yes", "1e3" plain
        # would come back as a bool or a number, so they are quoted
        return SingleQuotedScalarString(value)
    return value


def _reads_as(text: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _carrier(node: Any, key: Any) -> tuple[Any, Any, int]:
    """Where the comment after node[key]'s last line lives: (container, its
    key or index, the slot in ca.items)."""
    value = node[key]
    if isinstance(value, CommentedMap) and len(value):
        return _carrier(value, list(value)[-1])
    if isinstance(value, CommentedSeq) and len(value) and not value.fa.flow_style():
        last = len(value) - 1
        if isinstance(value[last], CommentedMap | CommentedSeq) and len(value[last]):
            inner = value[last]
            if isinstance(inner, CommentedMap):
                return _carrier(inner, list(inner)[-1])
        return value, last, 0
    return node, key, 2


def _token(where: tuple[Any, Any, int]) -> Any:
    container, key, slot = where
    entry = container.ca.items.get(key)
    return entry[slot] if entry and len(entry) > slot else None


def _put(where: tuple[Any, Any, int], token: Any) -> None:
    container, key, slot = where
    entry = container.ca.items.setdefault(key, [None, None, None, None])
    while len(entry) <= slot:
        entry.append(None)
    entry[slot] = token


def _append(where: tuple[Any, Any, int], token: Any) -> None:
    """Add comment lines after whatever comment `where` already carries."""
    have = _token(where)
    if have is None or not isinstance(getattr(have, "value", None), str):
        _put(where, token)
        return
    text = have.value.rstrip("\n") + token.value
    _put(where, CommentToken(text, have.start_mark, None))


def _split(token: Any) -> tuple[Any, Any]:
    """(the end-of-line comment, the full comment lines after it) of one
    ruamel comment token; either may be None."""
    if token is None or not isinstance(getattr(token, "value", None), str):
        return token, None
    text = token.value
    cut = text.find("\n") + 1 if not text.startswith("\n") else 0
    head, tail = text[:cut], text[cut:]
    inline = None
    if head.strip():
        inline = CommentToken(head, token.start_mark, None)
    if not tail.startswith("\n"):
        tail = "\n" + tail  # its own lines, below the value
    rest = CommentToken(tail, CommentMark(0), None) if tail.strip() else None
    return inline, rest


def _hoisted(node: Any, insert: Any) -> None:
    """Run `insert` (which adds a key at the end of map `node`) and move the
    comment lines that followed the old last key below the new one, so a
    section's closing comments stay where the operator put them."""
    if not isinstance(node, CommentedMap) or not len(node):
        insert()
        return
    old = _carrier(node, list(node)[-1])
    inline, rest = _split(_token(old))
    if rest is None:
        insert()
        return
    _put(old, inline)
    insert()
    _append(_carrier(node, list(node)[-1]), rest)


def _replace(node: Any, key: Any, value: Any) -> None:
    """Set node[key] = value, keeping the comments the old value carried
    (ruamel hangs a block's closing comments on its last line)."""
    value = _commented(value)
    if key not in node:
        _hoisted(node, lambda: node.__setitem__(key, value))
        return
    old = node[key]
    if isinstance(old, CommentedMap) and isinstance(value, dict) and value:
        for k in [k for k in old if k not in value]:
            del old[k]
        for k, v in value.items():
            _replace(old, k, v)
        return
    if isinstance(old, CommentedSeq) and isinstance(value, list) and value and len(old):
        where = _carrier(node, key)
        inline, rest = _split(_token(where))
        for i, entry in old.ca.items.items():
            if isinstance(i, int) and i < min(len(old) - 1, len(value)):
                value.ca.items[i] = entry
        last = len(old) - 1
        if inline is not None and last < len(value):
            value.ca.items[last] = [inline, None, None, None]
        value.ca.comment = old.ca.comment
        if old.fa.flow_style():
            value.fa.set_flow_style()
        node[key] = value
        if rest is not None:
            _append(_carrier(node, key), rest)
        return
    if not isinstance(old, CommentedMap | CommentedSeq):
        node[key] = value  # its end-of-line comment stays with the key
        return
    where = _carrier(node, key)
    inline, tail = _split(_token(where))
    if tail is not None:
        _put(where, inline)
    node[key] = value
    if tail is not None:
        _append(_carrier(node, key), tail)


_COMMENT = re.compile(r"(?:^|\s)(#.*)$")


def _comments(text: str) -> collections.Counter[str]:
    """Every comment's text (full-line and end-of-line), as a multiset."""
    out: collections.Counter[str] = collections.Counter()
    for line in text.splitlines():
        if m := _COMMENT.search(line):
            out[m.group(1).strip()] += 1
    return out


def _plain(data: Any) -> dict[str, Any]:
    out = yaml.safe_load(data) if isinstance(data, str) else data
    return {} if out is None else out


def _set_plain(data: dict[str, Any], parts: list[str], value: Any) -> None:
    node = data
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


@dataclass(frozen=True)
class Rendered:
    old_text: str
    new_text: str
    new_raw: bytes
    diff: str


def render(
    raw: bytes, changes: dict[str, list[str]], values: dict[str, Any]
) -> Rendered:
    """switchboard.yaml's bytes with `values` set at each key's parts
    (`changes`: key -> parts), comments and order kept. ProposalError when
    the file cannot be edited safely or the result is no change."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ProposalError(f"{FILE} is not UTF-8 text") from None
    bom = "﻿" if text.startswith("﻿") else ""
    body = text[len(bom) :]
    crlf = "\r\n" in body
    lf = body.replace("\r\n", "\n")
    if "\r" in lf:
        raise ProposalError(f"{FILE} mixes line endings; edit it by hand")
    try:
        before = _plain(lf)
    except yaml.YAMLError:
        raise ProposalError(f"{FILE} is not valid YAML") from None
    if not isinstance(before, dict):
        raise ProposalError(f"{FILE} is not a mapping")
    y = _yaml(lf)
    try:
        doc = y.load(lf)
    except RuamelError:
        raise ProposalError(f"{FILE} is not valid YAML") from None
    if doc is None:
        doc = CommentedMap()
    expected = _plain(yaml.safe_dump(before))  # the same types safe_load gives
    for key, parts in changes.items():
        node, value = doc, values[key]
        for i, part in enumerate(parts[:-1]):
            child = node.get(part)
            if child is None:
                # the missing blocks, built whole and added once
                for inner in reversed(parts[i + 1 :]):
                    value = {inner: value}
                node, value = node, value
                _replace(node, part, value)
                break
            if not isinstance(child, dict):
                where = ".".join(parts[: i + 1])
                raise ProposalError(f"{key}: {where} is not a mapping in {FILE}")
            node = child
        else:
            _replace(node, parts[-1], value)
        _set_plain(expected, parts, values[key])
    out = io.StringIO()
    y.dump(doc, out)
    new_lf = out.getvalue()
    try:
        after = _plain(new_lf)
    except yaml.YAMLError:
        after = None
    if after != expected:
        raise ProposalError(
            f"{FILE} would not read back as proposed (an unusual layout such "
            "as anchors); the operator edits it by hand"
        )
    if after == before:
        raise ProposalError(f"no change: {FILE} already says that")
    if lost := sorted((_comments(lf) - _comments(new_lf)).elements()):
        raise ProposalError(
            f"this change would drop a comment from {FILE} ({lost[0][:80]}); "
            "the operator edits it by hand"
        )
    diff = "".join(
        difflib.unified_diff(
            lf.splitlines(keepends=True),
            new_lf.splitlines(keepends=True),
            fromfile=FILE,
            tofile=f"{FILE} (proposed)",
        )
    ).rstrip("\n")
    new_text = bom + (new_lf.replace("\n", "\r\n") if crlf else new_lf)
    return Rendered(lf, new_lf, new_text.encode("utf-8"), diff)


def validate(config_dir: Path, new_text: str) -> None:
    """The whole config with this switchboard.yaml, through the daemon's own
    loader; ProposalError with its reason (never the input values)."""
    try:
        load_config(config_dir, settings_text=new_text)
    except ValidationError as exc:
        raise ProposalError(f"invalid: {config_error_text(exc)}") from None
    except Exception as exc:
        first = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
        raise ProposalError(f"invalid: {first}") from None


def _changes(changes: Any) -> tuple[dict[str, list[str]], dict[str, Any]]:
    if not isinstance(changes, dict):
        raise ProposalError("changes must be a map of dotted key -> new value")
    if not changes:
        raise ProposalError("changes is empty: name at least one key")
    if len(changes) > MAX_CHANGES:
        raise ProposalError(f"at most {MAX_CHANGES} keys in one proposal")
    parts: dict[str, list[str]] = {}
    values: dict[str, Any] = {}
    for key, value in changes.items():
        parts[key] = check_key(key)
        try:
            encoded = json.dumps(value)
        except (TypeError, ValueError):
            raise ProposalError(f"{key}: the value is not plain data") from None
        if len(encoded) > MAX_VALUE:
            raise ProposalError(f"{key}: the value is too long")
        values[key] = json.loads(encoded)
    keys = sorted(parts)
    for a, b in itertools.pairwise(keys):
        if b.startswith(f"{a}."):
            raise ProposalError(f"{a} and {b} overlap; set one of them")
    return parts, values


def _path(config_dir: Path | None) -> Path:
    if config_dir is None:
        raise ProposalError("the config directory is unknown; nothing to change")
    return config_dir / FILE


def _read(path: Path) -> bytes:
    if path.is_symlink():
        raise ProposalError(f"{FILE} is a symlink; a replace would break it")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ProposalError(f"cannot read {FILE}: {exc.strerror or exc}") from None


# --- the store ---------------------------------------------------------------


def get(core: "Core", proposal_id: str) -> Proposal:
    row = core.conn.execute(
        "SELECT * FROM config_proposals WHERE id = ?", (proposal_id,)
    ).fetchone()
    if row is None:
        raise Missing(f"no config proposal {proposal_id}")
    return Proposal.from_row(row)


def pending(core: "Core") -> list[Proposal]:
    rows = core.conn.execute(
        "SELECT * FROM config_proposals WHERE status = 'pending' ORDER BY rowid"
    )
    return [Proposal.from_row(r) for r in rows]


def _event_data(p: Proposal) -> dict[str, Any]:
    return {"keys": p.keys, "sensitive": list(p.sensitive)}


def propose(
    core: "Core",
    config_dir: Path | None,
    changes: Any,
    reason: str,
    *,
    by: str = "orchestrator",
) -> Proposal:
    """A `pending` proposal (see the module doc); writes nothing to the file."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON]
    parts, values = _changes(changes)
    path = _path(config_dir)
    raw = _read(path)
    got = render(raw, parts, values)
    if len(got.diff.splitlines()) > MAX_DIFF_LINES:
        raise ProposalError(
            f"the diff is over {MAX_DIFF_LINES} lines; propose a smaller change"
        )
    assert config_dir is not None
    validate(config_dir, got.new_text)
    base = sha256(raw)
    changes_json = json.dumps(values, sort_keys=True)
    for p in pending(core):
        same = json.dumps(p.changes, sort_keys=True) == changes_json
        if p.base_sha256 == base and same:
            raise ProposalError(
                f"already proposed as {p.id}; it is waiting for the operator"
            )
    proposal_id = new_id("cp")
    sensitive = sensitive_keys(list(values))
    with core.tx():
        core.conn.execute(
            "INSERT INTO config_proposals (id, changes_json, reason, diff,"
            " base_sha256, new_sha256, sensitive_json, status, proposed_by,"
            " created_at) VALUES (?,?,?,?,?,?,?,'pending',?,?)",
            (
                proposal_id,
                json.dumps(values),
                reason,
                got.diff,
                base,
                sha256(got.new_raw),
                json.dumps(list(sensitive)),
                by,
                core.now(),
            ),
        )
        core._event(
            SUBJECT, proposal_id, "config_proposal.proposed",
            keys=list(values), sensitive=list(sensitive), by=by,
            base_sha256=f"sha256:{base}",
        )  # fmt: skip
    return get(core, proposal_id)


def _close(
    core: "Core",
    proposal_id: str,
    status: str,
    *,
    by: str,
    via: str,
    backup: str | None = None,
) -> Proposal:
    """Compare-and-set pending -> `status`, with its event."""
    with core.tx():
        cur = core.conn.execute(
            "UPDATE config_proposals SET status = ?, decided_at = ?,"
            " decided_by = ?, via = ?, backup_path = ?"
            " WHERE id = ? AND status = 'pending'",
            (status, core.now(), by, via, backup, proposal_id),
        )
        p = get(core, proposal_id)
        if cur.rowcount != 1:
            raise AlreadyDecided(f"config proposal {proposal_id} is already {p.status}")
        extra: dict[str, Any] = {"backup": backup} if backup else {}
        core._event(
            SUBJECT, proposal_id, f"config_proposal.{status}",
            **_event_data(p), by=by, via=via, **extra,
        )  # fmt: skip
    return p


def _operator(by: str) -> None:
    if by == "orchestrator":
        raise ProposalError("only the operator applies or dismisses a config proposal")


def dismiss(core: "Core", proposal_id: str, *, by: str, via: str = "api") -> Proposal:
    _operator(by)
    get(core, proposal_id)
    return _close(core, proposal_id, "dismissed", by=by, via=via)


def _reserve(base: Path) -> Path:
    """An empty file under a name nobody has (O_EXCL)."""
    for n in range(1000):
        candidate = base if n == 0 else base.with_name(f"{base.name}.{n}")
        try:
            os.close(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            continue
        return candidate
    raise ProposalError(f"too many files named {base.name}*")


def _write(path: Path, old: bytes, new: bytes, backup_name: str) -> Path:
    """Back up `old`, then replace `path` with `new` atomically."""
    mode = stat.S_IMODE(path.stat().st_mode)
    gid = path.stat().st_gid
    backup = _reserve(path.with_name(backup_name))
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.monotonic_ns()}")
    try:
        backup.write_bytes(old)
        os.chmod(backup, mode)
        with open(tmp, "xb") as fh:
            fh.write(new)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        with contextlib.suppress(OSError):
            os.chown(tmp, -1, gid)
        os.replace(tmp, path)
    except OSError as exc:
        # a temp file left behind is the operator's to look at (never deleted)
        raise ProposalError(f"could not write {FILE}: {exc.strerror or exc}") from None
    with contextlib.suppress(OSError):
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return backup


def apply(
    core: "Core",
    proposal_id: str,
    *,
    config_dir: Path | None,
    by: str,
    via: str = "api",
) -> Proposal:
    """The operator's Apply (see the module doc). Returns the applied
    proposal; ProposalError (AlreadyDecided, StaleFile, Missing) when
    nothing was written."""
    _operator(by)
    p = get(core, proposal_id)
    if p.status != "pending":
        raise AlreadyDecided(f"config proposal {proposal_id} is already {p.status}")
    path = _path(config_dir)
    raw = _read(path)
    if sha256(raw) != p.base_sha256:
        with contextlib.suppress(AlreadyDecided):
            _close(core, proposal_id, "stale", by=by, via=via)
        raise StaleFile(f"not applied: {STALE}; ask for it again")
    parts, values = _changes(p.changes)
    got = render(raw, parts, values)
    assert config_dir is not None
    validate(config_dir, got.new_text)
    if sha256(got.new_raw) != p.new_sha256:
        raise ProposalError("the change would not write what was proposed; not applied")
    stamp = core.clock().strftime("%Y%m%dT%H%M%SZ")
    backup = _write(path, raw, got.new_raw, f"{FILE}.bak-{stamp}-proposal-{p.id}")
    return _close(core, proposal_id, "applied", by=by, via=via, backup=str(backup))

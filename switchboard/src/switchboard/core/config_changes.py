"""Config changes from chat: when the operator asks the orchestrator to
change Switchboard's settings, Core changes switchboard.yaml (the
orchestrator's `change_config`, only in a wake caused by the operator's own
message; a worker's text never gets here, orchestrator/policy.USER_WAKE_TOOLS).

`change`: `changes` maps a dotted key path of switchboard.yaml
(`connectors.claude`) to its new value. Core reads the file and its SHA-256,
applies the changes in memory with comments and key order kept (ruamel.yaml
round trip), and validates the WHOLE result with the daemon's own loader
(`config.load_config(settings_text=...)`). Refused, with the reason the
orchestrator reads:
- a key in DENIED (the floor: what the daemon executes or trusts, its state,
  worker isolation, who may reach it), a key above one, or a change whose
  changed leaves include one;
- an unknown key (every part must be a Settings field), a key of
  accounts.yaml or the repo list;
- an invalid value, an empty change, a no-op, a value or reason with an
  invisible or control character;
- a change that would add, drop or duplicate a comment, or would not read
  back exactly as intended.
Then the file is read again: a different SHA-256 refuses it ("the file
changed while the change was being made"; checked once more just before the
replace). The old file is copied to `switchboard.yaml.bak-<UTC stamp>-change-
<id>` (kept, never deleted) and the new bytes replace it atomically (temp
file in the same directory, fsync, os.replace, the old mode). One
`config_changes` row and one `config.changed` event record the keys, the
changed leaves, the security-flagged ones, the operator's message that asked,
the backup and both SHA-256s. One quiet notice (the attention gate's Unread
`config.changed`: a badge, no push) shows the full diff and the backup path,
security-flagged leaves first.

SENSITIVE is decided from the leaves that actually change (a whole parent
block flags exactly as its changed children would). The daemon reads
switchboard.yaml once, at startup, so a change takes effect on the next
daemon restart (RESTART_NOTE). accounts.yaml and the repo list are never
written here.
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
import stat
import time
import types
import typing
import unicodedata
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
SUBJECT = "config_change"
MAX_REASON = 500  # grants.MAX_REASON
MAX_CHANGES = 20
MAX_KEY = 200
MAX_VALUE = 8000  # characters of a value's JSON
MAX_DIFF_LINES = 600
STALE = "the file changed while the change was being made"
RESTART_NOTE = "Saved. Takes effect on the next daemon restart."
SECURITY_LINE = "This changes a security setting"
REFUSED_ROOTS = ("accounts", "repos")
# The floor: keys the orchestrator never changes, even when the operator asks.
# They name what the daemon executes or trusts (a binary, a credential, a hook,
# a plugin), the state it keeps, worker isolation, or who may reach it.
# Refused with the kind as the reason; a key above one of them (`delivery`,
# `egress`, `github_issues`, `mockups` whole) is refused too. The operator
# edits these by hand. Every path-typed Settings field must be here or on
# PATH_ALLOWED (tests/e2e/test_config_changes.py walks Settings).
DENIED: dict[str, str] = {
    # executables and CLI paths
    "claude_cli": "an executable or CLI path",
    "worker_cli": "an executable or CLI path",
    "codex_cli": "an executable or CLI path",
    "codex_worker_cli": "an executable or CLI path",
    "gh_cli": "an executable or CLI path",
    "delivery.check_worker_cli": "an executable or CLI path",
    "mockups.browser": "an executable or CLI path",  # the daemon runs it
    "crew.bin": "an executable or CLI path",  # 052: the crew CLI Core runs
    # 042: the code graph's MCP server and builder Core runs (spec 042 G2)
    "code_graph.server": "an executable or CLI path",
    "code_graph.builder": "an executable or CLI path",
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
    "crew.home": "the state, worktree or repo roots",  # 052: crew's store
    "crew.protocol_eval_sets": "the state, worktree or repo roots",  # 054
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
    # 088 T15 fix 1: the platform's crew.py: the python it runs under and the
    # repo it runs from (which program the daemon runs), where its keys and
    # gh login are read from, and who its rulings and loops sign as
    "crew_platform.python": "an executable or CLI path",
    "crew_platform.repo": "an executable or CLI path",
    "crew_platform.env_file": "a credential, token or config dir",
    "crew_platform.gh_config_dir": "a credential, token or config dir",
    "crew_platform.person": "the web login or binding",
    "crew_platform.email": "the web login or binding",
    # end 088 T15 fix 1
    # 012: which tools agents may call through Core's credentials, and the
    # dirs docs.search serves them: the operator's own edit only
    "tool_gateway": "the tool gateway's policy",
    # 091 Task 1 fix: the native lane whole: where a full-access native
    # session's skills, hooks and plugins load from, its model and who it asks
    # (a repo's task_mode and agent_setup_from are in the repo list, refused
    # with it: REFUSED_ROOTS)
    "native": "the native lane's setup",
    # end 091 Task 1 fix
}
# Path-typed Settings fields deliberately left changeable (reviewed; none yet).
PATH_ALLOWED: frozenset[str] = frozenset()
# Leaves a change may set that weaken or move a security boundary, or let more
# untrusted text or tools reach agents: the notice flags them first. A leaf
# matches an entry when it is the entry or sits under it.
SENSITIVE = (
    "yolo",
    "sandbox",
    "egress",
    "connectors",  # which connectors load, their reads and hosts
    # more untrusted text reaching agents
    "github_issues.comments_from",
    "github_issues.require_own_label",
    "github_issues.auto_start",
    "linear.require_own_label",
    "linear.auto_start",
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
# 031 Task 1: design B: the composed workflow switch and its intake (B-R32).
# Flagged, never denied (F19).
SENSITIVE = (*SENSITIVE, "compose")
# end 031 Task 1
# fullaccess: full-access mode (no sandbox, full network, the operator's
# environment) is a security boundary: flagged, never denied.
SENSITIVE = (*SENSITIVE, "full_access")
# end fullaccess
# skip permissions: nothing asked, nothing denied by Switchboard
SENSITIVE = (*SENSITIVE, "skip_permissions")
# end skip permissions
# fullaccess accounts: the fallback relaxes reviewer independence
SENSITIVE = (*SENSITIVE, "account_fallback")
# end fullaccess accounts
# 041: plans approved without the operator's tap: flagged, never denied
SENSITIVE = (*SENSITIVE, "auto_approve_plan")
# 052: turning crew off (or its timeout) changes which fleet rules hold
SENSITIVE = (*SENSITIVE, "crew")
# end 041
# 088 T15 fix 1: crew_platform runs full-access loops with the operator's
# crew keys (`enabled`, `loops` counts and accounts): flagged
SENSITIVE = (*SENSITIVE, "crew_platform")
# end 088 T15 fix 1
# 056 Task 3: the budget mode changes models and the spare-quota window
SENSITIVE = (*SENSITIVE, "budget_mode")
# end 056 Task 3
# 055 Task 5: the review conversation posts on GitHub as the operator's login
SENSITIVE = (*SENSITIVE, "review")
# end 055 Task 5
# CC8: the turn-end nudge decides how long an asking agent sits idle
SENSITIVE = (*SENSITIVE, "turn_end")


class ChangeError(ValueError):
    """A change refused; the message says why (the orchestrator reads it)."""


class StaleFile(ChangeError):
    pass


@dataclass(frozen=True)
class Change:
    id: str
    changes: dict[str, Any]
    reason: str
    diff: str
    changed: tuple[str, ...]
    sensitive: tuple[str, ...]
    base_sha256: str
    new_sha256: str
    message_id: str | None
    backup_path: str
    created_at: str

    @property
    def keys(self) -> list[str]:
        return list(self.changes)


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
    """The key's parts; ChangeError unless every part is a Settings field."""
    if not isinstance(key, str) or not key.strip():
        raise ChangeError("each key is a dotted path of switchboard.yaml")
    if len(key) > MAX_KEY:
        raise ChangeError(f"key {key[:40]!r}... is too long")
    parts = key.split(".")
    if any(not p for p in parts):
        raise ChangeError(f"key {key!r} has an empty part")
    if parts[0] in REFUSED_ROOTS:
        raise ChangeError(
            f"{key}: accounts.yaml and the repo list are never changed from "
            "chat; the operator edits them"
        )
    for denied, kind in DENIED.items():
        covers = denied.startswith(f"{key}.")
        if key == denied or key.startswith(f"{denied}.") or covers:
            what = f"{key} (covers {denied})" if covers else key
            raise ChangeError(
                f"{what}: {kind}, never changed from chat; the operator edits "
                f"{FILE} by hand"
            )
    model: type[BaseModel] | None = Settings
    for i, part in enumerate(parts):
        if model is None:
            whole = ".".join(parts[:i])
            raise ChangeError(f"{key}: {whole} is one value; set {whole} whole")
        fields = model.model_fields
        if part not in fields:
            where = ".".join(parts[:i]) or "switchboard.yaml"
            close = difflib.get_close_matches(part, list(fields), n=3)
            hint = f"; did you mean {', '.join(close)}?" if close else ""
            raise ChangeError(f"unknown key {key!r} (no {part!r} in {where}){hint}")
        model = _model_of(fields[part].annotation)
    return parts


def _under(leaf: str, entries: Any) -> str | None:
    return next((e for e in entries if leaf == e or leaf.startswith(f"{e}.")), None)


def sensitive_keys(leaves: Any) -> tuple[str, ...]:
    """The changed leaves SENSITIVE flags."""
    return tuple(leaf for leaf in leaves if _under(leaf, SENSITIVE) is not None)


_MISSING = object()


def changed_leaves(before: Any, after: Any, prefix: str = "") -> list[str]:
    """Dotted paths of the values that differ (a map is walked; a list or a
    single value is one leaf). A block added or removed whole lists its
    leaves."""
    empty = (None, _MISSING)
    a = before if isinstance(before, dict) else {} if before in empty else None
    b = after if isinstance(after, dict) else {} if after in empty else None
    if a is not None and b is not None and (a or b):
        out: list[str] = []
        for k in sorted(set(a) | set(b), key=str):
            key = f"{prefix}{k}."
            out += changed_leaves(a.get(k, _MISSING), b.get(k, _MISSING), key)
        return out
    return [] if before == after else [prefix.rstrip(".")]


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
    flow = isinstance(old, CommentedSeq) and old.fa.flow_style()
    if flow and isinstance(value, list):
        # a one-line [a, b]: its end-of-line comment hangs on the key's slot
        # (ruamel keeps a copy on the list too, which would print it twice)
        value.fa.set_flow_style()
        node[key] = value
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
    changed: tuple[str, ...]


def render(
    raw: bytes, changes: dict[str, list[str]], values: dict[str, Any]
) -> Rendered:
    """switchboard.yaml's bytes with `values` set at each key's parts
    (`changes`: key -> parts), comments and order kept. ChangeError when
    the file cannot be edited safely or the result is no change."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ChangeError(f"{FILE} is not UTF-8 text") from None
    bom = "﻿" if text.startswith("﻿") else ""
    body = text[len(bom) :]
    crlf = "\r\n" in body
    lf = body.replace("\r\n", "\n")
    if "\r" in lf:
        raise ChangeError(f"{FILE} mixes line endings; edit it by hand")
    try:
        before = _plain(lf)
    except yaml.YAMLError:
        raise ChangeError(f"{FILE} is not valid YAML") from None
    if not isinstance(before, dict):
        raise ChangeError(f"{FILE} is not a mapping")
    y = _yaml(lf)
    try:
        doc = y.load(lf)
    except RuamelError:
        raise ChangeError(f"{FILE} is not valid YAML") from None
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
                raise ChangeError(f"{key}: {where} is not a mapping in {FILE}")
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
        raise ChangeError(
            f"{FILE} would not read back as proposed (an unusual layout such "
            "as anchors); the operator edits it by hand"
        )
    if after == before:
        raise ChangeError(f"no change: {FILE} already says that")
    old_c, new_c = _comments(lf), _comments(new_lf)
    if old_c != new_c:
        odd = sorted(((old_c - new_c) + (new_c - old_c)).elements())
        raise ChangeError(
            f"this change would add, drop or repeat a comment in {FILE} "
            f"({odd[0][:80]}); the operator edits it by hand"
        )
    changed = tuple(changed_leaves(before, after))
    for leaf in changed:
        if (denied := _under(leaf, DENIED)) is not None:
            raise ChangeError(
                f"{leaf}: {DENIED[denied]}, never changed from chat; the "
                f"operator edits {FILE} by hand"
            )
    diff = "".join(
        difflib.unified_diff(
            lf.splitlines(keepends=True),
            new_lf.splitlines(keepends=True),
            fromfile=FILE,
            tofile=f"{FILE} (new)",
        )
    ).rstrip("\n")
    new_text = bom + (new_lf.replace("\n", "\r\n") if crlf else new_lf)
    return Rendered(lf, new_lf, new_text.encode("utf-8"), diff, changed)


def validate(config_dir: Path, new_text: str) -> None:
    """The whole config with this switchboard.yaml, through the daemon's own
    loader; ChangeError with its reason (never the input values)."""
    try:
        load_config(config_dir, settings_text=new_text)
    except ValidationError as exc:
        raise ChangeError(f"invalid: {config_error_text(exc)}") from None
    except Exception as exc:
        first = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
        raise ChangeError(f"invalid: {first}") from None


def _changes(changes: Any) -> tuple[dict[str, list[str]], dict[str, Any]]:
    if not isinstance(changes, dict):
        raise ChangeError("changes must be a map of dotted key -> new value")
    if not changes:
        raise ChangeError("changes is empty: name at least one key")
    if len(changes) > MAX_CHANGES:
        raise ChangeError(f"at most {MAX_CHANGES} keys in one change")
    parts: dict[str, list[str]] = {}
    values: dict[str, Any] = {}
    for key, value in changes.items():
        parts[key] = check_key(key)
        try:
            encoded = json.dumps(value)
        except (TypeError, ValueError):
            raise ChangeError(f"{key}: the value is not plain data") from None
        if len(encoded) > MAX_VALUE:
            raise ChangeError(f"{key}: the value is too long")
        if _invisible(value):
            raise ChangeError(
                f"{key}: the value has an invisible or control character"
            )
        values[key] = json.loads(encoded)
    keys = sorted(parts)
    for a, b in itertools.pairwise(keys):
        if b.startswith(f"{a}."):
            raise ChangeError(f"{a} and {b} overlap; set one of them")
    return parts, values


def _invisible(value: Any) -> bool:
    """Whether a string in `value` (keys too) carries a format or control
    character (a bidi override shows a path or domain other than its bytes)."""
    if isinstance(value, str):
        return any(unicodedata.category(c) in ("Cf", "Cc") for c in value)
    if isinstance(value, dict):
        return any(_invisible(k) or _invisible(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_invisible(v) for v in value)
    return False


def _path(config_dir: Path | None) -> Path:
    if config_dir is None:
        raise ChangeError("the config directory is unknown; nothing to change")
    return config_dir / FILE


def _read(path: Path) -> bytes:
    if path.is_symlink():
        raise ChangeError(f"{FILE} is a symlink; a replace would break it")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ChangeError(f"cannot read {FILE}: {exc.strerror or exc}") from None


# --- the write -----------------------------------------------------------------


def _reserve(base: Path) -> Path:
    """An empty file under a name nobody has (O_EXCL)."""
    for n in range(1000):
        candidate = base if n == 0 else base.with_name(f"{base.name}.{n}")
        try:
            os.close(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            continue
        return candidate
    raise ChangeError(f"too many files named {base.name}*")


def _write(path: Path, old: bytes, new: bytes, backup_name: str) -> Path:
    """Back up `old`, then replace `path` with `new` atomically; StaleFile
    when the file no longer holds `old` just before the replace."""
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
        if _read(path) != old:  # a hand edit since the first read
            tmp.unlink()
            raise StaleFile(f"not changed: {STALE}; nothing was written")
        os.replace(tmp, path)
    except OSError as exc:
        # a temp file left behind is the operator's to look at (never deleted)
        raise ChangeError(f"could not write {FILE}: {exc.strerror or exc}") from None
    with contextlib.suppress(OSError):
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return backup


def notice_text(c: Change) -> str:
    """The quiet notice: security-flagged leaves first, then the reason, the
    whole diff, the backup and when it takes effect."""
    lines = [f"Settings changed as you asked ({FILE}), by the orchestrator."]
    if c.sensitive:
        lines.append(f"⚠ {SECURITY_LINE}: {', '.join(c.sensitive)}.")
    lines.append(f"Reason: {c.reason or '(none given)'}")
    lines.append(c.diff)
    lines.append(f"Backup of the old file: {c.backup_path}")
    lines.append("It takes effect on the next daemon restart.")
    return "\n".join(lines)


def change(
    core: "Core",
    config_dir: Path | None,
    changes: Any,
    reason: Any,
    *,
    message_id: str | None,
    by: str = "orchestrator",
) -> Change:
    """Change switchboard.yaml now (see the module doc); ChangeError (with
    StaleFile) when nothing was written."""
    from switchboard import attention_store
    from switchboard.attention import Event

    text = " ".join(str(reason or "").split())
    if _invisible(text):
        raise ChangeError("the reason has an invisible or control character")
    reason = text[:MAX_REASON]
    parts, values = _changes(changes)
    path = _path(config_dir)
    raw = _read(path)
    got = render(raw, parts, values)
    if len(got.diff.splitlines()) > MAX_DIFF_LINES:
        raise ChangeError(
            f"the diff is over {MAX_DIFF_LINES} lines; change less at once"
        )
    assert config_dir is not None
    validate(config_dir, got.new_text)
    if _read(path) != raw:
        raise StaleFile(f"not changed: {STALE}; nothing was written")
    change_id = new_id("cc")
    stamp = core.clock().strftime("%Y%m%dT%H%M%SZ")
    backup = _write(path, raw, got.new_raw, f"{FILE}.bak-{stamp}-change-{change_id}")
    c = Change(
        id=change_id,
        changes=values,
        reason=reason,
        diff=got.diff,
        changed=got.changed,
        sensitive=sensitive_keys(got.changed),
        base_sha256=sha256(raw),
        new_sha256=sha256(got.new_raw),
        message_id=message_id,
        backup_path=str(backup),
        created_at=core.now(),
    )
    with core.tx():
        core.conn.execute(
            "INSERT INTO config_changes (id, changes_json, reason, diff,"
            " changed_json, sensitive_json, base_sha256, new_sha256, changed_by,"
            " message_id, backup_path, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                c.id, json.dumps(values), reason, c.diff, json.dumps(list(c.changed)),
                json.dumps(list(c.sensitive)), c.base_sha256, c.new_sha256, by,
                message_id, c.backup_path, c.created_at,
            ),
        )  # fmt: skip
        core._event(
            SUBJECT, c.id, "config.changed",
            keys=c.keys, changed=list(c.changed), sensitive=list(c.sensitive),
            by=by, asked_in=message_id, backup=c.backup_path,
            base_sha256=f"sha256:{c.base_sha256}",
            new_sha256=f"sha256:{c.new_sha256}",
        )  # fmt: skip
        notice = core._record_message_tx(
            "core_to_user", "web", notice_text(c), kind="notice"
        )
        attention_store.record_tx(
            core,
            Event("config.changed", f"config:{c.id}", None, core.clock()),
            message_id=notice,
        )
    return c

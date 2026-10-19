"""Every Telegram send passes the attention gate (Pair Task 3, spec §6.1).

Ways a send could go around the gate, written down before the code:
1. a new caller posts without an item (`post` taking `item` as optional, or
   with a default);
2. a new path writes the outbox, or calls the Bot API's `send_message`,
   somewhere other than the channel's one writer (`_enqueue`) and its one
   sender (`_send`);
3. a new function records an operator row (`core_to_user`) and posts it
   without recording an attention item in the same function, so the gate
   never sees it;
4. the guard itself goes blind: it finds no calls at all (a renamed
   attribute) and passes vacuously.
"""

import ast
import inspect
from dataclasses import dataclass
from pathlib import Path

from switchboard.channels.telegram import TelegramChannel

SRC = Path(__file__).resolve().parents[1] / "src" / "switchboard"
WRITERS = {"put_nowait", "put"}

# Where the outbox may be written or the Bot API's sendMessage called. The
# `:collapse` and `:edit` writes carry no new text: they edit a message the
# gate already let through (a card answered, a question marked answered).
ALLOWED = {
    "TelegramChannel._enqueue",
    "TelegramChannel._send",
    "TelegramChannel.post",
    "TelegramChannel._release",
    "TelegramChannel.listener:collapse",
    "TelegramChannel._edit:edit",
}

# Functions that record a `core_to_user` row in their producer's transaction
# and hand its id to `post_recorded` WITHOUT an attention item of their own
# (post_recorded then gates it as a taskless `core.notice`), or that write
# the web only. A NEW function that records an operator row must call
# record_tx/gate itself, or be listed here with the reason.
# Pair Task 4: empty. Every producer now records its own item in its own
# transaction: "PR opened" (`pr.ready`), plan ready (`plan_mode.ready`), the
# stack review (`review.ready`), the first stall (`stall.first`), Linear's
# notices (`core.notice`, `gate.linear_held`) and the digest
# (`improve.digest`). `post_recorded`'s fallback stays for a row recorded
# before this build (an upgrade's unsent row).
POSTED_BY_ID: set[str] = set()


@dataclass(frozen=True)
class Site:
    where: str
    node: ast.AST


def _functions(tree: ast.AST, rel: str):
    """(qualified name, function node) for every def, methods as Class.fn."""

    def walk(node: ast.AST, prefix: str):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                yield from walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                yield f"{prefix}{child.name}", child
                yield from walk(child, f"{prefix}{child.name}.")

    yield from walk(tree, "")


def _owned_calls(fn: ast.AST):
    """Calls inside `fn`, not inside a nested def (those are their own)."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _outgoing_kw(call: ast.Call) -> str:
    for arg in call.args:
        if isinstance(arg, ast.Call) and getattr(arg.func, "id", "") == "Outgoing":
            for kw in arg.keywords:
                if kw.arg == "collapse_of":
                    return ":collapse"
                if kw.arg == "edit_of":
                    return ":edit"
    return ""


def ast_calls(src: Path, attrs: set[str]) -> list[Site]:
    """Writes to `X._outbox` and calls of `X._enqueue` / `X.send_message`."""
    found: list[Site] = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for name, fn in _functions(tree, ""):
            for call in _owned_calls(fn):
                f = call.func
                if not isinstance(f, ast.Attribute):
                    continue
                hit = f.attr in attrs and f.attr != "_outbox"
                if (
                    "_outbox" in attrs
                    and f.attr in WRITERS
                    and isinstance(f.value, ast.Attribute)
                    and f.value.attr == "_outbox"
                ):
                    hit = True
                if hit:
                    found.append(Site(f"{name}{_outgoing_kw(call)}", call))
    return found


def ast_functions_calling(src: Path, attr: str, first_arg: str) -> list[Site]:
    found: list[Site] = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        tree = ast.parse(path.read_text())
        for name, fn in _functions(tree, ""):
            for call in _owned_calls(fn):
                f = call.func
                if (
                    isinstance(f, ast.Attribute)
                    and f.attr == attr
                    and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and call.args[0].value == first_arg
                ):
                    found.append(Site(f"{rel}:{name}", fn))
                    break
    return found


def calls_any(fn: ast.AST, names: set[str]) -> bool:
    for call in _owned_calls(fn):
        f = call.func
        name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
        if name in names:
            return True
    return False


def test_post_requires_an_item():
    sig = inspect.signature(TelegramChannel.post)
    item = sig.parameters["item"]
    assert item.kind is inspect.Parameter.KEYWORD_ONLY
    assert item.default is inspect.Parameter.empty


def test_no_notify_path_bypasses_the_gate():
    calls = ast_calls(SRC, attrs={"_outbox", "_enqueue", "send_message"})
    wheres = {c.where for c in calls}
    # failure mode 4: the guard sees the real writer and sender
    assert {"TelegramChannel._enqueue", "TelegramChannel._send"} <= wheres
    assert wheres <= ALLOWED, wheres - ALLOWED


def test_every_operator_row_is_gated_where_it_is_recorded():
    fns = ast_functions_calling(SRC, "_record_message_tx", first_arg="core_to_user")
    wheres = {f.where for f in fns}
    # failure mode 4: the channel's and the PR watcher's own writers are seen
    assert "prwatch/notices.py:notify_once_tx" in wheres
    assert any(w.startswith("channels/telegram.py:") for w in wheres), wheres
    ungated = {
        f.where
        for f in fns
        if f.where not in POSTED_BY_ID and not calls_any(f.node, {"record_tx", "gate"})
    }
    assert not ungated, ungated
    # the exceptions list holds no stale names
    assert wheres >= POSTED_BY_ID, POSTED_BY_ID - wheres

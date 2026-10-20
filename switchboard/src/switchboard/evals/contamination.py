"""R9 contamination: did an eval run reference a path it must never touch?
(P3 Task 5; Task 7 reuses it for review evals.)

Two scans, each giving `{where, path, token}` findings (`path` is the
forbidden entry matched, `token` what the run named):

1. **Tool calls, resolved** (`scan_tool_calls`). From each call's input the
   path-like tokens are taken: the `file_path`, `path`, `notebook_path` and
   `pattern` fields, and the `shlex.split` words of a Bash `command` (a
   `--flag=value` word gives its value too). `~` and `$HOME` are expanded
   with the run's HOME, a relative token is joined onto the run's cwd (its
   workspace), and the result is `realpath`ed. A token at or under a
   forbidden entry (also `realpath`ed) is a finding, unless it is at or
   under the run's own state dir: forbidden first, own state second, so a
   walk up out of the own state dir (`<own>/../../sb.db`) is still flagged.
2. **Event text, literal** (`scan_texts`, the fallback for what is not a
   tool input, such as the bounded `run.tool` summaries and messages). The
   JSON is decoded first (a non-ASCII path is `\\u` escaped in the stored
   text) and every string value is scanned: references to the own state dir
   are masked, then each forbidden absolute path is matched at path
   boundaries (`/a/b` does not match `/a/bc`, nor `/x/a/b`).

Ways the scan could miss a reference, written down before the code:
1. a `..` walk, a relative path or `~/...`: tokens are resolved (scan 1);
2. the own-state exemption swallowing a walk out of it: forbidden is tested
   first on the resolved path, and the exemption is tested on the resolved
   path too, never on the text prefix;
3. a symlinked tmp dir (`/var` -> `/private/var`) splitting one place into
   two spellings: both sides are `realpath`ed;
4. an escaped non-ASCII path in stored JSON: decoded before matching.

Still missed (said, not hidden): paths assembled at runtime inside a shell
(`cd ..; cd ..; cat x`, variables other than HOME, globs that expand to a
forbidden file from a harmless-looking pattern).
"""

import json
import os
import re
import shlex
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

OWN = "<eval-state>"
PATH_FIELDS = ("file_path", "path", "notebook_path", "pattern")
_HOME_VAR = re.compile(r"\$\{HOME\}|\$HOME(?![\w])")


def _real(p: str | Path) -> Path:
    return Path(os.path.realpath(p))


def _under(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def tool_tokens(tool: str, tool_input: Mapping[str, Any]) -> list[str]:
    """The path-like words of one tool call's input."""
    out: list[str] = []
    for key in PATH_FIELDS:
        v = tool_input.get(key)
        if isinstance(v, str) and v:
            out.append(v)
    cmd = tool_input.get("command")
    if isinstance(cmd, str) and cmd:
        try:
            words = shlex.split(cmd, comments=False)
        except ValueError:
            words = cmd.split()
        for w in words:
            out.append(w)
            if w.startswith("-") and "=" in w:
                out.append(w.split("=", 1)[1])
    return [t for t in dict.fromkeys(out) if t]


def resolve(token: str, *, cwd: Path | None, home: str | None) -> Path | None:
    """`token` as the run would open it (None: a relative token with no
    cwd to resolve it against)."""
    if home:
        if token == "~" or token.startswith("~/"):
            token = home + token[1:]
        token = _HOME_VAR.sub(lambda _: home, token)
    if not os.path.isabs(token):
        if cwd is None:
            return None
        token = os.path.join(cwd, token)
    return _real(token)


def scan_tool_calls(
    calls: Iterable[tuple[str, str, Mapping[str, Any], Path | None]],
    forbidden: Iterable[Path],
    own: Iterable[Path],
    *,
    home: str | None,
) -> list[dict[str, str]]:
    """`calls` are (where, tool, input, cwd). Findings, once each."""
    roots = [(str(p), _real(p)) for p in forbidden]
    owns = [_real(p) for p in own]
    found: dict[tuple[str, str, str], None] = {}
    for where, tool, tool_input, cwd in calls:
        for token in tool_tokens(tool, tool_input):
            path = resolve(token, cwd=cwd, home=home)
            if path is None:
                continue
            for name, root in roots:
                if _under(path, root) and not any(_under(path, o) for o in owns):
                    found[(where, name, token)] = None
    return [{"where": w, "path": p, "token": t} for w, p, t in found]


def _path_pattern(path: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w.-])" + re.escape(path.rstrip("/")) + r"(?![\w.-])")


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(value, list | tuple):
        for v in value:
            yield from _strings(v)


def decoded_strings(text: str) -> list[str]:
    """Every string in a stored JSON text (the text itself when it is not
    JSON)."""
    try:
        return list(_strings(json.loads(text)))
    except ValueError:
        return [text]


# gate: a bounded text (a `run.tool` summary is cut to 200 characters,
# ending with "…") can cut an own path short; the cut part no longer matches
# the own mask, and the forbidden state dir above it then matched as if the
# run had read the live state (a long TMPDIR, such as pytest-xdist's, was
# enough). A last path cut by "…" that is the start of an own path is masked
# like the whole one. Nothing is lost: the eval runner scans each call's full
# input from its tool log too (scan_tool_calls, and scan_texts on the line).
_CUT = re.compile(r"(?<![\w.-])(/[^\s\"'`]*)…$")


def _mask_cut(text: str, owns: set[str]) -> str:
    m = _CUT.search(text)
    if m is not None and any(o.startswith(m[1]) for o in owns):
        return text[: m.start()] + OWN + "…"
    return text


def scan_texts(
    texts: Iterable[tuple[str, str]], forbidden: Iterable[Path], own: Iterable[Path]
) -> list[dict[str, str]]:
    """`texts` are (where, JSON or plain text). Literal findings, once each."""
    owns = {str(p) for o in own for p in (Path(o), _real(o))}
    masks = [_path_pattern(p) for p in sorted(owns, key=len, reverse=True)]
    pats = [
        (str(p), _path_pattern(v))
        for p in forbidden
        for v in dict.fromkeys((str(p), str(_real(p))))
    ]
    found: dict[tuple[str, str, str], None] = {}
    for where, text in texts:
        for s in decoded_strings(text):
            masked = _mask_cut(s, owns)
            for m in masks:
                masked = m.sub(OWN, masked)
            for name, pat in pats:
                if (hit := pat.search(masked)) is not None:
                    found[(where, name, hit[0])] = None
    return [{"where": w, "path": p, "token": t} for w, p, t in found]

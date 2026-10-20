"""Read what an agent left under .switchboard/out/<step_id>/: untrusted.

The worker owns every byte and every inode under .switchboard/, so the path
is walked one component at a time with O_NOFOLLOW directory fds (a symlink
anywhere is refused, never followed), the file must be a regular file with a
single link, it is opened O_NONBLOCK (a FIFO cannot block the daemon) and read
up to its cap + 1. The bytes read here are the record: nothing reads the file
again."""

import contextlib
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from switchboard.core.worktrees import SWITCHBOARD_DIR
from switchboard.workflow import schemas

JSON_CAP = 256 * 1024
MD_CAP = 200 * 1024
MAX_DEPTH = 32
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class OutputMissing(Exception):
    pass


class OutputRejected(Exception):
    pass


# mockups Task 2: `read_under` says which refusal was the size cap.
class OutputTooLarge(OutputRejected):
    pass


# end mockups Task 2


def out_dir_rel(step_id: str) -> str:
    return f"{SWITCHBOARD_DIR}/out/{step_id}"


def _one_name(step_id: str) -> None:
    if step_id in ("", ".", "..") or "/" in step_id or "\0" in step_id:
        raise ValueError(f"step id {step_id[:40]!r} is not a single file name")


def ensure_out_dir(workspace: Path, step_id: str) -> Path:
    """Create .switchboard/out/<step_id>/ (Core does, before the run starts).

    Plan review (unattended): the same no-follow and ownership rules as
    worktrees.private_tmp/_ensure_excluded, with directory fds: a path-based
    mkdir would follow a `.switchboard` symlink planted a moment earlier and
    create `out/` wherever it points. Every level is mkdir'd and opened
    relative to its parent's fd with O_NOFOLLOW; the step's own directory must
    belong to the daemon (Core is the only creator of `<step_id>/`)."""
    _one_name(step_id)
    fds = [os.open(workspace, _DIR_FLAGS)]
    try:
        for part in (SWITCHBOARD_DIR, "out", step_id):
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o775, dir_fd=fds[-1])
            try:
                fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
            except OSError as exc:
                raise OSError(
                    f"{workspace}/{out_dir_rel(step_id)}: {part} is not a plain"
                    " directory; refusing to use it"
                ) from exc
        if os.fstat(fds[-1]).st_uid != os.getuid():
            raise OSError(
                f"{workspace}/{out_dir_rel(step_id)} is not ours; refusing to use it"
            )
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return workspace / out_dir_rel(step_id)


def read_output_file(
    workspace: Path, step_id: str, name: str, cap: int
) -> tuple[bytes, str]:
    """The bytes of `.switchboard/out/<step_id>/<name>` and their sha256 hex."""
    _one_name(step_id)
    return read_under(workspace, (SWITCHBOARD_DIR, "out", step_id), name, cap)


# mockups Task 2: the walk, shared with core/mockups.py.
def read_under(
    workspace: Path, parts: tuple[str, ...], name: str, cap: int
) -> tuple[bytes, str]:
    """The bytes of `<workspace>/<parts...>/<name>` and their sha256 hex,
    walked one directory fd at a time with O_NOFOLLOW (module docstring).
    OutputMissing when a level or the file is absent; OutputRejected (or
    OutputTooLarge past `cap`) for anything else."""
    for part in parts:
        _one_name(part)
    _one_name(name)
    rel = "/".join(parts)
    fds: list[int] = []
    try:
        try:
            fds.append(os.open(workspace, _DIR_FLAGS))
        except OSError as exc:
            raise OutputRejected("the workspace is not a plain directory") from exc
        for part in parts:
            try:
                fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
            except FileNotFoundError as exc:
                raise OutputMissing(f"{rel}/{name} does not exist") from exc
            except OSError as exc:
                raise OutputRejected(
                    f"{part} is not a plain directory (symlink or other file)"
                ) from exc
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=fds[-1])
        except FileNotFoundError as exc:
            raise OutputMissing(f"{rel}/{name} does not exist") from exc
        except OSError as exc:
            raise OutputRejected(f"{name} is not a regular file (symlink?)") from exc
        fds.append(fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OutputRejected(f"{name} is not a regular file")
        if st.st_nlink != 1:
            raise OutputRejected(f"{name} is a hard link; write a new file instead")
        os.set_blocking(fd, True)
        chunks, size = [], 0
        while size <= cap and (chunk := os.read(fd, min(65536, cap + 1 - size))):
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
        if len(data) > cap:
            raise OutputTooLarge(f"{name} is larger than {cap} bytes")
        return data, hashlib.sha256(data).hexdigest()
    finally:
        for fd in reversed(fds):
            os.close(fd)


# end mockups Task 2


def _depth(value: Any, limit: int) -> None:
    """Containers nested deeper than `limit` (iterative: no recursion)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if not isinstance(item, dict | list):
            continue
        if depth > limit:
            raise OutputRejected(f"JSON is nested deeper than {limit} levels")
        children = item.values() if isinstance(item, dict) else item
        stack.extend((v, depth + 1) for v in children)


def _scan_depth(text: str, limit: int) -> None:
    """Refuse deep input before json's C scanner recurses into it.

    Brackets inside strings (with their escapes) are not nesting."""
    depth = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > limit:
                raise OutputRejected(f"JSON is nested deeper than {limit} levels")
        elif ch in "]}":
            depth -= 1


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise OutputRejected("JSON object has a duplicate key")
    return dict(pairs)


def _no_constants(name: str) -> Any:
    raise OutputRejected(f"JSON contains {name}")


MAX_INT_DIGITS = 20  # M4 security review: no output needs more


def _small_int(literal: str) -> int:
    if len(literal.lstrip("-")) > MAX_INT_DIGITS:
        raise OutputRejected(f"JSON has an integer longer than {MAX_INT_DIGITS} digits")
    return int(literal)


def parse_json(data: bytes) -> Any:
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise OutputRejected("file is not UTF-8") from exc
    _scan_depth(text, MAX_DEPTH)
    try:
        value = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constants,
            parse_int=_small_int,  # M4 security review
        )
    except json.JSONDecodeError as exc:
        raise OutputRejected(f"not valid JSON: {exc.msg} at line {exc.lineno}") from exc
    except RecursionError as exc:  # belt and braces: the scan should prevent it
        raise OutputRejected(f"JSON is nested deeper than {MAX_DEPTH} levels") from exc
    # M4 security review: json raises ValueError for an integer past Python's
    # digit limit (parse_int refuses those first; this is the backstop).
    except ValueError as exc:
        raise OutputRejected("JSON has an integer or number it cannot read") from exc
    _depth(value, MAX_DEPTH)
    # A lone surrogate (\ud800) is valid JSON but no UTF-8: refused here,
    # before anything tries to store or send it.
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise OutputRejected("JSON has a lone surrogate (not encodable text)") from exc
    return value


@dataclass(frozen=True)
class Read:
    ok: bool
    kind: str
    schema: str
    body: dict[str, Any] | None
    text: str | None
    sha256: str
    problems: tuple[str, ...]


def _loc(parts: tuple[Any, ...]) -> str:
    # Keys can be worker-written (an extra key): keep each short.
    return ".".join(str(p)[:60] for p in parts) or "(top)"


def _errors(exc: ValidationError) -> list[str]:
    return [f"{_loc(e['loc'])}: {e['msg']}"[:300] for e in exc.errors()[:10]]


def read_step_output(kind: str, workspace: Path, step_id: str) -> Read:
    """Read and validate one step's output. Never raises for anything the
    worker controls: every problem is a short line in `problems`."""
    schema_id = schemas.SCHEMA_IDS[kind]
    names = schemas.FILES[kind]
    blobs: list[bytes] = []
    problems: list[str] = []
    body: dict[str, Any] | None = None
    text: str | None = None
    try:
        raw, _ = read_output_file(workspace, step_id, names[0], JSON_CAP)
        blobs.append(raw)
        value = parse_json(raw)
        if not isinstance(value, dict):
            raise OutputRejected(f"{names[0]} must be a JSON object")
        # M4b Task 6: a stack verdict takes the same Harness label mapping.
        if kind in ("verdict", "stack_verdict"):  # end M4b Task 6
            value, label_problems = schemas.normalise_verdict_label(value)
            problems += label_problems
        model = schemas.SCHEMAS[kind].model_validate(value)
        body = model.model_dump(by_alias=True)
        if body["step_id"] != step_id:
            problems.append(
                f"step_id is {body['step_id'][:40]!r}: this file belongs to another"
                f" step; write {out_dir_rel(step_id)}/{names[0]} with step_id"
                f" {step_id!r}"
            )
        if kind == "plan":
            md, _ = read_output_file(workspace, step_id, names[1], MD_CAP)
            blobs.append(md)
            try:
                text = md.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                problems.append("plan.md is not UTF-8")
            if text is not None and not text.strip():
                problems.append("plan.md is empty")
    except (OutputMissing, OutputRejected) as exc:
        problems.append(str(exc))
    except ValidationError as exc:
        problems += _errors(exc)
    digest = hashlib.sha256(b"\0".join(blobs)).hexdigest() if blobs else "0" * 64
    return Read(not problems, kind, schema_id, body, text, digest, tuple(problems))

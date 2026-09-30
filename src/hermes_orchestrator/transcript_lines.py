"""Bounded-memory readers for Claude Code JSONL transcripts (INFRA-612).

A lead transcript reaches 30-120 MB and a session keeps up to ~1,000
subagent transcripts beside it. Reading one whole -- ``read_text``,
``read()``, ``readlines()``, ``splitlines()`` over the full text, or a
list of every line -- cost the ``child-stop`` hook 4-5 GB RSS per
invocation, and concurrent stops exhausted a 24 GB host.

Everything here holds at most one physical line (``iter_lines``) or a
bounded tail (``tail_lines``) in memory, whatever the file's size.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

TAIL_BLOCK_BYTES = 64 * 1024


def iter_lines(path: Path | str, needles: tuple[bytes, ...] = ()) -> Iterator[str]:
    """Stream ``path`` one line at a time, decoded ``errors="replace"``.

    The file is opened EAGERLY, before this returns: a missing path
    raises ``FileNotFoundError`` and an unreadable one any other
    ``OSError`` at call time, exactly like ``Path.read_text``. A read
    error part way through raises from the iteration itself.

    Each physical (``\\n``-terminated) line is split with
    ``str.splitlines`` before it is yielded, so the lines produced are
    exactly the non-empty ones ``path.read_text(errors="replace")
    .splitlines()`` produced -- a drop-in for that idiom -- except that
    a blank line is never yielded (every caller skips those anyway).

    With ``needles`` given, a physical line containing none of them
    (tested on the raw bytes, before any decoding) is skipped outright.
    A needle must be ASCII: the bytes test then agrees exactly with the
    same substring test on the decoded text.
    """

    handle = open(path, "rb")  # noqa: SIM115 -- closed by _stream
    return _stream(handle, needles)


def _stream(handle: BinaryIO, needles: tuple[bytes, ...]) -> Iterator[str]:
    with handle:
        for raw in handle:
            if needles and not any(needle in raw for needle in needles):
                continue
            yield from raw.decode("utf-8", errors="replace").splitlines()


def tail_lines(
    path: Path | str, count: int, *, block_bytes: int = TAIL_BLOCK_BYTES
) -> list[str]:
    """The last ``count`` non-blank lines of ``path``, in file order.

    Reads backwards from the end in ``block_bytes`` blocks and stops as
    soon as ``count`` complete lines are in hand, so the cost is the
    size of those lines, never the size of the file. Raises like
    :func:`iter_lines` for a missing or unreadable path.
    """

    if count <= 0:
        return []
    chunks: list[bytes] = []
    newlines = 0
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        while position > 0:
            step = min(block_bytes, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step)
            chunks.append(chunk)
            newlines += chunk.count(b"\n")
            if newlines <= count:
                continue
            # Every line after the first newline is complete; stop once
            # enough of them are non-blank.
            complete = b"".join(reversed(chunks)).split(b"\n")[1:]
            if sum(1 for line in complete if line.strip()) >= count:
                break
    buffer = b"".join(reversed(chunks))
    lines = [
        line
        for line in buffer.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    return lines[-count:]


class GuardedLines:
    """Iterate a line stream, turning a read error part way through into
    a clean end of iteration with :attr:`failed` set.

    Lets a caller that used to ``read_text()`` first and treat any
    ``OSError`` as "unreadable" keep that contract while streaming:
    after the loop, a non-``None`` :attr:`failed` means the file could
    not be read through and any partial result must be discarded.
    """

    def __init__(self, lines: Iterator[str]) -> None:
        self._lines = lines
        self.failed: OSError | None = None

    def __iter__(self) -> Iterator[str]:
        try:
            yield from self._lines
        except OSError as error:
            self.failed = error

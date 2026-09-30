"""INFRA-606: the helper-agent definitions have one source, in this repo.

The Builder's helper definitions (``implementer-*``, ``critic-opus``,
``inspector-haiku``, ``planner-fable``) used to exist only as files hand
copied into each seat's ``<config_dir>/agents/``; a rule change had to be
pasted into every seat. They now live in ``prompts/agents/`` beside the
role prompts, ship inside the activated runtime like every other prompt
asset (:func:`source_dir` resolves them exactly as
``runtime.resolve_prompt_file`` resolves a role prompt), and are written
into a seat by the same installer that writes its ``settings.json``
(``hook_install.HookInstaller``), so ``hooks-install`` and the seat-store
seed both carry them.

Overwrite policy -- the installer's own: what Harness wrote is repaired,
what someone else wrote is preserved and reported. A sidecar manifest,
``<config_dir>/agents/.harness-agents.json``, records the sha256 of each
file this installer last wrote. Per definition:

* absent -> written (``installed``);
* byte-identical to the source -> left alone; recorded if the manifest
  did not already name that digest (``adopted`` -- this is how the
  hand-copied seat files of 2026-09-29 become Harness-owned);
* still exactly what Harness last wrote (the manifest's digest), or an
  earlier Harness-authored text listed in :data:`PRIOR_DIGESTS` (a
  copy that has no manifest) -> replaced by the new
  source (``updated``);
* anything else -> a hand edit or a foreign file: never overwritten,
  reported as ``drifted`` with its path. The operator reconciles it (or
  deletes it so the next install writes the source).

Every write is atomic (same-directory temporary file, fsync, rename), so
an interrupted install leaves each file either old or new. Definitions no
longer in the source are not removed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

#: The directory, under ``prompts/``, holding one ``<name>.md`` per helper.
AGENT_PROMPTS_DIR = "agents"
#: The sidecar recording what this installer last wrote into a seat.
MANIFEST_NAME = ".harness-agents.json"

#: sha256 of each definition's earlier Harness-authored text, per name: a
#: seat file with one of these digests and no manifest is a Harness copy,
#: so it is updated to the source rather than reported as drift. Empty
#: now: the 2026-09-29 hand copies on the seats are byte-identical to the
#: source, so install adopts them. Add the outgoing digest here whenever
#: a definition changes and some seat may still hold it without a
#: manifest.
PRIOR_DIGESTS: dict[str, frozenset[str]] = {}


@dataclass(frozen=True, slots=True)
class AgentInstallReport:
    """What one seat's ``agents/`` directory needed."""

    path: str
    installed: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    adopted: tuple[str, ...] = ()
    drifted: tuple[str, ...] = ()
    #: Set when the install itself failed (an ``OSError``); nothing else
    #: in the report is then meaningful.
    error: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.installed or self.updated or self.adopted)

    def problems(self) -> tuple[tuple[str, str], ...]:
        """``(line, content key)`` per drifted file (key: its current
        sha256) and for an install error -- what a caller prints."""

        found: list[tuple[str, str]] = []
        if self.error is not None:
            found.append(
                (
                    f"could not install helper definitions into {self.path}: "
                    f"{self.error}",
                    "error",
                )
            )
        for name in self.drifted:
            target = Path(self.path) / f"{name}.md"
            try:
                key = _digest(target.read_bytes())
            except OSError:
                key = "unreadable"
            found.append(
                (
                    f"{target} differs from the Harness source and is not a "
                    "copy Harness wrote; left as is. Reconcile it with the "
                    "source, or delete it and re-run hooks-install.",
                    key,
                )
            )
        return tuple(found)

    def drift_lines(self) -> tuple[str, ...]:
        return tuple(line for line, _key in self.problems())

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "installed": list(self.installed),
            "updated": list(self.updated),
            "adopted": list(self.adopted),
            "drifted": list(self.drifted),
            **({"error": self.error} if self.error is not None else {}),
        }


def source_dir(*, repo_root: Path, state_dir: Path) -> Path:
    """``prompts/agents`` of the ACTIVATED runtime (the checkout before any
    activation), resolved by the one prompt-asset resolver."""

    from hermes_orchestrator.runtime import resolve_prompt_file

    return resolve_prompt_file(
        AGENT_PROMPTS_DIR, repo_root=repo_root, state_dir=state_dir
    )


def source_definitions(directory: Path) -> dict[str, bytes]:
    """``{name: bytes}`` for every ``<name>.md`` in ``directory``; empty
    when the directory does not exist (a runtime that predates it)."""

    if not directory.is_dir():
        return {}
    return {
        path.stem: path.read_bytes()
        for path in sorted(directory.glob("*.md"))
        if path.is_file()
    }


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _read_manifest(path: Path) -> dict[str, str]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        str(name): str(digest)
        for name, digest in loaded.items()
        if isinstance(digest, str)
    }


def _write_atomic(path: Path, content: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    directory = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def install_agent_definitions(
    config_dir: Path,
    source: Path,
    *,
    prior_digests: dict[str, frozenset[str]] | None = None,
) -> AgentInstallReport | None:
    """Write ``source``'s definitions into ``config_dir/agents`` under the
    policy in the module docstring. ``None`` when ``source`` holds none
    (nothing to install, nothing touched). Idempotent: a second run over
    an unchanged seat writes nothing."""

    known = PRIOR_DIGESTS if prior_digests is None else prior_digests
    definitions = source_definitions(source)
    target_dir = config_dir / AGENT_PROMPTS_DIR
    if not definitions:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = target_dir / MANIFEST_NAME
    manifest = _read_manifest(manifest_path)
    recorded = dict(manifest)
    installed: list[str] = []
    updated: list[str] = []
    adopted: list[str] = []
    drifted: list[str] = []
    for name, content in definitions.items():
        target = target_dir / f"{name}.md"
        wanted = _digest(content)
        if not target.exists():
            _write_atomic(target, content)
            recorded[name] = wanted
            installed.append(name)
            continue
        current = _digest(target.read_bytes())
        if current == wanted:
            if recorded.get(name) != wanted:
                recorded[name] = wanted
                adopted.append(name)
            continue
        if recorded.get(name) == current or current in known.get(name, ()):
            _write_atomic(target, content)
            recorded[name] = wanted
            updated.append(name)
            continue
        drifted.append(name)
    if recorded != manifest:
        _write_atomic(
            manifest_path,
            (json.dumps(recorded, indent=2, sort_keys=True) + "\n").encode(),
        )
    return AgentInstallReport(
        path=str(target_dir),
        installed=tuple(installed),
        updated=tuple(updated),
        adopted=tuple(adopted),
        drifted=tuple(drifted),
    )

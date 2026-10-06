"""LangGraph dependency rules (M5 spec §6). Importing this module imports no
LangGraph code; `require_langgraph()` does, lazily, after forcing tracing off
and the strict msgpack mode on."""

from __future__ import annotations

import importlib
import importlib.metadata as md
import os
import warnings  # M5 final fix B
from collections.abc import MutableMapping

from packaging.utils import canonicalize_name
from packaging.version import Version

PINS: dict[str, str] = {
    "langgraph": "1.0.10",
    "langgraph-checkpoint": "4.0.1",
    "langgraph-checkpoint-sqlite": "3.0.3",
    "langchain-core": "1.6.7",
}
DIRECT = tuple(PINS)
FLOORS: dict[str, str] = {"langchain-core": "1.2.5"}  # CVE-2025-68664
FORBIDDEN_DISTS = (
    "langgraph-api",
    "langgraph-cli",
    "langgraph-storage",
    "langgraph-runtime-inmem",
)
FORBIDDEN_PREFIXES = ("langgraph-runtime",)
LICENCE_ALLOW = frozenset(
    {
        "MIT",
        "MIT License",
        "BSD",
        "BSD License",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "Apache-2.0",
        "Apache Software License",
        "Apache License 2.0",
        "ISC",
        "PSF-2.0",
        "Python Software Foundation License",
        "MPL-2.0",
        "Mozilla Public License 2.0 (MPL 2.0)",
        # existing packages whose metadata names its licence otherwise:
        # one line each, with the package
        "MIT-0",  # cffi 2.1.1 (cryptography's dependency): MIT No Attribution
        # orjson 3.12.0 (langsmith's and langgraph-sdk's dependency)
        "MPL-2.0 AND (Apache-2.0 OR MIT)",
        # sqlite-vec 0.1.9 (langgraph-checkpoint-sqlite's dependency), dual MIT
        # or Apache-2.0, written in its free-text License field
        "MIT License, Apache License, Version 2.0",
    }
)
_CLASSIFIER_SPDX = {"MIT License": "MIT"}
# langsmith 0.14.4 reads <NS>_TRACING_V2 before <NS>_TRACING, LANGSMITH_ before
# LANGCHAIN_ (utils.get_env_var, lru-cached: force before the first import);
# langchain-core 1.6.7 refuses to run any traced call when LANGCHAIN_TRACING or
# LANGCHAIN_HANDLER is on without V2.
TRACING_VARS = (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_HANDLER",
)
KEY_VARS = (
    "LANGSMITH_API_KEY",
    "LANGCHAIN_API_KEY",
    "LANGSMITH_ENDPOINT",
    "LANGCHAIN_ENDPOINT",
)
MODULES = (
    "langgraph.graph",
    "langgraph.types",
    "langgraph.errors",
    "langgraph.checkpoint.serde.jsonplus",
    "langgraph.checkpoint.sqlite.aio",
)
_OFF = ("", "0", "false", "no")


def licence_of(dist: md.Distribution) -> str:
    meta = dist.metadata
    if expr := meta.get("License-Expression"):
        return expr.strip()
    # langchain-core 1.6.7 and aiosqlite 0.22.1 declare MIT only as the trove
    # classifier "MIT License"; it names exactly one licence, so it reads "MIT".
    classifiers = [
        _CLASSIFIER_SPDX.get(name, name)
        for c in meta.get_all("Classifier") or []
        if c.startswith("License ::")
        for name in [c.split("::")[-1].strip()]
    ]
    if classifiers:
        return " OR ".join(classifiers)
    return ((meta.get("License") or "").strip().splitlines() or ["UNKNOWN"])[0][:80]


def force_tracing_off(env: MutableMapping[str, str] = os.environ) -> None:
    for name in TRACING_VARS:
        env[name] = "false"
    env["LANGGRAPH_STRICT_MSGPACK"] = "true"


def tracing_problems(env: MutableMapping[str, str] = os.environ) -> list[str]:
    out = [
        f"{n}={env[n]} enables tracing"
        for n in TRACING_VARS
        if env.get(n, "false").strip().lower() not in _OFF
    ]
    out += [f"{n} is set in the daemon's environment" for n in KEY_VARS if env.get(n)]
    return out


def installed_problems(dists=md) -> list[str]:
    out: list[str] = []
    for name, want in PINS.items():
        try:
            have = dists.version(name)
        except dists.PackageNotFoundError:
            out.append(f"{name} is not installed (want {want})")
            continue
        if have != want:
            out.append(f"{name} {have} is installed; this build pins {want}")
        elif (lic := licence_of(dists.distribution(name))) != "MIT":
            out.append(f"{name} is not MIT-licensed ({lic})")
        if (floor := FLOORS.get(name)) and Version(have) < Version(floor):
            out.append(f"{name} {have} is below the safe floor {floor}")
    for d in dists.distributions():
        n = canonicalize_name(d.metadata["Name"] or "")
        if n in FORBIDDEN_DISTS or n.startswith(FORBIDDEN_PREFIXES):
            out.append(
                f"{n} is installed; Switchboard runs LangGraph as a library "
                "only (no server, no Elastic-licensed parts)"
            )
    return out


# M5 final fix B: langgraph-checkpoint 4.0.1's serializer module builds
# langchain-core's Reviver() with no `allowed_objects` when LangGraph is first
# imported, and langchain-core 1.6.7 (which un-mutes its own deprecation
# warnings when it is imported) then prints a LangChainPendingDeprecationWarning
# at every start. Switchboard never revives LangChain objects (the strict
# serializer refuses json and pickle tags). Silenced for that category, and
# only when raised from a langgraph module; never globally.
WARNING_MODULES = r"langgraph\."


def _quiet_langgraph_import_warning() -> None:
    try:  # imports langchain-core, whose own "default" filter must go first
        from langchain_core._api.deprecation import (
            LangChainPendingDeprecationWarning,
        )
    except ImportError:  # the module loop below names what is missing
        return
    warnings.filterwarnings(
        "ignore", category=LangChainPendingDeprecationWarning, module=WARNING_MODULES
    )


# end M5 final fix B


def require_langgraph() -> None:
    force_tracing_off()
    _quiet_langgraph_import_warning()  # M5 final fix B: after tracing is off
    for module in MODULES:
        try:
            importlib.import_module(module)
        except ImportError as exc:
            raise ImportError(f"{module}: {exc}") from exc

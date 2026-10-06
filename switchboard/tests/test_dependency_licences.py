"""Only MIT LangGraph pieces, permissive transitive licences, no servers, no
LangChain imports, no pickle, no tracing (spec §6, E13, S2).

Failure modes (written before deps.py; each is a test below):
L1. a direct pin drifts from the installed version, or a pinned dist is missing;
L2. langchain-core below the 1.2.5 floor is installed (contract failure mode 15,
    CVE-2025-68664), in the pins or in the environment;
L3. a direct LangGraph dependency is not MIT-licensed;
L4. a transitive runtime dependency, including one pulled in through an extra
    (``pyjwt[crypto]``), carries a licence the allowlist does not name;
L5. a server or Elastic-licensed distribution (``langgraph-api``, ``-cli``,
    ``-storage``, ``langgraph-runtime-*``) is installed, under any spelling of
    its name (``LangGraph_API``);
L6. ``switchboard/`` imports langchain, langsmith, the LangGraph SDK or API, or
    pickle/marshal/shelve (S2);
L7. LangGraph is imported outside ``workflow/graph/``, or importing the guard
    module itself imports LangGraph;
L8. tracing stays on under any variable langsmith reads (``LANGSMITH_TRACING``,
    ``LANGSMITH_TRACING_V2``, ``LANGCHAIN_TRACING_V2``, ``LANGCHAIN_TRACING``)
    or a LangSmith key or endpoint in the daemon's environment goes unreported.
"""

import ast
import email.message
import importlib.metadata as md
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from switchboard.workflow.graph import deps

SRC = Path(__file__).resolve().parents[1] / "src" / "switchboard"


def _requirements(dist: str, seen: set[str], extras: frozenset[str] = frozenset()):
    name = canonicalize_name(dist)
    key = f"{name}[{','.join(sorted(extras))}]"
    if key in seen:
        return
    seen.add(key)
    for raw in md.requires(name) or []:
        req = Requirement(raw)
        # other platforms' markers (pywin32, colorama on win32) and extras we
        # did not ask for are skipped; extras we did ask for (pyjwt[crypto]) count
        if req.marker is not None and not any(
            req.marker.evaluate({"extra": e}) for e in ("", *extras)
        ):
            continue
        _requirements(req.name, seen, frozenset(req.extras))


def _runtime_dists() -> set[str]:
    seen: set[str] = set()
    _requirements("switchboard", seen)
    return {k.split("[")[0] for k in seen} - {"switchboard"}


def test_direct_pins_are_installed_exactly():
    assert set(deps.PINS) == {
        "langgraph",
        "langgraph-checkpoint",
        "langgraph-checkpoint-sqlite",
        "langchain-core",
    }
    assert tuple(deps.PINS) == deps.DIRECT
    for name, version in deps.PINS.items():
        assert md.version(name) == version, name


def test_pins_match_pyproject():
    text = (SRC.parents[1] / "pyproject.toml").read_text()
    for name, version in deps.PINS.items():
        assert f'"{name}=={version}"' in text, name


def test_floors_hold_for_the_pins_and_the_install():
    assert deps.FLOORS == {"langchain-core": "1.2.5"}
    for name, floor in deps.FLOORS.items():
        assert Version(deps.PINS[name]) >= Version(floor), name
        assert Version(md.version(name)) >= Version(floor), name


def test_direct_dependencies_are_mit():
    for name in deps.DIRECT:
        assert deps.licence_of(md.distribution(name)) == "MIT", name


def test_every_runtime_dependency_has_an_allowed_licence():
    names = _runtime_dists()
    # the walk follows extras: cryptography arrives through pyjwt[crypto]
    assert {"langgraph", "langsmith", "ormsgpack", "cryptography"} <= names
    bad = {}
    for name in sorted(names):
        lic = deps.licence_of(md.distribution(name))
        # a compound expression (orjson's "MPL-2.0 AND (Apache-2.0 OR MIT)") is
        # allowed only as a whole; a plain choice needs one allowed alternative
        if lic not in deps.LICENCE_ALLOW and not any(
            part.strip() in deps.LICENCE_ALLOW for part in re.split(r"\bOR\b|/", lic)
        ):
            bad[name] = lic
    assert bad == {}


def test_no_forbidden_distribution_is_installed():
    assert deps.installed_problems() == []
    names = {canonicalize_name(d.metadata["Name"]) for d in md.distributions()}
    assert not names & set(deps.FORBIDDEN_DISTS)
    assert not [n for n in names if n.startswith(deps.FORBIDDEN_PREFIXES)]


# --- installed_problems against a fake environment (L1-L3, L5) ---


def _dist(name: str, version: str, *, expr: str = "", classifier: str = ""):
    meta = email.message.Message()
    meta["Name"] = name
    meta["Version"] = version
    if expr:
        meta["License-Expression"] = expr
    if classifier:
        meta["Classifier"] = f"License :: OSI Approved :: {classifier}"
    return SimpleNamespace(metadata=meta)


class _Dists:
    PackageNotFoundError = md.PackageNotFoundError

    def __init__(self, *dists):
        self._by = {canonicalize_name(d.metadata["Name"]): d for d in dists}

    def distribution(self, name):
        try:
            return self._by[canonicalize_name(name)]
        except KeyError:
            raise md.PackageNotFoundError(name) from None

    def version(self, name):
        return self.distribution(name).metadata["Version"]

    def distributions(self):
        return list(self._by.values())


def _good(**override):
    out = {n: _dist(n, v, expr="MIT") for n, v in deps.PINS.items()}
    out.update(override)
    return [d for d in out.values() if d is not None]


def test_installed_problems_is_empty_for_the_pinned_set():
    assert deps.installed_problems(_Dists(*_good())) == []


def test_installed_problems_names_a_missing_or_drifted_pin():
    probs = deps.installed_problems(
        _Dists(
            *_good(
                langgraph=None,
                **{
                    "langgraph-checkpoint": _dist(
                        "langgraph-checkpoint", "4.0.2", expr="MIT"
                    )
                },
            )
        )
    )
    assert f"langgraph is not installed (want {deps.PINS['langgraph']})" in probs
    assert (
        "langgraph-checkpoint 4.0.2 is installed; this build pins "
        f"{deps.PINS['langgraph-checkpoint']}" in probs
    )


def test_installed_problems_names_a_direct_dependency_that_is_not_mit():
    gpl = _dist("langgraph", deps.PINS["langgraph"], classifier="GNU GPL v3")
    probs = deps.installed_problems(_Dists(*_good(langgraph=gpl)))
    assert probs == ["langgraph is not MIT-licensed (GNU GPL v3)"]


def test_installed_problems_names_langchain_core_below_the_floor():
    """Contract failure mode 15."""
    old = _dist("langchain-core", "1.2.4", expr="MIT")
    probs = deps.installed_problems(_Dists(*_good(**{"langchain-core": old})))
    assert "langchain-core 1.2.4 is below the safe floor 1.2.5" in probs


def test_installed_problems_names_server_distributions_under_any_spelling():
    probs = deps.installed_problems(
        _Dists(
            *_good(),
            _dist("LangGraph_API", "0.4.0", expr="Elastic-2.0"),
            _dist("langgraph-runtime-postgres", "0.1.0", expr="Elastic-2.0"),
        )
    )
    assert len(probs) == 2
    assert probs[0].startswith("langgraph-api is installed; Switchboard runs")
    assert probs[1].startswith("langgraph-runtime-postgres is installed")


def test_licence_of_reads_expression_then_classifiers_then_licence_field():
    assert deps.licence_of(_dist("a", "1", expr=" MIT ")) == "MIT"
    # langchain-core 1.6.7 declares MIT only through this classifier
    assert deps.licence_of(_dist("a", "1", classifier="MIT License")) == "MIT"
    assert deps.licence_of(_dist("a", "1", classifier="ISC License (ISCL)")) == (
        "ISC License (ISCL)"
    )
    meta = email.message.Message()
    meta["License"] = "BSD\nlong text"
    assert deps.licence_of(SimpleNamespace(metadata=meta)) == "BSD"
    assert deps.licence_of(SimpleNamespace(metadata=email.message.Message())) == (
        "UNKNOWN"
    )


# --- imports (L6, L7) ---


def _imports(path: Path) -> list[str]:
    out: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            out.append(node.module or "")
    return out


# M5 final gate (controller): the one LangChain import Switchboard allows.
# deps.py imports LangChain's warning *class* only, to silence the deprecation
# warning langgraph's serializer triggers at import (product review minor);
# it revives nothing and traces nothing. Any other name or module still fails.
ALLOWED_LANGCHAIN = {
    ("workflow/graph/deps.py", "langchain_core._api.deprecation"): {
        "LangChainPendingDeprecationWarning"
    }
}


def _allowed(path: Path, node: ast.ImportFrom) -> bool:
    rel = path.relative_to(SRC).as_posix()
    names = ALLOWED_LANGCHAIN.get((rel, node.module or ""))
    return names is not None and {a.name for a in node.names} <= names


def test_the_langchain_allowlist_is_one_warning_class():
    [(key, names)] = ALLOWED_LANGCHAIN.items()
    assert key == ("workflow/graph/deps.py", "langchain_core._api.deprecation")
    assert names == {"LangChainPendingDeprecationWarning"}


# end M5 final gate


def test_no_langchain_langsmith_sdk_or_pickle_imports():
    prefixes = ("langchain", "langsmith", "langgraph_sdk", "langgraph_api")
    modules = {"pickle", "marshal", "shelve"}  # S2
    for path in SRC.rglob("*.py"):
        # M5 final gate: skip only the allowlisted ImportFrom (see above)
        tree = ast.parse(path.read_text(), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and _allowed(path, node):
                continue
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                assert not name.startswith(prefixes), f"{path}: {name}"
                assert name.split(".")[0] not in modules, f"{path}: {name}"


def test_langgraph_is_imported_only_inside_workflow_graph():
    for path in SRC.rglob("*.py"):
        if "workflow/graph" in path.as_posix():
            continue
        assert not [n for n in _imports(path) if n.split(".")[0] == "langgraph"], path


def test_importing_the_guard_imports_no_langgraph():
    code = (
        "import sys\n"
        "import switchboard.workflow.graph, switchboard.workflow.graph.deps\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
        "('langgraph', 'langchain_core', 'langsmith'))\n"
        "print(bad)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"


# --- tracing (L8) ---


def test_tracing_is_forced_off():
    env = {
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_TRACING_V2": "true",
        "LANGCHAIN_TRACING_V2": "true",
    }
    deps.force_tracing_off(env)
    assert (
        env["LANGSMITH_TRACING"] == "false" and env["LANGCHAIN_TRACING_V2"] == "false"
    )
    # langsmith reads TRACING_V2 before TRACING, LANGSMITH_ before LANGCHAIN_
    assert env["LANGSMITH_TRACING_V2"] == "false"
    assert env["LANGGRAPH_STRICT_MSGPACK"] == "true"
    assert deps.tracing_problems(env) == []
    assert deps.tracing_problems({**env, "LANGSMITH_API_KEY": "x"}) == [
        "LANGSMITH_API_KEY is set in the daemon's environment"
    ]


def test_tracing_problems_names_every_switch_left_on():
    probs = deps.tracing_problems(
        {"LANGSMITH_TRACING_V2": "True", "LANGCHAIN_TRACING": "1"}
    )
    assert probs == [
        "LANGSMITH_TRACING_V2=True enables tracing",
        "LANGCHAIN_TRACING=1 enables tracing",
    ]
    assert deps.tracing_problems({"LANGSMITH_TRACING": "false"}) == []

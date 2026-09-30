"""INFRA-434 S1 (invariant I2): every credential-store write call site.

Canonical stores are never written except by credential renewal's fenced
same-account adopt-back. This file enumerates, from the source, every
place that hands a directory to a ``CredentialStorePort`` write
(``write_access_only``, ``restore_preserved``) and pins each one to the
guard that keeps a canonical directory out of it. A new write site fails
here until it is added to :data:`WRITE_SITES` with its guard, and its
guard gets a behavioural test (named in the table).
"""

from __future__ import annotations

import ast
from pathlib import Path

import hermes_orchestrator

SOURCE_ROOT = Path(hermes_orchestrator.__file__).resolve().parent

#: The ``CredentialStorePort`` methods that write a DIRECTORY's store.
#: (``preserve`` writes an account-keyed vault item, ``delete_*`` remove
#: vault or scratch items only -- neither targets a directory's store.)
DIRECTORY_WRITES = frozenset({"write_access_only", "restore_preserved"})

#: (module, enclosing function, method) -> (guard name that must appear in
#: the guarding function, the function holding it, the behavioural test).
WRITE_SITES: dict[tuple[str, str, str], tuple[str, str, str]] = {
    ("account_switch.py", "AccountSwitch._adopt_store", "write_access_only"): (
        "_assert_writable_seat_store",
        "AccountSwitch._adopt_store",
        "test_account_switch::test_preserve_and_adopt_writes_refuse_canonical_store_protected",
    ),
    ("account_switch.py", "AccountSwitch._refresh_mirror", "write_access_only"): (
        "_assert_writable_seat_store",
        "AccountSwitch._refresh_mirror",
        "test_account_switch::test_refresh_mirror_write_refuses_canonical_store_protected",
    ),
    (
        "account_switch.py",
        "AccountSwitch._complete_preserved_rollback",
        "restore_preserved",
    ): (
        "_assert_writable_seat_store",
        "AccountSwitch._complete_preserved_rollback",
        "test_account_switch::test_rollback_restore_refuses_canonical_store_protected",
    ),
    (
        "account_switch.py",
        "AccountSwitch._complete_canonical_rollback",
        "write_access_only",
    ): (
        "_assert_writable_seat_store",
        "AccountSwitch._complete_canonical_rollback",
        "test_account_switch::test_canonical_rollback_journals_mirror_restored_on_the_owner_switch",
    ),
    # INFRA-433's scratch copy: neither a canonical nor a seat store by
    # construction, asserted before anything is written.
    (
        "account_switch.py",
        "AccountSwitch._prove_by_forced_refetch",
        "write_access_only",
    ): (
        "is_harness_scratch_dir",
        "AccountSwitch._prove_by_forced_refetch",
        "test_account_switch::test_a_scratch_root_inside_a_canonical_store_is_refused_before_any_write",
    ),
    # Renewal's snapshot: refused before the claim for a canonical root.
    (
        "credential_renewal.py",
        "CredentialRenewal._create_snapshot",
        "restore_preserved",
    ): (
        "kind_of",
        "CredentialRenewal._renew_grant",
        "test_credential_renewal::test_a_snapshot_root_inside_a_canonical_store_refuses_with_zero_writes",
    ),
    # THE one sanctioned canonical write: the fenced same-account adopt-back.
    (
        "credential_renewal.py",
        "CredentialRenewal._finish_trigger",
        "restore_preserved",
    ): (
        "_live_source_identity_drift",
        "CredentialRenewal._finish_trigger",
        "test_credential_renewal (adopt-back drift CAS and fence)",
    ),
    # The INFRA-406 seed: only ``<seat_root>/<slot>`` of a layout that
    # overlaps no accounts.yaml directory.
    ("seat_store.py", "SeatStoreSeed._write_and_journal", "write_access_only"): (
        "is_private",
        "SeatStoreSeed.seed",
        "test_seat_private_launch::test_the_seed_refuses_every_path_the_registry_classifies_canonical",
    ),
}


class _Scan(ast.NodeVisitor):
    """Records every function by dotted qualname (``Class.method``) and
    every directory-write attribute under its INNERMOST function."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.functions: dict[str, ast.AST] = {}
        self.sites: set[tuple[str, str]] = set()

    def _scoped(self, node: ast.AST, name: str, *, function: bool) -> None:
        self.stack.append(name)
        if function:
            self.functions[".".join(self.stack)] = node
        self.generic_visit(node)
        self.stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(node, node.name, function=False)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scoped(node, node.name, function=True)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scoped(node, node.name, function=True)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in DIRECTORY_WRITES:
            self.sites.add((".".join(self.stack), node.attr))
        self.generic_visit(node)


def _scan(module: str) -> _Scan:
    scan = _Scan()
    scan.visit(ast.parse((SOURCE_ROOT / module).read_text(encoding="utf-8")))
    return scan


def _write_sites() -> set[tuple[str, str, str]]:
    sites: set[tuple[str, str, str]] = set()
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        module = str(path.relative_to(SOURCE_ROOT))
        sites.update((module, owner, method) for owner, method in _scan(module).sites)
    return sites


def _names_in(function: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Name):
            names.add(node.id)
    return names


def test_every_directory_credential_write_site_is_enumerated() -> None:
    """A write site added (or moved) anywhere in the package fails here
    until it is reviewed into :data:`WRITE_SITES` with its guard."""

    assert _write_sites() == set(WRITE_SITES)


def test_every_enumerated_write_site_keeps_its_guard() -> None:
    """Each site's guard is still referenced by the function that holds
    it -- deleting the guard fails here, not only in the behavioural
    test."""

    scans = {module: _scan(module) for module, _, _ in WRITE_SITES}
    for (module, _site, _method), (guard, holder, _test) in WRITE_SITES.items():
        function = scans[module].functions[holder]
        assert guard in _names_in(function), (module, holder, guard)


def test_no_raw_keychain_write_outside_the_two_owners() -> None:
    """The ``security add-generic-password`` command appears only in the
    Claude credential store (``SecurityCommandCredentialStore``) and the
    runtime-secret reader (``keychain.py``): no third path writes a
    keychain item around the ports above."""

    owners = {
        str(path.relative_to(SOURCE_ROOT))
        for path in SOURCE_ROOT.rglob("*.py")
        if "add-generic-password" in path.read_text(encoding="utf-8")
    }
    assert owners == {"account_switch.py", "keychain.py"}


def test_no_raw_keychain_read_outside_the_known_owners() -> None:
    """INFRA-511: the Notion token (and any standard MCP credential) is
    read only through ``keychain.Keychain.read_classified`` -- value on
    ``security``'s stdout pipe, never argv -- by
    ``standard_mcp.keychain_exec``. No new module spells a raw
    ``find-generic-password`` of its own; adding one fails here until
    it is reviewed in."""

    owners = {
        str(path.relative_to(SOURCE_ROOT))
        for path in SOURCE_ROOT.rglob("*.py")
        if "find-generic-password" in path.read_text(encoding="utf-8")
    }
    assert owners == {"account_switch.py", "keychain.py", "native_supervisor.py"}
    standard_mcp = (SOURCE_ROOT / "standard_mcp.py").read_text(encoding="utf-8")
    assert "read_classified" in standard_mcp
    assert "subprocess" not in standard_mcp

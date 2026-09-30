"""Assignment kinds a role template's package may be authorized for.

INFRA-270: a harness-lane role package (mirroring the implementer
contract on the harness lane) must never silently accept a product
IMPLEMENTATION follow-up it was never authorized for -- only harness/
test validation work. This module names the two kinds in the
vocabulary today; ``role_topology.RoleTemplate.assignment_kinds``
declares which kinds a given template authorizes, and
``issue_targeting.target_harness_followup`` gates on it.
"""

from __future__ import annotations

PRODUCT_IMPLEMENTATION = "product_implementation"
HARNESS_VALIDATION = "harness_validation"

ASSIGNMENT_KINDS = frozenset({PRODUCT_IMPLEMENTATION, HARNESS_VALIDATION})


def validate_assignment_kind(value: object) -> str:
    """Return ``value`` if it names a known assignment kind.

    Raises ``ValueError`` for anything else, including a non-string.
    """

    if not isinstance(value, str) or value not in ASSIGNMENT_KINDS:
        raise ValueError(f"unknown assignment kind {value!r}")
    return value

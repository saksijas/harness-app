"""Provider routes: first-party Claude Max by default, Bedrock by opt-in.

INFRA-192: an ordinary ``claude`` launch inherited Bedrock provider
selection from the shell environment outside the personal project
tree, so which provider answered depended on the current working
directory. This module makes the route an explicit, named input and
never a property of ``$PWD``:

- ``default`` and ``max-a`` .. ``max-d`` are first-party Claude Max
  routes. Their child environment is the caller's environment with
  every provider-selection and provider-credential variable removed
  and exactly one ``CLAUDE_CONFIG_DIR`` set.
- ``bedrock`` is the only route that enables Bedrock. It is optional
  metadata in ``config/providers.yaml``; when absent the route does
  not exist and every request for it fails closed. It is never one of
  the four Max subscription slots and never counts as one.

Nothing here reads, stores, or prints a credential. The Bedrock route
carries only an AWS profile name and region — selection, not secrets —
and the AWS credential chain (SSO, ``~/.aws``) supplies the rest. The
probe report keeps provider/auth-method facts and discards every
identity field, matching :class:`~hermes_orchestrator.profiles.ProfileHealth`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

if TYPE_CHECKING:
    from hermes_orchestrator.profiles import ProfileRegistry

FIRST_PARTY_MAX = "first_party_max"
BEDROCK = "bedrock"

DEFAULT_ROUTE = "default"
BEDROCK_ROUTE = "bedrock"

# Variables that select Amazon Bedrock as the provider or configure it.
# ``AWS_BEARER_TOKEN_BEDROCK`` is a credential AND a selector: Claude
# Code treats its presence as Bedrock intent, so it is scrubbed here.
BEDROCK_SELECTION_KEYS = frozenset(
    {
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "AWS_PROFILE",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "AWS_BEARER_TOKEN_BEDROCK",
        "ANTHROPIC_BEDROCK_BASE_URL",
    }
)

# Static AWS credentials outrank a named profile in the SDK credential
# chain; a route that names a profile must not let inherited statics
# silently decide which account answers.
AWS_CREDENTIAL_KEYS = frozenset(
    {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"}
)

OTHER_PROVIDER_KEYS = frozenset(
    {
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        "ANTHROPIC_VERTEX_BASE_URL",
        "ANTHROPIC_FOUNDRY_BASE_URL",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "AZURE_CLIENT_SECRET",
    }
)

# Anything that would override a subscription login with a token or
# redirect first-party traffic through a proxy.
FIRST_PARTY_OVERRIDE_KEYS = frozenset(
    {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}
)

# A first-party Max child environment carries none of these.
MAX_ROUTE_SCRUBBED_KEYS = (
    BEDROCK_SELECTION_KEYS
    | AWS_CREDENTIAL_KEYS
    | OTHER_PROVIDER_KEYS
    | FIRST_PARTY_OVERRIDE_KEYS
)

# The Bedrock child environment starts from the same clean slate and
# then re-adds exactly the configured selection.
BEDROCK_ROUTE_SCRUBBED_KEYS = MAX_ROUTE_SCRUBBED_KEYS

_ROUTE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_AWS_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_AWS_REGION_PATTERN = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
# A value shaped like an AWS access key id (or any long shouting token)
# is a credential, not a profile name, and is refused as such.
_CREDENTIAL_SHAPED_PATTERN = re.compile(
    r"^(?:AKIA|ASIA|A3T|AROA|AIDA)[A-Z0-9]{12,}$|^[A-Z0-9]{20,}$"
)
_PROVIDERS_KEYS = frozenset({"default_max_alias", "bedrock", "claude_executable"})
_BEDROCK_KEYS = frozenset({"config_dir", "aws_profile", "aws_region"})
_AUTH_STATUS_COMMAND = ("auth", "status", "--json")
_MAX_EXPECTED = {
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "subscriptionType": "max",
}
_CAPACITY_RESET_PATTERN = re.compile(
    r"resets?\s+(?P<clock>\d{1,2}:\d{2}\s*(?:am|pm))\s*"
    r"\((?P<zone>[^)]+)\)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ProviderRoute:
    """One named, identity-free launch route."""

    name: str
    kind: str
    config_dir: Path
    aws_profile: str | None = None
    aws_region: str | None = None

    @property
    def subscription(self) -> bool:
        """Whether the route is a Claude Max subscription slot."""

        return self.kind == FIRST_PARTY_MAX

    def as_metadata(self) -> dict[str, Any]:
        """Return the non-secret provider metadata for this route."""

        return {
            "route": self.name,
            "kind": self.kind,
            "subscription": self.subscription,
            "config_dir": str(self.config_dir),
            "aws_profile": self.aws_profile,
            "aws_region": self.aws_region,
        }


class ProviderRoutes:
    """The closed set of launch routes for one operator machine."""

    def __init__(
        self,
        registry: ProfileRegistry,
        *,
        default_max_alias: str,
        bedrock: ProviderRoute | None = None,
        claude_executable: str | None = None,
    ) -> None:
        registry.get(default_max_alias)
        self._registry = registry
        self._default_max_alias = default_max_alias
        self._claude_executable = claude_executable
        if bedrock is not None:
            if bedrock.kind != BEDROCK or bedrock.name != BEDROCK_ROUTE:
                raise ValueError("the bedrock route must be the bedrock route")
            max_dirs = {profile.config_dir for profile in registry.profiles}
            if bedrock.config_dir in max_dirs:
                raise ValueError(
                    "the bedrock config_dir must not be a Claude Max profile config_dir"
                )
        self._bedrock = bedrock

    @classmethod
    def load(cls, path: Path, registry: ProfileRegistry) -> ProviderRoutes:
        """Load ``config/providers.yaml`` — selection metadata, no secrets."""

        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        if not isinstance(document, dict) or not document:
            raise ValueError("provider configuration must be a mapping")
        unknown = set(document) - _PROVIDERS_KEYS
        if unknown:
            raise ValueError(
                "provider configuration contains unsupported keys: "
                + ", ".join(sorted(unknown))
            )
        default_alias = document.get("default_max_alias")
        if not isinstance(default_alias, str) or not default_alias:
            raise ValueError("provider configuration requires default_max_alias")
        executable = document.get("claude_executable")
        if executable is not None and (
            not isinstance(executable, str) or not executable
        ):
            raise ValueError("claude_executable must be a non-empty path")

        bedrock: ProviderRoute | None = None
        raw_bedrock = document.get("bedrock")
        if raw_bedrock is not None:
            if not isinstance(raw_bedrock, dict) or "config_dir" not in raw_bedrock:
                raise ValueError("bedrock route requires config_dir")
            unknown = set(raw_bedrock) - _BEDROCK_KEYS
            if unknown:
                raise ValueError(
                    "bedrock route contains unsupported keys: "
                    + ", ".join(sorted(unknown))
                )
            config_dir = raw_bedrock["config_dir"]
            if not isinstance(config_dir, str) or not config_dir:
                raise ValueError("bedrock config_dir must be a non-empty path")
            resolved = Path(config_dir).expanduser()
            if not resolved.is_absolute():
                resolved = path.parent / resolved
            aws_profile = _optional_name(raw_bedrock, "aws_profile", _AWS_NAME_PATTERN)
            aws_region = _optional_name(raw_bedrock, "aws_region", _AWS_REGION_PATTERN)
            bedrock = ProviderRoute(
                name=BEDROCK_ROUTE,
                kind=BEDROCK,
                config_dir=resolved.resolve(strict=False),
                aws_profile=aws_profile,
                aws_region=aws_region,
            )
        return cls(
            registry,
            default_max_alias=default_alias,
            bedrock=bedrock,
            claude_executable=executable,
        )

    @property
    def default_max_alias(self) -> str:
        return self._default_max_alias

    @property
    def claude_executable(self) -> str | None:
        return self._claude_executable

    @property
    def names(self) -> tuple[str, ...]:
        """Every launchable route name, in stable order."""

        names = [DEFAULT_ROUTE, *(p.alias for p in self._registry.profiles)]
        if self._bedrock is not None:
            names.append(BEDROCK_ROUTE)
        return tuple(names)

    @property
    def bedrock_configured(self) -> bool:
        return self._bedrock is not None

    def route(self, name: str) -> ProviderRoute:
        """Resolve one route by name; unknown or unconfigured fails closed."""

        if name == BEDROCK_ROUTE:
            if self._bedrock is None:
                raise ValueError(
                    "the bedrock route is not configured; add a bedrock "
                    "section to config/providers.yaml to opt in"
                )
            return self._bedrock
        alias = self._default_max_alias if name == DEFAULT_ROUTE else name
        if name != DEFAULT_ROUTE and not _ROUTE_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"unknown provider route: {name}")
        profile = self._registry.get(alias)
        return ProviderRoute(
            name=name, kind=FIRST_PARTY_MAX, config_dir=profile.config_dir
        )

    def metadata(self) -> tuple[dict[str, Any], ...]:
        """Non-secret metadata for every route, Bedrock marked optional."""

        return tuple(self.route(name).as_metadata() for name in self.names)

    def launch_env(self, name: str, base: Mapping[str, str]) -> dict[str, str]:
        """Build the child environment for a route.

        The result is a pure function of ``name`` and ``base``: the
        current working directory is never consulted, so the same
        route yields the same provider from every directory.
        """

        route = self.route(name)
        if route.kind == FIRST_PARTY_MAX:
            environment = {
                key: value
                for key, value in base.items()
                if key not in MAX_ROUTE_SCRUBBED_KEYS
            }
            environment["CLAUDE_CONFIG_DIR"] = str(route.config_dir)
            return environment
        environment = {
            key: value
            for key, value in base.items()
            if key not in BEDROCK_ROUTE_SCRUBBED_KEYS
        }
        environment["CLAUDE_CONFIG_DIR"] = str(route.config_dir)
        environment["CLAUDE_CODE_USE_BEDROCK"] = "1"
        if route.aws_profile is not None:
            environment["AWS_PROFILE"] = route.aws_profile
        if route.aws_region is not None:
            environment["AWS_REGION"] = route.aws_region
            environment["AWS_DEFAULT_REGION"] = route.aws_region
        return environment


def _optional_name(
    document: Mapping[str, Any], key: str, pattern: re.Pattern[str]
) -> str | None:
    value = document.get(key)
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not pattern.fullmatch(value)
        or _CREDENTIAL_SHAPED_PATTERN.fullmatch(value)
    ):
        raise ValueError(f"bedrock {key} must be a plain AWS name")
    return value


@dataclass(frozen=True, slots=True)
class RouteVerdict:
    """The fail-closed classification of one ``auth status`` report."""

    ok: bool
    reason: str
    reported_provider: str | None
    reported_auth_method: str | None


def classify(route: ProviderRoute, status: Mapping[str, object]) -> RouteVerdict:
    """Decide whether a route's live report matches its declared kind.

    A Max route that reports Bedrock (or any non-first-party provider)
    and a Bedrock route that reports a subscription login are both
    refused: the launcher never proceeds on a route whose provider
    disagrees with its name.
    """

    provider = status.get("apiProvider")
    auth_method = status.get("authMethod")
    provider_text = provider if isinstance(provider, str) else None
    auth_text = auth_method if isinstance(auth_method, str) else None
    logged_in = status.get("loggedIn") is True
    subscription = status.get("subscriptionType")

    if route.kind == FIRST_PARTY_MAX:
        if provider_text == BEDROCK:
            reason = "max_route_reports_bedrock"
        elif provider_text != _MAX_EXPECTED["apiProvider"]:
            reason = f"max_route_reports_{provider_text or 'unknown'}"
        elif not logged_in:
            reason = "not_logged_in"
        elif auth_text != _MAX_EXPECTED["authMethod"]:
            reason = "not_subscription_auth"
        elif subscription != _MAX_EXPECTED["subscriptionType"]:
            reason = "not_max_subscription"
        else:
            reason = "first_party_max"
        return RouteVerdict(
            ok=reason == "first_party_max",
            reason=reason,
            reported_provider=provider_text,
            reported_auth_method=auth_text,
        )

    if (
        provider_text == _MAX_EXPECTED["apiProvider"]
        or auth_text == _MAX_EXPECTED["authMethod"]
        or subscription is not None
    ):
        reason = "bedrock_route_reports_subscription"
    elif provider_text != BEDROCK:
        reason = f"bedrock_route_reports_{provider_text or 'unknown'}"
    elif not logged_in:
        reason = "not_logged_in"
    else:
        reason = "bedrock"
    return RouteVerdict(
        ok=reason == "bedrock",
        reason=reason,
        reported_provider=provider_text,
        reported_auth_method=auth_text,
    )


class JsonCommand(Protocol):
    def run_json(
        self, command: list[str], env: dict[str, str]
    ) -> dict[str, object]: ...


class SubprocessJsonCommand:
    """Run ``claude auth status --json`` without exposing its output."""

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        completed = subprocess.run(
            command, env=env, capture_output=True, check=True, text=True
        )
        value = json.loads(completed.stdout)
        if not isinstance(value, dict):
            raise ValueError("auth status returned a non-object JSON value")
        return value


@dataclass(frozen=True, slots=True)
class RouteHealth:
    """Identity-free probe outcome for one route."""

    route: str
    kind: str
    ok: bool
    reason: str
    reported_provider: str | None
    reported_auth_method: str | None

    def as_record(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "kind": self.kind,
            "ok": self.ok,
            "reason": self.reason,
            "reported_provider": self.reported_provider,
            "reported_auth_method": self.reported_auth_method,
        }


@dataclass(frozen=True, slots=True)
class FableCapacity:
    """Identity-free result of one bounded Fable inference probe."""

    state: str
    resets_at: datetime | None
    detail: str
    # INFRA-180: NULL/omitted means the pre-existing weekly-Fable family;
    # "fable" tags the ordinary capped-with-reset result, "monthly_spend"
    # the hard account-level cap. Defaulted last so every existing
    # construction site keeps working.
    limit_kind: str | None = None


#: The bounded-probe protocol reply for a healthy stdout.
CAPACITY_OK = "CAPACITY_OK"
_GENERIC_FABLE_CAP_DETAIL = (
    "bounded provider Fable probe reported the Fable limit with no reset "
    "horizon; capped for the worst-case weekly cycle unless a newer "
    "observation clears it"
)


def parse_fable_capacity(
    output: str, *, now: datetime, stderr: str = ""
) -> FableCapacity:
    """Classify a bounded probe without inventing a reset horizon.

    ``output`` is stdout, healthy only when exactly :data:`CAPACITY_OK`.
    ``stderr`` is diagnostics: it never makes a probe healthy, but a
    recognized limit on either stream is honoured. A Fable-family cap
    with no reset applies :data:`FABLE_CAP_FALLBACK`; a session cap with
    no usable reset is refused, and one that quotes a reset takes
    :func:`session_reset_horizon`; a monthly-spend cap never carries a
    reset.
    """

    # Deferred import: hermes_orchestrator.claude imports
    # hermes_orchestrator.profiles, which imports this module
    # (MAX_ROUTE_SCRUBBED_KEYS) at module scope, so a module-level import
    # of claude here would cycle back into a not-yet-initialized
    # provider_routes. Importing inside the function keeps both modules
    # loadable in either order.
    from hermes_orchestrator.claude import FABLE_CAP_FALLBACK, classify_limit_text

    protocol = output.strip()
    diagnostics = stderr.strip()
    if protocol == CAPACITY_OK:
        # A recognized limit on stderr contradicts CAPACITY_OK and is
        # refused; only unrecognized diagnostics may coexist with it.
        contradiction = classify_limit_text(diagnostics) if diagnostics else None
        if contradiction in ("fable", "monthly_spend", "session"):
            raise ValueError(
                "Fable capacity probe returned CAPACITY_OK on stdout but a "
                f"recognized {contradiction} limit on stderr; contradictory "
                "evidence refused"
            )
        if diagnostics and not all(
            line.startswith(
                "Warning: project-local .claude/settings.json permissions were ignored"
            )
            or line.startswith("because --dangerously-skip-permissions is set")
            for line in diagnostics.splitlines()
        ):
            raise ValueError("unrecognized Fable probe diagnostics")
        return FableCapacity(
            state="available",
            resets_at=None,
            detail="bounded provider Fable probe returned CAPACITY_OK",
        )
    if "limit" in protocol.lower():
        text = protocol
    elif "limit" in diagnostics.lower():
        text = diagnostics
    else:
        raise ValueError("Fable capacity probe returned an unrecognized response")
    kind = classify_limit_text(text)
    if kind == "monthly_spend":
        # A monthly-spend cap is account-level; any unrelated
        # session-reset clock in the text never becomes resets_at.
        return FableCapacity(
            state="capped",
            resets_at=None,
            detail=(
                "bounded provider Fable probe reported the monthly spend "
                "limit; operator/account action required; only a newer "
                "authoritative provider observation clears it"
            ),
            limit_kind="monthly_spend",
        )
    if kind == "session":
        # INFRA-382 correction 423324f1 packet 2: a session cap is its
        # own durable capacity dimension (profiles.
        # capacity_model_for_limit_kind), never the plain "fable" slot
        # the weekly-Fable/monthly-spend families share -- so it must
        # come back typed as limit_kind="session" and never fall into
        # the generic match branch below (which always tagged a
        # non-"fable" kind limit_kind=None). A session cap that quotes
        # no usable reset is refused, as on main (INFRA-382 acceptance:
        # a missing reset never rotates); a quoted reset takes
        # INFRA-402's single session policy (:func:`session_reset_horizon`).
        banner_resets_at = parse_banner_reset(text, now=now)
        if banner_resets_at is None:
            raise ValueError(
                "Fable capacity probe reported a session limit with no "
                "usable reset time"
            )
        return FableCapacity(
            state="capped",
            resets_at=session_reset_horizon(banner_resets_at, now=now),
            detail=(
                "bounded provider Fable probe reported the session limit"
            ),
            limit_kind="session",
        )
    match = _CAPACITY_RESET_PATTERN.search(text)
    if match is None:
        if kind == "fable":
            return FableCapacity(
                state="capped",
                resets_at=now + FABLE_CAP_FALLBACK,
                detail=_GENERIC_FABLE_CAP_DETAIL,
                limit_kind="fable",
            )
        raise ValueError("Fable limit response did not include an exact reset time")
    return FableCapacity(
        state="capped",
        resets_at=_resolve_reset(match, now=now),
        detail="bounded provider Fable probe reported a limit with exact reset",
        limit_kind="fable" if kind == "fable" else None,
    )


def _resolve_reset(match: re.Match[str], *, now: datetime) -> datetime:
    return _next_local_occurrence(
        match.group("clock"), match.group("zone"), now=now
    )


def _next_local_occurrence(
    clock_text: str, zone_name: str, *, now: datetime
) -> datetime:
    """The next instant, strictly after ``now``, at which the wall clock
    in ``zone_name`` reads ``clock_text`` (``3:10pm`` or ``3pm``), as UTC.

    The candidate is built on the zone's own calendar day and moved a
    calendar day forward in WALL time (zoneinfo arithmetic), so a reset
    across a DST change still lands on the quoted local clock, and
    "already passed" is decided on real instants, never on naive wall
    clocks. Raises ``ValueError`` for an unknown zone or a malformed
    clock.
    """

    try:
        zone = ZoneInfo(zone_name.strip())
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError("Fable limit response named an unknown timezone") from error
    compact = clock_text.replace(" ", "").lower()
    clock = datetime.strptime(
        compact, "%I:%M%p" if ":" in compact else "%I%p"
    ).time()
    local_now = now.astimezone(zone)
    reset = datetime.combine(local_now.date(), clock, tzinfo=zone)
    if reset.astimezone(UTC) <= now.astimezone(UTC):
        reset = datetime.combine(
            local_now.date() + timedelta(days=1), clock, tzinfo=zone
        )
    return reset.astimezone(UTC)


#: INFRA-402: the reset clause of a usage-limit banner, any family:
#: ``resets 6:20pm (America/Chicago)`` / ``your session limit resets
#: 3:10pm (America/Chicago)`` / ``resets 3pm (America/Chicago)``. The
#: zone is mandatory -- a clock with no zone names no instant.
_BANNER_RESET_PATTERN = re.compile(
    r"\bresets?\s+(?P<clock>\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*"
    r"\(\s*(?P<zone>[^)]+?)\s*\)",
    re.IGNORECASE,
)


def parse_banner_reset(text: str, *, now: datetime) -> datetime | None:
    """INFRA-402: the reset instant a usage-limit banner quotes, as UTC,
    or ``None``.

    Unlike :func:`parse_limit_reset` (the Fable-only parser whose result
    becomes a capacity horizon and which therefore refuses ambiguity
    loudly), this reads the banner of ANY recognised family and never
    raises on the banner's content: a banner with no reset clause, more
    than one, an unknown zone or a malformed clock simply quotes no
    usable instant -- it is still a limit. The one ``ValueError`` is a
    caller bug, a naive ``now``. ``text`` must itself classify as a limit line
    (:func:`hermes_orchestrator.claude.classify_limit_text`), so prose
    that merely mentions a reset is never read. A zone name broken by a
    wrapped pane row (``America/Chi cago``) is rejoined.
    """

    from hermes_orchestrator.claude import classify_limit_text

    if now.tzinfo is None:
        raise ValueError("banner reset time must be resolved from an aware clock")
    if classify_limit_text(text) is None:
        return None
    matches = list(_BANNER_RESET_PATTERN.finditer(text))
    if len(matches) != 1:
        return None
    zone_name = re.sub(r"\s+", "", matches[0].group("zone"))
    try:
        return _next_local_occurrence(matches[0].group("clock"), zone_name, now=now)
    except ValueError:
        return None


#: INFRA-402: the horizon a session cap gets when its banner's quoted
#: reset is STALE (outside :data:`SESSION_WINDOW_MAX`) -- the flat hour
#: ``cells._cap_cooldown`` gives the same family everywhere else. A
#: banner that quotes no usable reset at all never gets a horizon: it
#: is not a proven cap (INFRA-382 acceptance) and callers refuse it.
SESSION_CAP_FALLBACK = timedelta(hours=1)
#: INFRA-402: a provider session window is at most five hours, so a
#: session banner quoting a reset further ahead than this is stale.
SESSION_WINDOW_MAX = timedelta(hours=5)


def session_reset_horizon(banner_resets_at: datetime, *, now: datetime) -> datetime:
    """The ONE session-cap horizon policy (INFRA-402, shared with the
    bounded probe by INFRA-382) for a banner that QUOTED a reset: that
    instant when it is inside the session window, else ``now`` plus the
    flat :data:`SESSION_CAP_FALLBACK`.

    A STALE banner still on the pane after its own reset passed re-reads
    as tomorrow's occurrence, further ahead than any real session
    window, so it takes the flat hour -- a session banner never acquires
    a weekly or day-long horizon. A banner that quotes no usable reset
    never reaches this function: the watchdog records it ``uncertain``
    and the bounded probe refuses it (INFRA-382 acceptance: a missing
    reset does not rotate).
    """

    if banner_resets_at - now <= SESSION_WINDOW_MAX:
        return banner_resets_at
    return now + SESSION_CAP_FALLBACK


def parse_limit_reset(text: str, *, now: datetime) -> datetime | None:
    """The provider-quoted exact reset in a Fable-family limit line, or
    ``None`` when it names no reset. Non-Fable text also returns ``None``;
    an unresolvable zone/clock raises ``ValueError``.
    """

    from hermes_orchestrator.claude import classify_limit_text

    if classify_limit_text(text) != "fable":
        return None
    matches = list(_CAPACITY_RESET_PATTERN.finditer(text))
    if not matches:
        if re.search(r"\breset", text, re.IGNORECASE):
            raise ValueError("malformed Fable reset")
        return None
    if len(matches) != 1 or re.search(
        r"\b(?:session|monthly)\b", text, re.IGNORECASE
    ):
        raise ValueError("ambiguous or unrelated Fable reset")
    return _resolve_reset(matches[0], now=now)


def resolve_executable(
    routes: ProviderRoutes, *, which: Callable[[str], str | None] = shutil.which
) -> str:
    """The Claude binary a route launches: configured, else on PATH."""

    configured = routes.claude_executable
    if configured is not None:
        return str(Path(configured).expanduser())
    found = which("claude")
    if found is None:
        raise ValueError("claude executable not found on PATH")
    return found


class ProviderProbe:
    """Live, non-inference ``auth status`` probe per route."""

    def __init__(
        self,
        routes: ProviderRoutes,
        command: JsonCommand | None = None,
        *,
        base_env: Mapping[str, str],
        executable: str = "claude",
    ) -> None:
        self._routes = routes
        self._command = command or SubprocessJsonCommand()
        self._base_env = base_env
        self._executable = executable

    def check(self, name: str) -> RouteHealth:
        route = self._routes.route(name)
        environment = self._routes.launch_env(name, self._base_env)
        try:
            status = self._command.run_json(
                [self._executable, *_AUTH_STATUS_COMMAND], environment
            )
        except (OSError, subprocess.CalledProcessError, ValueError):
            return RouteHealth(
                route=name,
                kind=route.kind,
                ok=False,
                reason="probe_failed",
                reported_provider=None,
                reported_auth_method=None,
            )
        verdict = classify(route, status)
        return RouteHealth(
            route=name,
            kind=route.kind,
            ok=verdict.ok,
            reason=verdict.reason,
            reported_provider=verdict.reported_provider,
            reported_auth_method=verdict.reported_auth_method,
        )

    def check_all(self) -> tuple[RouteHealth, ...]:
        return tuple(self.check(name) for name in self._routes.names)


def launch(
    routes: ProviderRoutes,
    name: str,
    arguments: Sequence[str],
    *,
    base_env: Mapping[str, str],
    executable: str,
    probe: ProviderProbe,
    execve: Callable[[str, list[str], dict[str, str]], Any] | None = None,
    cwd: Path | None = None,
) -> tuple[int, str]:
    """Probe the route, then replace this process with Claude.

    Returns ``(exit_code, message)`` only when the launch is refused;
    a successful ``execve`` never returns. The message names the route
    and the reason and nothing else — never an environment fragment.
    """

    if cwd is not None and (
        not cwd.is_absolute() or not cwd.is_dir() or cwd.resolve() != cwd
    ):
        return 2, "claude-launch refused: cwd is not an existing canonical directory"
    try:
        health = probe.check(name)
    except ValueError as error:
        return 2, f"claude-launch refused: {error}"
    if not health.ok:
        return 3, (
            f"claude-launch refused: route {name!r} ({health.kind}) "
            f"reported {health.reported_provider or 'no provider'} "
            f"({health.reason}); fix the route before launching"
        )
    environment = routes.launch_env(name, base_env)
    # Resolved per call, so a test may substitute ``os.execve`` and a
    # real launch never binds a stale reference at import time.
    replace = os.execve if execve is None else execve
    if cwd is None:
        replace(executable, [executable, *arguments], environment)
    else:
        previous_cwd = Path.cwd()
        try:
            os.chdir(cwd)
            if Path.cwd() != cwd:
                return 2, "claude-launch refused: canonical cwd changed before exec"
            replace(executable, [executable, *arguments], environment)
        finally:
            # Real execve replaces this process; this is reached only on
            # failure or by an injected executor in a verification test.
            os.chdir(previous_cwd)
    return 0, ""


def shell_init(
    routes: ProviderRoutes,
    launcher_command: Sequence[str],
    *,
    stored_login: bool = False,
) -> str:
    """Render the zsh/bash functions that route every launch here.

    Every function forwards to ``claude-launch`` with a fixed route, so
    ``$PWD`` never participates. The snippet carries the launcher path
    and route names only; there is nothing secret to leak.

    ``stored_login`` (INFRA-406, set when ``config/seats.yaml`` enables
    seat-private stores) adds ``--stored-login`` to every rendered
    function, so an operator's interactive ``claude`` / ``claude-<alias>``
    runs in the alias's STORED-LOGIN directory rather than in the
    private directory a managed seat of that alias is running in. Left
    false -- the layout absent -- the output is byte-identical to what
    this function has always rendered.
    """

    prefix = shlex.join(list(launcher_command))
    option = " --stored-login" if stored_login else ""
    lines = [
        "# Generated by `hermes-orchestrator claude-shell-init` (INFRA-192).",
        "# First-party Claude Max by default; Bedrock only via claude-bedrock.",
        "# Contains no credentials. Regenerate rather than edit.",
    ]
    for name in routes.names:
        function = "claude" if name == DEFAULT_ROUTE else f"claude-{name}"
        lines.append(
            f"{function}() {{ {prefix} claude-launch --route "
            f'{shlex.quote(name)}{option} -- "$@"; }}'
        )
    return "\n".join(lines) + "\n"

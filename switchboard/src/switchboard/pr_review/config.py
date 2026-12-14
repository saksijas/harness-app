"""``pr-review.yaml`` (in the config directory): the Slack-triggered PR
review subsystem.

The file is optional. Absent, or with ``enabled: false`` (the default), the
feature is off and nothing else in Switchboard reads it -- a bad file can
never take the daemon down.

No secret is ever held here. A credential is named by reference:
``{keychain: "<service>/<account>"}`` or ``{env: "<NAME>"}``, resolved only
at use (``pr_review/secrets.py``).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from re import Pattern
from typing import Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PR_REVIEW_CONFIG_FILENAME: Final = "pr-review.yaml"

#: No repository is served by default (INFRA-890): a present
#: ``pr-review.yaml`` must list its ``repos``.
DEFAULT_REPOS: Final[tuple[str, ...]] = ()

Provider = Literal["claude", "codex"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]

_ID = r"^[a-z0-9][a-z0-9._-]{0,62}$"
_SLACK_CHANNEL = r"^[CG][A-Z0-9]{2,20}$"
_SLACK_USER = r"^[UW][A-Z0-9]{2,20}$"
_REPO = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
_ENV_NAME = r"^[A-Z_][A-Z0-9_]{0,127}$"
_KEYCHAIN = r"^[A-Za-z0-9._~-]+/[A-Za-z0-9._~-]+$"


class CredentialRef(BaseModel):
    """Where a secret lives: exactly one of ``keychain`` or ``env``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    keychain: str | None = Field(default=None, pattern=_KEYCHAIN)
    env: str | None = Field(default=None, pattern=_ENV_NAME)

    @model_validator(mode="after")
    def _exactly_one(self) -> CredentialRef:
        if (self.keychain is None) == (self.env is None):
            raise ValueError("a credential names exactly one of keychain or env")
        return self

    def describe(self) -> str:
        return f"keychain {self.keychain}" if self.keychain else f"env ${self.env}"


#: The secret-reference type (``pr_review/secrets.py`` resolves it).
SecretRef = CredentialRef


class SlackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    #: The Socket Mode app-level token (``xapp-...``).
    app_token: CredentialRef = CredentialRef(keychain="hermes-orchestrator-slack/app")
    #: The bot token (``xoxb-...``) for the Web API.
    bot_token: CredentialRef = CredentialRef(keychain="hermes-orchestrator-slack/bot")
    #: Channels a mention is accepted in. Empty accepts none.
    channels: tuple[str, ...] = ()
    #: Slack user ids allowed to trigger a review (it posts under the
    #: operator's GitHub login), or ``"*"`` for anyone in the allowed
    #: channels. Empty accepts none.
    requesters: tuple[str, ...] = ()
    #: How far back ``serve`` looks for unhandled mentions on start.
    catch_up_hours: int = Field(default=24, ge=0, le=168)
    #: Trying it out: review fully, answer in the Slack thread with the
    #: findings, and post nothing to GitHub.
    dry_run: bool = False

    @field_validator("channels")
    @classmethod
    def _channels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        import re

        for channel in value:
            if not re.match(_SLACK_CHANNEL, channel):
                raise ValueError(f"not a Slack channel id: {channel!r}")
        return value

    @field_validator("requesters")
    @classmethod
    def _requesters(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        import re

        for user in value:
            if user != "*" and not re.match(_SLACK_USER, user):
                raise ValueError(f"not a Slack user id: {user!r}")
        return value


class RoleProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Provider
    model: str = Field(min_length=1, max_length=120)
    effort: Effort = "high"


class ExecutionProfile(BaseModel):
    """Which provider and model each role uses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reviewer: RoleProfile
    verifier: RoleProfile

    def providers(self) -> set[str]:
        return {self.reviewer.provider, self.verifier.provider}

    def canonical_json(self, profile_id: str) -> str:
        return json.dumps(
            {"id": profile_id, **self.model_dump()},
            sort_keys=True,
            separators=(",", ":"),
        )

    def digest(self, profile_id: str) -> str:
        return hashlib.sha256(self.canonical_json(profile_id).encode()).hexdigest()


#: The two built-in profiles. ``auto`` picks ``mixed`` when a Codex
#: account is usable and ``claude`` otherwise.
BUILTIN_PROFILES: Final[dict[str, ExecutionProfile]] = {
    "claude": ExecutionProfile(
        reviewer=RoleProfile(provider="claude", model="claude-opus-5-5", effort="high"),
        verifier=RoleProfile(provider="claude", model="claude-opus-5-5", effort="high"),
    ),
    "mixed": ExecutionProfile(
        reviewer=RoleProfile(provider="claude", model="claude-opus-5-5", effort="high"),
        verifier=RoleProfile(provider="codex", model="gpt-6-astra", effort="high"),
    ),
}


class AccountsConfig(BaseModel):
    """Which logins reviews run on, in the order they are tried.

    ``claude``: ``auto``, one alias, or a list of aliases. An alias is a
    Switchboard account alias from ``accounts.yaml``. ``codex``: ``auto``,
    ``none``, one alias or a list.

    ``fallback``: when a login hits its usage limit, ``any`` tries the
    role's next login, then the other provider's; ``same_provider`` only
    the role's own provider; ``none`` fails the call.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    claude: str | tuple[str, ...] = "auto"
    codex: str | tuple[str, ...] = "auto"
    fallback: Literal["any", "same_provider", "none"] = "any"

    @field_validator("claude", "codex")
    @classmethod
    def _aliases(cls, value: str | tuple[str, ...]) -> str | tuple[str, ...]:
        import re

        names = (value,) if isinstance(value, str) else value
        if not names:
            raise ValueError("name at least one login, or auto")
        for name in names:
            if not re.match(r"^[A-Za-z0-9._-]{1,64}$", name):
                raise ValueError(f"not a login alias: {name!r}")
        if not isinstance(value, str) and {"auto", "none"} & set(value):
            raise ValueError("auto and none stand alone, not in a list")
        return value

    def claude_aliases(self) -> tuple[str, ...] | None:
        """The configured Claude aliases, ``None`` for ``auto``."""

        return _alias_list(self.claude)

    def codex_aliases(self) -> tuple[str, ...] | None:
        """The configured Codex aliases, ``None`` for ``auto``, ``()`` for
        ``none``."""

        if self.codex == "none":
            return ()
        return _alias_list(self.codex)


def _alias_list(value: str | tuple[str, ...]) -> tuple[str, ...] | None:
    if value == "auto":
        return None
    return (value,) if isinstance(value, str) else tuple(value)


class LimitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Wall clock for one whole review, reviewer + verifiers.
    max_minutes: int = Field(default=25, ge=2, le=120)
    #: Agentic turns one model call may take.
    max_turns_per_call: int = Field(default=150, ge=1, le=500)
    verify_concurrency: int = Field(default=4, ge=1, le=16)
    #: Reviews ``serve`` runs at once (one worker thread each). Never two
    #: of the same PR: a PR already under review waits for that review.
    review_concurrency: int = Field(default=3, ge=1, le=8)
    #: Findings beyond this are not verified (listed as not verified).
    max_verified_findings: int = Field(default=12, ge=1, le=40)
    #: Requests past this many attempts fail instead of retrying.
    max_attempts: int = Field(default=2, ge=1, le=5)
    #: A claimed request whose worker vanished is requeued after this.
    lease_minutes: int = Field(default=40, ge=5, le=240)


class IsolationConfig(BaseModel):
    """``sandbox``: ``required`` (default) denies every model session the
    operator's home directory outside the review (Claude: ``sandbox-exec``;
    Codex: its own permission profile) and refuses to run without
    ``sandbox-exec``; ``off`` drops the denial (``pr-review doctor`` warns)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sandbox: Literal["required", "off"] = "required"

    @field_validator("sandbox", mode="before")
    @classmethod
    def _yaml_off(cls, value: object) -> object:
        # YAML 1.1 reads a bare ``off`` as False.
        return "off" if value is False else value


def _regex(value: str) -> str:
    import re

    try:
        re.compile(value)
    except re.error as error:
        raise ValueError(f"not a regular expression: {value!r} ({error})") from None
    return value


class PassRule(BaseModel):
    """One triage domain pass: the review runs ``name`` when a reviewed
    path matches ``pattern``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=_ID)
    pattern: str = Field(min_length=1)
    ignore_case: bool = False

    _pattern = field_validator("pattern")(_regex)

    def compiled(self) -> Pattern[str]:
        import re

        return re.compile(self.pattern, re.IGNORECASE if self.ignore_case else 0)


class LenderCheck(BaseModel):
    """A repository's production-example standard. A finding whose
    ``lenderExample`` matches only ``test`` is dropped; a finding in one of
    ``categories`` whose example names no ``production`` match (after every
    ``test`` match is blanked out) is listed as not verified. Both patterns
    match case-insensitively. ``verify_question`` is the verifier's extra
    refutation check for those categories."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    production: str = Field(min_length=1)
    test: str = Field(min_length=1)
    categories: tuple[str, ...] = Field(min_length=1)
    verify_question: str = Field(min_length=1, max_length=1000)

    _patterns = field_validator("production", "test")(_regex)

    def production_pattern(self) -> Pattern[str]:
        import re

        return re.compile(self.production, re.IGNORECASE)

    def test_pattern(self) -> Pattern[str]:
        import re

        return re.compile(self.test, re.IGNORECASE)

    def names_production(self, example: str) -> bool:
        return bool(
            self.production_pattern().search(self.test_pattern().sub(" ", example))
        )


class EscalationRules(BaseModel):
    """Who a ``gated`` review hands the call to, and the design-drift
    count that escalates on its own (``rules.<repo>.escalation``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: GitHub logins (no ``@``) the review body names. It never writes them
    #: as a mention, so a review does not notify them.
    owners: tuple[str, ...] = Field(min_length=1)
    #: This many verified ``design-drift`` findings make the review
    #: ``gated`` even when the reviewer escalated nothing.
    design_drift_findings: int | None = Field(default=None, ge=1)

    @field_validator("owners")
    @classmethod
    def _logins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        import re

        for login in value:
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login):
                raise ValueError(f"not a GitHub login: {login!r}")
        return value


class RepoRules(BaseModel):
    """One served repository's review rules (``rules.<owner/repo>``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: The repository's own guidance (files or directories; ``.md`` files
    #: are read), taken at the PR's merge base.
    guidance_paths: tuple[str, ...] = ()
    #: Domain passes, in order.
    passes: tuple[PassRule, ...] = ()
    lender_check: LenderCheck | None = None
    escalation: EscalationRules | None = None

    @field_validator("guidance_paths")
    @classmethod
    def _relative(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for path in value:
            parts = path.split("/")
            if not path or path.startswith(("/", "-")) or ".." in parts:
                raise ValueError(f"not a repository-relative path: {path!r}")
        return value


class PrReviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Off by default: no Slack connection and no worker until true.
    enabled: bool = False
    #: Minutes a restart waits for reviews in flight (feeds
    #: ``restart.in_flight``, bounded by ``self_update.max_wait_minutes``).
    drain_minutes: int = Field(default=20, ge=1, le=240)
    slack: SlackConfig = SlackConfig()
    isolation: IsolationConfig = IsolationConfig()
    repos: tuple[str, ...] = DEFAULT_REPOS
    accounts: AccountsConfig = AccountsConfig()
    limits: LimitsConfig = LimitsConfig()
    #: ``auto`` or a key of :attr:`profiles` / :data:`BUILTIN_PROFILES`.
    default_profile: str = Field(default="auto", pattern=_ID)
    #: Extra (or overriding) execution profiles.
    profiles: dict[str, ExecutionProfile] = Field(default_factory=dict)
    #: The GitHub review event. ``comment``: every review is a COMMENT.
    #: ``verdict``: ``ready`` APPROVEs, ``changes-needed`` REQUESTs
    #: CHANGES, ``incomplete`` and ``gated`` stay COMMENT. The operator's
    #: ``gh`` login posts, so an approval counts as the operator's own.
    review_event: Literal["comment", "verdict"] = "comment"
    #: Per served repository (its ``repos`` spelling): guidance, domain
    #: passes and the production-example check. A repository without an
    #: entry is reviewed with none of them.
    rules: dict[str, RepoRules] = Field(default_factory=dict)
    # 080: drop nits, anchor a path-less finding from its first evidence
    # step and de-duplicate, before the verifiers (review_postfilter.py).
    postfilter: bool = False
    # end 080
    # 079: inject up to 5 committed reviewer-wiki pages, picked for the PR
    # (switchboard/wiki/select.py), into the reviewer's prompt.
    wiki: bool = False
    # end 079

    @field_validator("repos")
    @classmethod
    def _repos(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        import re

        for repo in value:
            if not re.match(_REPO, repo):
                raise ValueError(f"not an owner/repo: {repo!r}")
        return value

    @field_validator("profiles")
    @classmethod
    def _profile_ids(
        cls, value: dict[str, ExecutionProfile]
    ) -> dict[str, ExecutionProfile]:
        import re

        for key in value:
            if key == "auto" or not re.match(_ID, key):
                raise ValueError(f"invalid profile id: {key!r}")
        return value

    @model_validator(mode="after")
    def _default_exists(self) -> PrReviewConfig:
        if (
            self.default_profile != "auto"
            and self.default_profile not in self.all_profiles()
        ):
            raise ValueError(f"default_profile {self.default_profile!r} is not defined")
        return self

    @model_validator(mode="after")
    def _rules_name_served_repos(self) -> PrReviewConfig:
        for repo in self.rules:
            if "/" not in repo or self.serves(*repo.split("/", 1)) is None:
                raise ValueError(f"rules names {repo!r}, which is not in repos")
        return self

    def rules_for(self, repo: str) -> RepoRules:
        """``repo``'s rules (``owner/repo``, any case); none when unlisted."""

        wanted = repo.lower()
        return next(
            (rules for name, rules in self.rules.items() if name.lower() == wanted),
            RepoRules(),
        )

    def all_profiles(self) -> dict[str, ExecutionProfile]:
        return {**BUILTIN_PROFILES, **self.profiles}

    def allows_requester(self, user: str) -> bool:
        return "*" in self.slack.requesters or user in self.slack.requesters

    def serves(self, owner: str, repo: str) -> str | None:
        """The configured ``owner/repo`` spelling when served (GitHub
        resolves names case-insensitively), else ``None``."""

        wanted = f"{owner}/{repo}".lower()
        return next((r for r in self.repos if r.lower() == wanted), None)


class PrReviewConfigError(ValueError):
    """``config/pr-review.yaml`` exists but does not validate."""


def config_path(config_dir: Path) -> Path:
    return config_dir / PR_REVIEW_CONFIG_FILENAME


def load_pr_review_config(config_dir: Path) -> PrReviewConfig | None:
    """The parsed file, or ``None`` when it is missing (the reviewer is
    off). A present file must validate and must list ``repos``; otherwise
    :class:`PrReviewConfigError` names the file and the offending key."""

    path = config_path(config_dir)
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        config = PrReviewConfig.model_validate(document or {})
    except (OSError, yaml.YAMLError, ValueError) as error:
        raise PrReviewConfigError(f"{path}: {' '.join(str(error).split())}") from error
    if not config.repos:
        raise PrReviewConfigError(
            f"{path}: repos is required: list the owner/repo names this "
            "Switchboard reviews (see config.example/pr-review.yaml)"
        )
    return config

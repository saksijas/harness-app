import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# M4S Task 5
from switchboard.runtimes.tool_profiles import CODEX_SETTINGS, profile_for

# end M4S Task 5

ROLES = ("plan", "build", "review", "review_stack", "qa")
MODES = ("deliver", "plan", "code", "review", "review_stack")
CAPABILITIES = ("build", "read_only")
RUNTIMES = ("claude", "codex")
READ_ONLY_MODES = ("plan", "review", "review_stack")
MODE_ROLE = {
    "deliver": "build",
    "plan": "plan",
    "code": "build",
    "review": "review",
    "review_stack": "review_stack",
}
READ_ONLY_ROLES = ("plan", "review", "review_stack")
EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("low", "medium", "high", "xhigh"),
}
MAX_INSTRUCTIONS = 20_000
SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
PLUGIN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")  # a directory name, no dots
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")  # C0 but \t \n \r


class PersonaInvalid(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class PersonaSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=500)
    role: Literal["plan", "build", "review", "review_stack", "qa"]
    runtime: Literal["claude", "codex"]
    model: str | None = Field(default=None, max_length=100)
    effort: str | None = None
    instructions: str = Field(default="", max_length=MAX_INSTRUCTIONS)
    skills: list[str] = Field(default_factory=list, max_length=20)
    plugins: list[str] = Field(default_factory=list, max_length=10)
    capability: Literal["build", "read_only"]
    preferred_accounts: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("name")
    @classmethod
    def _name_is_one_clean_line(cls, v: str) -> str:
        if not v.isprintable():
            raise ValueError("name must be one line of printable characters")
        return v

    @field_validator("instructions", "description")
    @classmethod
    def _no_control_characters(cls, v: str) -> str:
        # The Claude SDK passes instructions as a CLI argument: a NUL fails
        # the spawn. Other C0 controls are terminal junk; keep \n, \t, \r.
        if CONTROL_RE.search(v):
            raise ValueError(
                "text must not contain control characters (other than newline, "
                "tab and carriage return)"
            )
        return v

    @field_validator("model")
    @classmethod
    def _model(cls, v: str | None) -> str | None:
        if not v:  # blank (after stripping) = the runtime default
            return None
        if not MODEL_RE.fullmatch(v):
            raise ValueError("model has characters a model id never has")
        return v

    @field_validator("skills")
    @classmethod
    def _skills(cls, v: list[str]) -> list[str]:
        for s in v:
            if s.lower() == "all" or not SKILL_RE.fullmatch(s):
                raise ValueError(f"skill {s!r} must be one exact skill name")
        return _unique(v, "skills")

    @field_validator("plugins")
    @classmethod
    def _plugins(cls, v: list[str]) -> list[str]:
        for p in v:
            if not PLUGIN_RE.fullmatch(p):
                raise ValueError(f"plugin {p!r} must be a directory name")
        return _unique(v, "plugins")

    @field_validator("preferred_accounts")
    @classmethod
    def _accounts(cls, v: list[str]) -> list[str]:
        for a in v:
            if not ACCOUNT_RE.fullmatch(a):
                raise ValueError(f"account alias {a!r} is malformed")
        return _unique(v, "preferred_accounts")

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        if self.effort is not None and self.effort not in EFFORTS[self.runtime]:
            raise ValueError(
                f"effort for {self.runtime} must be one of "
                f"{list(EFFORTS[self.runtime])}"
            )
        if self.runtime == "codex" and self.plugins:
            raise ValueError("codex personas take no plugins")
        if self.role in READ_ONLY_ROLES and self.capability != "read_only":
            raise ValueError(f"role {self.role} requires capability read_only")
        if self.role == "build" and self.capability != "build":
            raise ValueError("role build requires capability build")
        return self


def _unique(values: list[str], what: str) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} lists a value twice")
    return values


def check_context(
    spec: PersonaSpec,
    *,
    plugins_available: set[str] | None,
    accounts: dict[str, str],
    accounts_kept: set[str] | None = None,
) -> None:
    """Write-time checks that need the operator's config. Run-time resolution
    tolerates a plugin or account that disappeared later (Task 3).
    `accounts_kept`: aliases the stored persona already lists; one of those
    that is no longer configured is not a problem (only newly added aliases
    must be configured). A configured one must still match the runtime."""
    problems = []
    have = plugins_available or set()
    kept = accounts_kept or set()
    problems += [
        f"plugin {p!r} is not in the operator plugin directory"
        for p in spec.plugins
        if p not in have
    ]
    for alias in spec.preferred_accounts:
        provider = accounts.get(alias)
        if provider is None:
            if alias not in kept:
                problems.append(f"account {alias!r} is not configured")
        elif provider != spec.runtime:
            problems.append(
                f"account {alias!r} is a {provider} account but the "
                f"persona runs on {spec.runtime}"
            )
    if problems:
        raise PersonaInvalid(problems)


@dataclass(frozen=True)
class PersonaSnapshot:
    persona_id: str | None
    name: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: tuple[str, ...]
    plugins: tuple[str, ...]
    capability: str
    preferred_accounts: tuple[str, ...]
    mode: str
    # M4S Task 5: the run's Claude tool profile and Codex settings, frozen
    # with the rest (runtimes/tool_profiles). persona_resolve fills both; a
    # snapshot stored before M4S gets its capability's profile on load.
    tools: tuple[str, ...] = ()
    codex: dict[str, Any] = field(default_factory=dict)
    # end M4S Task 5

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "PersonaSnapshot":
        d: dict[str, Any] = json.loads(text)
        for key in ("skills", "plugins", "preferred_accounts"):
            d[key] = tuple(d[key])
        # M4S Task 5: a pre-M4S snapshot has neither key.
        if "tools" not in d:
            d["tools"] = profile_for(d.get("capability", ""))
        d["tools"] = tuple(d["tools"])
        if "codex" not in d:
            d["codex"] = dict(CODEX_SETTINGS)
        # end M4S Task 5
        return cls(**d)

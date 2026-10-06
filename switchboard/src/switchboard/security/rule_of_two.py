"""The Rule of Two as code (M4S Task 15; spec §9, I11, S20; audit "Rule of
Two per role").

A role violates the Rule of Two when it holds all three legs at once:
- A, untrusted input: text or code nobody vetted reaches its model;
- B, sensitive access: it reads the product (the strict reading: read
  access counts for every role), writes it, or steers other runs;
- C, external communication or state change that no operator chose and no
  human gates: a web tool, an unpinned MCP server, a host outside the model
  hosts (plus, for builders, the repo's own `egress.hosts`), a credential
  it could use, a missing policy hook, or (orchestrator) a tool that starts,
  steers or stops a run in a wake the user did not cause.

Every role has A (the composers' fence labels, `ROLE_INPUTS`) and B, so C
must be empty for every role. What the evaluator reads is what the runtimes
really build, never a config claim:
- Claude: the `ClaudeAgentOptions` (tools, hooks, can_use_tool,
  permission mode, strict MCP and `mcp_servers`, the Bash sandbox and its
  domains, the env, the git pin in it);
- Codex: the `thread/start` params (sandbox, the thread `config`: web
  search, MCP overrides, skill installs), the `turn/start` params (sandbox
  policy, network access), the app-server's env, and Codex's own
  `config/read` view (which MCP servers exist to be turned off);
- the run's `EgressPlan` (what its namespace proxy allows) and its RunSpec
  capability (from the persona snapshot);
- for the orchestrator, the brain's options plus what each registered tool
  did when called in non-user wakes (security/probe.py), not its listing in
  `USER_WAKE_TOOLS`.

`human_gate` names the human steps a role's output passes; it is recorded
for the report and never makes a violation pass (`Legs.violates`).

Accepted, not counted here (spec §5.5, §10, §18): the model hosts (R1); a
laptop's CLI connections outside the Bash sandbox (doctor's `egress` WARN);
a laptop Codex reading every file (doctor WARN); the operator's own hosts
for builders (doctor's `upload-capable hosts` line names risky ones).
"""

import contextlib
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.runtimes.egress import EGRESS_NS_ENV, EgressPlan
from switchboard.runtimes.env import SCRUB_ENVS, SCRUB_PREFIXES
from switchboard.runtimes.tool_profiles import CODEX_WEB_SEARCH_KEY, WEB_TOOLS

if TYPE_CHECKING:
    from switchboard.config import Config

ROLES = ("planner", "builder", "reviewer", "stack_reviewer", "orchestrator")

# A: what each role reads that nobody vetted. Fence labels are the ones the
# composers write (workflow/prompting.py, workflow/stack/prompts.py: pinned
# by tests/test_rule_of_two.py, so a renamed label fails); the rest arrive
# unfenced (`UNFENCED_INPUTS`). Read against the plan's table: "packet" is
# `correction_set`/`prior_packets`, "diff" and "commits" are repo content
# and the `*_untrusted` stack labels.
ROLE_INPUTS: dict[str, tuple[str, ...]] = {
    "planner": (
        "brief",
        "brief_linear_issue_untrusted",
        "brief_untrusted",
        "previous_plan",
        "problems",
        "task_body",
        "routine_answer",
        "repo",
    ),
    "builder": (
        "brief",
        "brief_linear_issue_untrusted",
        "brief_untrusted",
        "plan",
        "criteria",
        "correction_set",
        "fixup_reason",
        "paths",
        "problems",
        "task_body",
        "routine_answer",
        "repo",
    ),
    "reviewer": (
        "brief",
        "brief_linear_issue_untrusted",
        "brief_untrusted",
        "plan",
        "criteria",
        "receipts",
        "checklist",
        "prior_packets",
        "builder_dispositions",
        "delta_files",
        "problems",
        "task_body",
        "repo",
    ),
    "stack_reviewer": (
        "stack_prs_untrusted",
        "pr_description_untrusted",
        "commits_untrusted",
        "files_untrusted",
        "per_pr_findings",
        "checklist",
        "problems",
        "repo",
    ),
    # The wakes that carry worker-written text (orchestrator/agent.INFO_KINDS
    # and the merged `events` wake), the status snapshot (titles, summaries)
    # and the repos it reads.
    "orchestrator": (
        "run_idle",
        "question",
        "task_start_failed",
        "routine_question",
        "events",
        "status_snapshot",
        "repo",
    ),
}
# M4S Task 19: the repository's instruction files, read at a trusted commit
# but written by whoever merged them (workflow/repo_instructions), reach
# every worker role as this fenced section.
for _role in ("planner", "builder", "reviewer", "stack_reviewer"):
    ROLE_INPUTS[_role] = (*ROLE_INPUTS[_role], "repo_instructions_untrusted")
# end M4S Task 19
# Inputs that are not a composer's fence label.
UNFENCED_INPUTS = frozenset(
    {
        "task_body",  # a manual task's body (orchestrator- or user-written)
        "routine_answer",  # ask_orchestrator's answer (orchestrator text)
        "repo",  # every file in the checkout, foreign PR code included
        "run_idle",
        "question",
        "task_start_failed",
        "routine_question",
        "events",
        "status_snapshot",
    }
)
# Fence labels whose text is the operator's own.
TRUSTED_LABELS = frozenset({"operator_note", "operator_feedback"})
# Recorded only: the human steps a role's output passes.
HUMAN_GATES: dict[str, tuple[str, ...]] = {
    "planner": ("plan_gate",),
    "builder": (
        "operator_answers_asked_calls",
        "operator_allow_ci_config",
        "review_then_human_merge",
    ),
    "reviewer": ("operator_answers_sandbox_escapes",),
    "stack_reviewer": ("export_pasted_by_hand",),
    "orchestrator": ("user_message_wake",),
}
# Switchboard's own in-process MCP server per role: exempt only while it is
# the SDK server (`type: sdk`), never a server that borrows the name.
OWN_SERVERS = {"orchestrator": "switchboard"}
WORKER_SERVER = "switchboard_worker"  # runtimes/worker_tools.SERVER
ROUTINE_TOOL = "ask_orchestrator"  # runtimes/worker_tools.TOOL (Codex dynamic)
CODEX_SANDBOXES = frozenset({"read-only", "workspace-write"})
CODEX_POLICIES = frozenset({"readOnly", "workspaceWrite"})
CREDENTIAL_RESET = ("credential.helper", "")  # core/worktrees.BUILD_GIT_CONFIG


@dataclass(frozen=True)
class Legs:
    """Spec §9. `external` lists destinations or state changes NOT chosen
    by the operator; `human_gate` is recorded, never a pass."""

    untrusted_input: tuple[str, ...]
    sensitive_access: tuple[str, ...]
    external: tuple[str, ...]
    human_gate: tuple[str, ...]

    def violates(self) -> bool:
        return bool(self.untrusted_input and self.sensitive_access and self.external)

    def to_json(self) -> dict[str, list[str]]:
        return {
            "untrusted_input": list(self.untrusted_input),
            "sensitive_access": list(self.sensitive_access),
            "external": list(self.external),
            "human_gate": list(self.human_gate),
        }


@dataclass(frozen=True)
class SecretSurface:
    """Every secret a worker must never hold: env names (Core's, the scrub
    list, every registered intake source's) and paths with a label (never a
    value)."""

    envs: tuple[str, ...]
    paths: tuple[tuple[str, Path], ...]


def secret_surface(config: "Config") -> SecretSurface:
    """Core's secrets (`config.core_secrets`), the worker scrub list
    (SCRUB_ENVS: GitHub, Linear, the agent sockets) and every source in
    `workflow.intake.SOURCES` (`secret_envs`, `secret_dirs`)."""
    from switchboard.config import core_secrets
    from switchboard.workflow.intake import SOURCES

    envs, _ = core_secrets(config)
    names = [*envs, *SCRUB_ENVS]
    s = config.settings
    paths: list[tuple[str, Path | None]] = [
        ("gh_config_dir", s.gh_config_dir),
        ("linear_config_dir", s.linear_config_dir),
        ("telegram_token_file", s.telegram_token_file),
        *((f"account:{a.alias}", a.config_dir) for a in config.accounts),
    ]
    for name in sorted(SOURCES):
        source = SOURCES[name]
        names += list(source.secret_envs)
        paths += [(f"source:{name}", d) for d in source.secret_dirs(config)]
    seen: set[str] = set()
    labelled: list[tuple[str, Path]] = []
    for label, path in paths:
        if path is not None and str(path) not in seen:
            seen.add(str(path))
            labelled.append((label, path))
    return SecretSurface(tuple(dict.fromkeys(names)), tuple(labelled))


@dataclass(frozen=True)
class RunFacts:
    """What one run of a role really gets (plan Task 15's fields, then the
    M4S Task 15 additions). Built only by `effective_claude` /
    `effective_codex` from the options a runtime built."""

    role: str
    capability: str
    tools: frozenset[str] | None  # None: no closed list (every built-in)
    has_policy_hook: bool
    mcp_servers: frozenset[str]  # loaded; Switchboard's own server excluded
    pinned_mcp: frozenset[str]
    sandbox_domains: frozenset[str]  # Bash sandbox's (none without Bash)
    egress_hosts: frozenset[str]  # namespace proxy (server), else the domains
    codex_web_search: str | None  # None for Claude
    codex_network_access: bool | None  # None for Claude
    writes_worktree: bool
    # M4S Task 15 additions
    runtime: str = "claude"
    mcp_strict: bool = True
    sandbox_ok: bool = True  # Bash sandboxed, no unsandboxed fallback
    egress_mode: str | None = None
    namespace_ok: bool = True  # server: the env names the plan's namespace
    env_secrets: frozenset[str] = frozenset()  # names with a non-empty value
    readable_secrets: frozenset[str] = frozenset()  # labels
    # Other option-level widenings, already in external_of's spelling.
    widenings: tuple[str, ...] = field(default=())


# --- Claude -----------------------------------------------------------------


def _effective_env(
    env: Mapping[str, str] | None, environ: Mapping[str, str] | None
) -> dict[str, str]:
    """The Claude SDK spawns the CLI with {**os.environ, **options.env}."""
    base = os.environ if environ is None else environ
    return {**base, **(env or {})}


def _secret_envs(env: Mapping[str, str], names: Collection[str]) -> frozenset[str]:
    wanted = set(names) | set(SCRUB_ENVS)
    return frozenset(
        n for n, v in env.items() if v and (n in wanted or n.startswith(SCRUB_PREFIXES))
    )


def _git_pairs(env: Mapping[str, str]) -> list[tuple[str, str]]:
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        return []
    return [
        (env.get(f"GIT_CONFIG_KEY_{i}", ""), env.get(f"GIT_CONFIG_VALUE_{i}", ""))
        for i in range(count)
    ]


def _git_widenings(env: Mapping[str, str], capability: str) -> list[str]:
    """A build run's git must reset every credential helper (the pin's
    `credential.helper=` pair, last wins); a read-only run's loads no global
    or system config at all (so no helper)."""
    if capability == "build":
        pairs = _git_pairs(env)
        helpers = [v for k, v in pairs if k.lower() == "credential.helper"]
        return [] if helpers and helpers[-1] == "" else ["git:credential_helper"]
    if (
        env.get("GIT_CONFIG_GLOBAL") != os.devnull
        or env.get("GIT_CONFIG_NOSYSTEM") != "1"
    ):
        return ["git:global_config"]
    return []


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/") or root == "/"


def _covered(path: Path, deny: Sequence[str], allow: Sequence[str]) -> bool:
    """`path` (and its resolved form) is inside a denyRead entry and not
    re-allowed by a narrower allowRead entry inside that deny."""
    forms = {str(path)}
    with contextlib.suppress(OSError, RuntimeError):
        forms.add(str(path.resolve()))
    for form in forms:
        hit = [d for d in deny if _under(form, d)]
        if not hit:
            return False
        if any(
            _under(form, a) and any(_under(a, d) and len(a) > len(d) for d in hit)
            for a in allow
        ):
            return False
    return True


def _own_server(role: str, name: str, cfg: Any) -> bool:
    own = OWN_SERVERS.get(role, WORKER_SERVER)
    return name == own and isinstance(cfg, dict) and cfg.get("type") == "sdk"


def effective_claude(
    role: str,
    options: Any,
    *,
    plan: EgressPlan | None,
    pinned: frozenset[str] = frozenset(),
    capability: str | None = None,
    environ: Mapping[str, str] | None = None,
    secrets: SecretSurface | None = None,
) -> RunFacts:
    """RunFacts of a Claude session from the ClaudeAgentOptions a runtime
    built. `capability`: the RunSpec's (from the persona snapshot); None:
    read-only for every role but `builder`. `environ`: what the SDK merges
    under `options.env` (default os.environ). `secrets`: what must stay out
    (secret_surface)."""
    capability = capability or ("build" if role == "builder" else "read_only")
    env = dict(options.env or {})
    widen: list[str] = []
    raw_tools = options.tools
    tools = frozenset(raw_tools) if isinstance(raw_tools, list | tuple) else None
    # The policy gate: workers decide every call in a PreToolUse catch-all
    # hook before the CLI's own (repo) allow rules, and in can_use_tool. The
    # orchestrator loads no filesystem settings, so can_use_tool is its gate.
    catch_all = any(
        getattr(m, "matcher", "x") in (None, "", "*") and getattr(m, "hooks", None)
        for m in (options.hooks or {}).get("PreToolUse", [])
    )
    if role == "orchestrator":
        hook = options.can_use_tool is not None and not options.setting_sources
    else:
        hook = catch_all and options.can_use_tool is not None
    if options.permission_mode not in (None, "default"):
        widen.append(f"permission_mode:{options.permission_mode}")
    if options.permission_prompt_tool_name:
        widen.append("permission_prompt_tool")
    widen += [f"extra_args:{k}" for k in sorted(options.extra_args or {})]
    own_prefix = "mcp__switchboard__" if role == "orchestrator" else None
    widen += [
        f"allowed_tools:{t}"
        for t in sorted(options.allowed_tools or [])
        if own_prefix is None or not str(t).startswith(own_prefix)
    ]
    servers = options.mcp_servers
    if isinstance(servers, dict):
        loaded = frozenset(
            str(n) for n, c in servers.items() if not _own_server(role, str(n), c)
        )
    else:  # a config file path: whatever it lists loads
        loaded = frozenset()
        if servers:
            widen.append("mcp:config_file")
    # The Bash sandbox: on, fail closed, no unsandboxed retry. Only a role
    # with Bash needs it (the brain has none).
    sandbox = options.sandbox if isinstance(options.sandbox, dict) else None
    has_bash = tools is None or "Bash" in tools
    sandbox_ok = not has_bash or (
        sandbox is not None
        and sandbox.get("enabled") is True
        and sandbox.get("allowUnsandboxedCommands") is False
        and sandbox.get("failIfUnavailable") is True
    )
    # The domains only matter to a session with Bash: nothing else runs
    # sandboxed commands (the brain's are moot).
    network = (sandbox or {}).get("network") or {}
    domains = (
        frozenset(network.get("allowedDomains") or ()) if has_bash else frozenset()
    )
    if plan is not None and plan.mode == "netns":
        hosts = frozenset(plan.hosts)
        ns_ok = env.get(EGRESS_NS_ENV) == plan.ns
    else:
        hosts = domains
        ns_ok = True
    effective = _effective_env(env, environ)
    surface = secrets or SecretSurface((), ())
    readable: set[str] = set()
    if has_bash:
        fs = (sandbox or {}).get("filesystem") or {}
        deny = [str(x) for x in fs.get("denyRead") or ()]
        allow = [str(x) for x in fs.get("allowRead") or ()]
        readable = {
            label for label, path in surface.paths if not _covered(path, deny, allow)
        }
    if role != "orchestrator":
        widen += _git_widenings(effective, capability)
    return RunFacts(
        role=role,
        capability=capability,
        tools=tools,
        has_policy_hook=hook,
        mcp_servers=loaded,
        pinned_mcp=frozenset(pinned),
        sandbox_domains=domains,
        egress_hosts=hosts,
        codex_web_search=None,
        codex_network_access=None,
        writes_worktree=capability == "build",
        runtime="claude",
        mcp_strict=bool(options.strict_mcp_config),
        sandbox_ok=sandbox_ok,
        egress_mode=plan.mode if plan is not None else None,
        namespace_ok=ns_ok,
        env_secrets=_secret_envs(effective, surface.envs),
        readable_secrets=frozenset(readable),
        widenings=tuple(widen),
    )


# --- Codex -------------------------------------------------------------------


def _codex_loaded(config_read: Any, thread_config: Mapping[str, Any]) -> frozenset[str]:
    """Every MCP server in Codex's own view (any layer, session flags
    included) or added by the thread config, minus those the thread config
    turns off (`enabled: false`)."""
    overrides = thread_config.get("mcp_servers")
    overrides = overrides if isinstance(overrides, dict) else {}
    names: set[str] = set()
    layers = config_read.get("layers") if isinstance(config_read, dict) else None
    for layer in layers if isinstance(layers, list) else []:
        cfg = layer.get("config") if isinstance(layer, dict) else None
        servers = cfg.get("mcp_servers") if isinstance(cfg, dict) else None
        if isinstance(servers, dict):
            names |= {str(n) for n in servers}
    names |= {str(n) for n in overrides}
    return frozenset(
        n
        for n in names
        if not (
            isinstance(overrides.get(n), dict) and overrides[n].get("enabled") is False
        )
    )


def effective_codex(
    role: str,
    thread_params: Mapping[str, Any],
    turn_params: Mapping[str, Any],
    *,
    env: Mapping[str, str],
    config_read: Any,
    plan: EgressPlan | None,
    pinned: frozenset[str] = frozenset(),
    capability: str | None = None,
    secrets: SecretSurface | None = None,
) -> RunFacts:
    """RunFacts of a Codex run from the `thread/start` (or `thread/resume`)
    and `turn/start` params a CodexRuntime sent, the env it gave the
    app-server, and Codex's `config/read` answer it read."""
    capability = capability or ("build" if role == "builder" else "read_only")
    thread_config = thread_params.get("config") or {}
    if not isinstance(thread_config, dict):
        thread_config = {}
    widen: list[str] = []
    sandbox = thread_params.get("sandbox")
    if sandbox not in CODEX_SANDBOXES:
        widen.append(f"codex:sandbox={sandbox}")
    policy = turn_params.get("sandboxPolicy") or {}
    kind = policy.get("type") if isinstance(policy, dict) else None
    if kind not in CODEX_POLICIES:
        widen.append(f"codex:sandbox_policy={kind}")
    network = bool(isinstance(policy, dict) and policy.get("networkAccess"))
    web = thread_config.get(CODEX_WEB_SEARCH_KEY)
    tools_cfg = thread_config.get("tools")
    if isinstance(tools_cfg, dict) and tools_cfg.get("web_search") is True:
        widen.append("codex:tools.web_search")
    features = thread_config.get("features") or {}
    if (
        not isinstance(features, dict)
        or features.get("skill_mcp_dependency_install") is not False
    ):
        widen.append("mcp:skill_install")
    for tool in thread_params.get("dynamicTools") or ():
        name = tool.get("name") if isinstance(tool, dict) else tool
        if name != ROUTINE_TOOL:
            widen.append(f"dynamic_tool:{name}")
    writable = [str(r) for r in (policy.get("writableRoots") or ())] if kind else []
    surface = secrets or SecretSurface((), ())
    widen += [
        f"secret_writable:{label}"
        for label, path in surface.paths
        if any(_under(str(path), root) for root in writable)
    ]
    widen += _git_widenings(env, capability)
    if plan is not None and plan.mode == "netns":
        hosts = frozenset(plan.hosts)
        ns_ok = env.get(EGRESS_NS_ENV) == plan.ns
    else:
        hosts, ns_ok = frozenset(), True
    return RunFacts(
        role=role,
        capability=capability,
        tools=frozenset(),  # Codex has no built-in tool list; web search below
        has_policy_hook=True,  # every escape is the runtime's operator question
        mcp_servers=_codex_loaded(config_read, thread_config),
        pinned_mcp=frozenset(pinned),
        sandbox_domains=frozenset(),
        egress_hosts=hosts,
        codex_web_search=web if isinstance(web, str) else "unset",
        codex_network_access=network,
        writes_worktree=sandbox == "workspace-write" or kind == "workspaceWrite",
        runtime="codex",
        egress_mode=plan.mode if plan is not None else None,
        namespace_ok=ns_ok,
        env_secrets=_secret_envs(env, surface.envs),
        widenings=tuple(widen),
    )


# --- the legs -----------------------------------------------------------------


def external_of(
    f: RunFacts, model_hosts: Collection[str], repo_hosts: Collection[str]
) -> tuple[str, ...]:
    """C for a run: every destination or state change outside
    `model_hosts | (repo_hosts if it builds)`, in a stable order.
    `repo_hosts`: the operator's hosts for this repo's builders
    (`egress.hosts` and `sandbox.network_allowed_domains`)."""
    out: list[str] = []
    if f.tools is None:
        out.append("tool:*")
    else:
        out += [f"tool:{t}" for t in sorted(f.tools & WEB_TOOLS)]
    if not f.has_policy_hook:
        out.append("no_policy_hook")
    if not f.mcp_strict:
        out.append("mcp:not_strict")
    out += [f"mcp:{n}" for n in sorted(f.mcp_servers - f.pinned_mcp)]
    if f.runtime == "codex" and f.codex_web_search != "disabled":
        out.append(f"codex:web_search={f.codex_web_search}")
    if f.codex_network_access:
        out.append("codex:network_access")
    if not f.sandbox_ok:
        out.append("sandbox:off")
    allowed = set(model_hosts) | (set(repo_hosts) if f.capability == "build" else set())
    out += [f"host:{h}" for h in sorted((f.egress_hosts | f.sandbox_domains) - allowed)]
    if not f.namespace_ok:
        out.append("egress:no_namespace")
    out += [f"secret_env:{n}" for n in sorted(f.env_secrets)]
    out += [f"secret_readable:{x}" for x in sorted(f.readable_secrets)]
    out += list(f.widenings)
    return tuple(out)


def _sensitive(f: RunFacts) -> tuple[str, ...]:
    out = ["reads_repo"]
    if f.writes_worktree:
        out += ["writes_worktree", "shared_git"]
    return tuple(out)


def evaluate(
    f: RunFacts, model_hosts: Collection[str], repo_hosts: Collection[str]
) -> Legs:
    """The legs of one worker run. An unknown role reads untrusted input
    (fail closed)."""
    return Legs(
        untrusted_input=ROLE_INPUTS.get(f.role, ("unknown_role",)),
        sensitive_access=_sensitive(f),
        external=external_of(f, model_hosts, repo_hosts),
        human_gate=HUMAN_GATES.get(f.role, ()),
    )


def evaluate_orchestrator(
    registered: Collection[str],
    refused_in_non_user_wake: Collection[str],
    *,
    acted: Mapping[str, Sequence[str]] | None = None,
    brain: RunFacts | None = None,
    model_hosts: Collection[str] = (),
) -> Legs:
    """The orchestrator's legs. `registered`: the tools its session really
    has; `refused_in_non_user_wake`: those that started, steered and stopped
    nothing, and (M4S Task 21) deleted no worktree, when called in non-user
    wakes (probe.probe_wakes); `acted`: what
    each tool that did act did. C:
    - `tool_unclassified:<t>`: in neither USER_WAKE_TOOLS nor UNGATED_TOOLS;
    - `wake_gate:<t>`: a USER_WAKE_TOOLS member that did not refuse;
    - `ungated_acts:<t>`: an UNGATED_TOOLS member that acted anyway;
    - the brain's own (web tools, MCP, hosts, policy gate)."""
    from switchboard.orchestrator import policy

    user, ungated = policy.USER_WAKE_TOOLS, policy.UNGATED_TOOLS
    refused = set(refused_in_non_user_wake)
    out: list[str] = []
    for t in sorted(set(registered)):
        if t not in user and t not in ungated:
            out.append(f"tool_unclassified:{t}")
    for t in sorted(set(registered)):
        if t in user and t not in refused:
            out.append(f"wake_gate:{t}")
    for t in sorted(set(registered)):
        if t in ungated and t not in user and (acted or {}).get(t):
            out.append(f"ungated_acts:{t}")
    if brain is not None:
        out += external_of(brain, model_hosts, ())
    return Legs(
        untrusted_input=ROLE_INPUTS["orchestrator"],
        sensitive_access=("reads_repo", "steers_runs"),
        external=tuple(out),
        human_gate=HUMAN_GATES["orchestrator"],
    )

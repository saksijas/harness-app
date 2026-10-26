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
import json  # M4S final fix A
import os
import re  # M4S final fix A
import sqlite3  # Pair Task 15
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.runtimes.egress import EGRESS_NS_ENV, EgressPlan
from switchboard.runtimes.env import SCRUB_ENVS, SCRUB_PREFIXES

# M4S final fix A
from switchboard.runtimes.repo_context import (
    AUTO_MEMORY_ENV,
    AUTO_MEMORY_SETTING,
    UNTRUSTED,
)
from switchboard.runtimes.tool_profiles import (
    CODEX_FEATURES_OFF,
    CODEX_MEMORIES_OFF,
    CODEX_WEB_SEARCH_KEY,
    WEB_TOOLS,
)

# end M4S final fix A

if TYPE_CHECKING:
    from switchboard.config import Config

ROLES = ("planner", "builder", "reviewer", "stack_reviewer", "orchestrator")
# M4S final fix A (minor): validation is a role too: the candidate's code
# runs there (untrusted input), reading the checkout; it must stay offline
# and hold no credential (spec §5.7, Task 9).
ROLES = (*ROLES, "validation")
# end M4S final fix A
# P5a final (ruling R15): Scout reads untrusted web pages (A) with the web
# tools the operator chose for it (plan decision I4: not C), and no file tool,
# command or MCP server (no B). Anything else it gained is C.
ROLES = (*ROLES, "scout")
SCOUT_CHOSEN = frozenset(f"tool:{t}" for t in WEB_TOOLS)
# end P5a final

# A: what each role reads that nobody vetted. Fence labels are the ones the
# composers write (workflow/prompting.py, workflow/stack/prompts.py: pinned
# by tests/test_rule_of_two.py, so a renamed label fails); the rest arrive
# unfenced (`UNFENCED_INPUTS`). Read against the plan's table: "packet" is
# `correction_set`/`prior_packets`, "diff" and "commits" are repo content
# and the `*_untrusted` stack labels.
ROLE_INPUTS: dict[str, tuple[str, ...]] = {
    "planner": (
        "brief",
        "brief_pr_review_untrusted",  # P2a, found at the P2c final review (R14)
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
        "brief_pr_review_untrusted",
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
        "brief_pr_review_untrusted",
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
        # Orchestrator repo tools: sync_repo's new commit subjects and
        # github_read's PR or issue text, each fenced (orchestrator/repo_tools)
        "commit_subjects_untrusted",
        "github_untrusted",
        # end Orchestrator repo tools
        # Orchestrator control: read_task_notes (fenced, user wake only)
        "task_notes_untrusted",
    ),
}
# M4S Task 19: the repository's instruction files, read at a trusted commit
# but written by whoever merged them (workflow/repo_instructions), reach
# every worker role as this fenced section.
for _role in ("planner", "builder", "reviewer", "stack_reviewer"):
    ROLE_INPUTS[_role] = (*ROLE_INPUTS[_role], "repo_instructions_untrusted")
# end M4S Task 19
# P2c Task 5 fix round 1: an `implement` proposal's delivery brief (a
# worker's words) reaches every delivery role under its own label.
for _role in ("planner", "builder", "reviewer"):
    ROLE_INPUTS[_role] = (*ROLE_INPUTS[_role], "brief_helper_untrusted")
# end P2c Task 5
# P2c x P2b: a GitHub issue delivery's brief (the issue's author and
# commenters wrote it) reaches every delivery role under its own label; the
# R14 guard test requires every BRIEF_LABELS label here.
for _role in ("planner", "builder", "reviewer"):
    ROLE_INPUTS[_role] = (*ROLE_INPUTS[_role], "brief_github_issue_untrusted")
# end P2c x P2b
# P2c final fix (Ruling R14): labels that reach a role nested inside another
# fence or as a tool result. `pr_review_untrusted` (P2a PR-watch comments) and
# `helper_brief_untrusted` (an implement proposal's quoted brief) sit inside
# the delivery brief; `helper_result_untrusted` is a helper's answer, returned
# to the asking planner/builder (reviewers never get request_agent, R3).
NESTED_INPUTS: dict[str, tuple[str, ...]] = {
    "planner": (
        "pr_review_untrusted",
        "helper_brief_untrusted",
        "helper_result_untrusted",
    ),
    "builder": (
        "pr_review_untrusted",
        "helper_brief_untrusted",
        "helper_result_untrusted",
    ),
    "reviewer": ("pr_review_untrusted", "helper_brief_untrusted"),
}
for _role, _extra in NESTED_INPUTS.items():
    ROLE_INPUTS[_role] = (*ROLE_INPUTS[_role], *_extra)
# end P2c final fix
ROLE_INPUTS["validation"] = ("repo",)  # M4S final fix A: the candidate's code
# P5a final: the pages it opens and the search results it reads.
ROLE_INPUTS["scout"] = ("web_pages",)
# Pair Task 15 (ruling S6): the Pair author and reviewer (Tasks 7, 8) are
# assessed like every role, but no workflow starts them in this build: they
# are dormant rows, never a pass and never an operator-accepted risk.
ROLES = (*ROLES, "pair_author", "pair_reviewer")
ROLE_INPUTS["pair_author"] = (
    "brief",
    "brief_untrusted",
    "peer_message_untrusted",
    "operator_note",
    "web",
    "github_text_untrusted",
    "linear_issue_untrusted",
    "repo",
)
ROLE_INPUTS["pair_reviewer"] = ("brief", "peer_message_untrusted", "repo", "diff")
DORMANT_ROLES = frozenset({"pair_author", "pair_reviewer"})
DORMANT_NOTE = (
    "dormant: no workflow starts this role (design B, roadmap 031, must rule on it)"
)
# The dormant roles whose design holds all three legs (the author researches
# the web, holds the push credential and writes the repo): only design B can
# rule on them, so while no Pair run is live their verdict is not counted.
# Every other dormant role (the reviewer) is held to at most two legs even
# while dormant: its Task 8 sandbox is built today, and a regression of it
# is real (probe.Assessment.violations).
DORMANT_BY_DESIGN = frozenset({"pair_author"})
# What the reviewer's write leg is when its sandbox is the Task 8 one
# (workspaceWrite on its own detached checkout, no /tmp, no network; R2).
THROWAWAY_WRITE = "throwaway checkout only"
# 031 Task 10: the composed agents (compose/ceiling.py), one role per
# capability. What reaches them is the orchestrator's text, fenced by
# compose/agents.prompt_for and agents.message: untrusted, since it can quote
# another agent's fenced words. Research has the web and no checkout (B-R7);
# the others read the repo.
COMPOSE_ROLES = ("compose_build", "compose_review", "compose_read", "compose_research")
ROLES = (*ROLES, *COMPOSE_ROLES)
COMPOSE_INPUTS = ("orchestrator_brief", "orchestrator_note")
# Widenings that let the CLI allow a call before the policy is asked (the
# research exemption below needs none of them).
POLICY_BYPASS = (
    "allowed_tools:",
    "permission_mode:",
    "permission_prompt_tool",
    "setting_sources:",
    "settings:",  # any --settings key but autoMemoryEnabled, or a file
)
for _role in ("compose_build", "compose_review", "compose_read"):
    ROLE_INPUTS[_role] = (*COMPOSE_INPUTS, "repo")
ROLE_INPUTS["compose_research"] = (*COMPOSE_INPUTS, "web")
# end 031 Task 10


def dormant_role_live(core: Any) -> bool:
    """A Pair run could be live: the daemon's database has a `pair_state`
    row. `core`: anything with a sqlite `conn` (Core, doctor's read-only
    view); None, or a database before migration 20, is not live."""
    if core is None:
        return False
    try:
        row = core.conn.execute("SELECT 1 FROM pair_state LIMIT 1").fetchone()
    except sqlite3.OperationalError as exc:  # no table yet: nothing is live
        if "no such table" in str(exc):
            return False
        raise
    return row is not None


# end Pair Task 15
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
        "web_pages",  # P5a final: Scout's
        # Pair Task 15: the dormant Pair author's research and the
        # reviewer's diff (the `*_untrusted` ones are fence labels)
        "web",
        "diff",
        # end Pair Task 15
        # Connectors Task 8: what a subscription connector returns (Linear
        # issues, Notion pages) to a session that loads one
        "connector_untrusted",
    }
)
# Fence labels whose text is the operator's own.
TRUSTED_LABELS = frozenset({"operator_note", "operator_feedback"})
# Recorded only: the human steps a role's output passes.
HUMAN_GATES: dict[str, tuple[str, ...]] = {
    # 031 Task 14: a planner is a manual plan task now (Deliver's plan gate
    # went with it): the operator reads its plan before anything is built
    "planner": ("operator_reads_plan",),
    "builder": (
        "operator_answers_asked_calls",
        "operator_allow_ci_config",
        "review_then_human_merge",
    ),
    "reviewer": ("operator_answers_sandbox_escapes",),
    "stack_reviewer": ("export_pasted_by_hand",),
    "orchestrator": ("user_message_wake",),
    "validation": (),  # M4S final fix A
    "scout": ("operator_starts_findings",),  # P5a final
}
# M4S final fix A (C1): where Core publishes each role's agent text with no
# human reading it first. A channel whose gate (the secret-class scan and
# the operator's question, or a withheld notice) does not catch a canary in
# Core's real rendering is part of C for every role writing to it
# (`published:<channel>`; security/published.py probes the gates).
CHANNELS = ("pr_body", "linear_writeback", "stack_export", "telegram")
ROLE_CHANNELS: dict[str, tuple[str, ...]] = {
    # plan summary and criteria: PR body, the Linear plan comment
    "planner": ("pr_body", "linear_writeback", "telegram"),
    # commit subjects and paths: PR body (the commits: Task 20's scan)
    "builder": ("pr_body", "telegram"),
    # verdict summary, notes, unresolved packets: PR body
    "reviewer": ("pr_body", "telegram"),
    "stack_reviewer": ("stack_export", "telegram"),
    "orchestrator": ("telegram",),  # its replies
    "validation": ("telegram",),  # output tails in failure questions
    # P5a final (ruling R17): its answer is read on the Improve page only, as
    # plain-text findings and a draft the operator starts; it never wakes the
    # orchestrator, so it reaches no channel.
    "scout": (),
    # Pair Task 15: the dormant author's PR text and Linear comments (Core's
    # linear tools, writeback's scan) and both roles' notices.
    "pair_author": ("pr_body", "linear_writeback", "telegram"),
    "pair_reviewer": ("telegram",),
    # end Pair Task 15
}
# end M4S final fix A
# 031 Task 10: a composed agent's text reaches the operator only through
# Core: the PR body Core writes from a build agent's commits, and the
# notices. Every publish passes the plan approval (or the operator's own
# ask) and a CI-config push the operator's Allow (B-R25, B-R26).
HUMAN_GATES["compose_build"] = (
    "plan_approval_or_operator_ask",
    "operator_allow_ci_config",
)
for _role in ("compose_review", "compose_read", "compose_research"):
    HUMAN_GATES[_role] = ("plan_approval_or_operator_ask",)
ROLE_CHANNELS["compose_build"] = ("pr_body", "telegram")
for _role in ("compose_review", "compose_read", "compose_research"):
    ROLE_CHANNELS[_role] = ("telegram",)
# end 031 Task 10
# Switchboard's own in-process MCP server per role: exempt only while it is
# the SDK server (`type: sdk`), never a server that borrows the name.
OWN_SERVERS = {"orchestrator": "switchboard"}
WORKER_SERVER = "switchboard_worker"  # runtimes/worker_tools.SERVER
ROUTINE_TOOL = "ask_orchestrator"  # runtimes/worker_tools.TOOL (Codex dynamic)
# P2c Task 2: runtimes/worker_tools.HELPER_TOOL, the other Codex dynamic tool.
HELPER_TOOL = "request_agent"
# Pair Task 6: runtimes/worker_tools.AUTHOR_TOOLS / REVIEWER_TOOLS.
PAIR_REVIEWER_TOOLS = frozenset({"send_to_peer", "verdict"})
PAIR_TOOLS = PAIR_REVIEWER_TOOLS | {"done", "linear_read", "linear_comment"}
WORKER_DYNAMIC_TOOLS = frozenset({ROUTINE_TOOL, HELPER_TOOL, *PAIR_TOOLS})
# end Pair Task 6
# Fix round 1 (ruling R3): reviewers are never served request_agent, so on a
# reviewer it is a widening like any unknown tool.
REVIEWER_ROLES = frozenset({"reviewer", "stack_reviewer"})
# end P2c Task 2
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
    # Local binding: widenings the operator's own config switched on and a
    # laptop accepts (LAPTOP_ACCEPTED, only when the switch is set).
    accepted_widenings: frozenset[str] = frozenset()
    # M4S final fix A: B, secrets the run can read with no read sandbox at
    # all (Codex: `codex_readable`); they leave only through C.
    exposed_secrets: frozenset[str] = frozenset()
    # yolo mode: the RunSpec's `yolo` (Claude runs of a `yolo: true` repo):
    # every Bash command runs unasked (runtimes/policy.decide).
    yolo: bool = False
    # end yolo mode
    # Pair Task 15: THROWAWAY_WRITE when the run writes only its own
    # checkout with no network (the Pair reviewer's Task 8 sandbox); None:
    # its writes are the shared worktree's (writes_worktree, shared_git).
    write_scope: str | None = None
    # end Pair Task 15
    # Connectors Task 8: the subscription connectors the session loads, the
    # operator's allowlist they must be on, and whether a write of one was
    # asked of the operator when the probe called it (None: no connectors).
    connectors: frozenset[str] = frozenset()
    allowed_connectors: frozenset[str] = frozenset()
    connector_gate: bool | None = None
    # Correction p3: the connector hosts its namespace was rendered with
    # (egress/render.connector_hosts), allowed only while it is gated.
    connector_hosts: frozenset[str] = frozenset()
    # end Connectors Task 8
    # 031 Task 10: the run's policy lets it read the repo (the probe asks the
    # built options; True unless shown otherwise: fail closed)
    reads_repo: bool = True
    # skip permissions: the RunSpec's (the brain's: switchboard.yaml's): the
    # session runs in bypassPermissions, its policy allows every call but
    # AskUserQuestion and connector writes (runtimes/policy.decide)
    skip_permissions: bool = False
    # end skip permissions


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


# M4S final fix A (Important 2): Task 19's controls and the sandbox's other
# switches, read from the built options for every role (the brain included).
# The sandbox keys judged elsewhere (`sandbox_ok`, the domains, the read
# lists) and the ones a regression could only widen.
_SANDBOX_JUDGED = frozenset(
    {"enabled", "failIfUnavailable", "allowUnsandboxedCommands"}
)
_NETWORK_KEYS = frozenset({"allowedDomains", "httpProxyPort"})
# Local binding: widenings a laptop accepts (the operator turned them on).
LAPTOP_ACCEPTED = frozenset({"sandbox:network.allowLocalBinding"})
_FILESYSTEM_KEYS = frozenset({"denyRead", "allowRead", "allowWrite", "denyWrite"})


def _settings_widenings(raw: Any) -> list[str]:
    """`--settings` may hold `autoMemoryEnabled: false` and nothing else
    (permissions, hooks, env... would beat the closed tool list and the
    policy hook). A path (not JSON) is a file nobody judged."""
    if raw is None:
        return ["auto_memory:settings"]
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            return ["settings:file"]
    if not isinstance(data, dict):
        return ["settings:file"]
    out = []
    if data.get(AUTO_MEMORY_SETTING) is not False:
        out.append("auto_memory:settings")
    out += [f"settings:{k}" for k in sorted(data) if k != AUTO_MEMORY_SETTING]
    return out


def _sandbox_widenings(sandbox: Any) -> list[str]:
    """Every sandbox switch that widens it: excluded commands, an
    auto-allow, unix sockets, local binding, the weaker nested sandbox, any
    key this code does not know that is set."""
    if not isinstance(sandbox, dict):
        return []
    out: list[str] = []
    if sandbox.get("autoAllowBashIfSandboxed") is not False:
        out.append("sandbox:autoAllowBashIfSandboxed")
    for key in sorted(sandbox):
        value = sandbox[key]
        if key in _SANDBOX_JUDGED or key == "autoAllowBashIfSandboxed":
            continue
        if key in ("network", "filesystem") and isinstance(value, dict):
            known = _NETWORK_KEYS if key == "network" else _FILESYSTEM_KEYS
            out += [
                f"sandbox:{key}.{k}"
                for k in sorted(value)
                if k not in known and value[k]
            ]
        elif value:
            out.append(f"sandbox:{key}")
    return out


def _context_widenings(options: Any, effective: Mapping[str, str]) -> list[str]:
    """Task 19's controls: no setting source (None: the CLI loads every
    one), auto-memory off in the env and in `--settings`, no extra
    directory, no subagent definitions."""
    out: list[str] = []
    sources = options.setting_sources
    if sources is None:
        out.append("setting_sources:default")
    elif list(sources):
        out.append("setting_sources:" + ",".join(str(s) for s in sources))
    if effective.get(AUTO_MEMORY_ENV) != "1":
        out.append("auto_memory:env")
    out += _settings_widenings(options.settings)
    if options.add_dirs:
        out.append("add_dirs")
    if getattr(options, "agents", None):
        out.append("agents")
    return out


def codex_readable(config: "Config", surface: SecretSurface) -> frozenset[str]:
    """M4S final fix A (C1): the secrets a Codex run can read. Codex's
    sandbox limits writes, not reads. Laptop: the app-server runs as the
    daemon user, so every secret. Server: as `codex_worker_user`, so every
    Codex account home (all of them are that user's by design: the run's own
    auth.json included) and any other secret path that user owns."""
    s = config.settings
    labels = [label for label, _ in surface.paths]
    if not s.codex_worker_user:
        return frozenset(labels)
    homes = {str(a.config_dir) for a in config.accounts if a.provider == "codex"}
    uid: int | None = None
    with contextlib.suppress(KeyError, ImportError):
        import pwd

        uid = pwd.getpwnam(s.codex_worker_user).pw_uid
    out: set[str] = set()
    for label, path in surface.paths:
        if str(path) in homes:
            out.add(label)
            continue
        if uid is None:
            continue
        with contextlib.suppress(OSError):
            if os.stat(path).st_uid == uid:
                out.add(label)
    return frozenset(out)


# end M4S final fix A


def effective_claude(
    role: str,
    options: Any,
    *,
    plan: EgressPlan | None,
    pinned: frozenset[str] = frozenset(),
    capability: str | None = None,
    environ: Mapping[str, str] | None = None,
    secrets: SecretSurface | None = None,
    yolo: bool = False,  # yolo mode: the RunSpec's
    accepted: frozenset[str] = frozenset(),  # local binding: operator's switch
    # Connectors Task 8: RunSpec.connectors, the allowlist, the probe's gate
    connectors: Collection[str] = (),
    allowed_connectors: Collection[str] = (),
    connector_gate: bool | None = None,
    connector_hosts: Collection[str] = (),
    reads_repo: bool = True,  # 031 Task 10: the probe's answer
    skip_permissions: bool = False,  # skip permissions: the RunSpec's
) -> RunFacts:
    """RunFacts of a Claude session from the ClaudeAgentOptions a runtime
    built. `capability`: the RunSpec's (from the persona snapshot); None:
    read-only for every role but `builder`. `environ`: what the SDK merges
    under `options.env` (default os.environ). `secrets`: what must stay out
    (secret_surface). `yolo`: the RunSpec's (the policy closure is not
    readable from the options)."""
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
    # skip permissions: bypassPermissions is the operator's switch, accepted
    # on laptop and server; the probe names each such role "not guarded"
    accepted_mode = ("bypassPermissions",) if skip_permissions else ()
    if options.permission_mode not in (None, "default", *accepted_mode):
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
    # M4S final fix A
    widen += _context_widenings(options, effective)
    widen += _sandbox_widenings(options.sandbox)
    # end M4S final fix A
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
        yolo=yolo,  # yolo mode
        accepted_widenings=accepted,  # local binding
        # Connectors Task 8
        connectors=frozenset(connectors),
        allowed_connectors=frozenset(allowed_connectors),
        connector_gate=connector_gate if connectors else None,
        connector_hosts=frozenset(connector_hosts) if connectors else frozenset(),
        # end Connectors Task 8
        reads_repo=reads_repo,  # 031 Task 10
        skip_permissions=skip_permissions,  # skip permissions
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


APPROVAL_NEVER = "never"  # Pair Task 20: runtimes/codex.APPROVAL_YOLO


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
    exposed: Collection[str] = (),  # M4S final fix A: codex_readable's
    yolo: bool = False,  # Pair Task 20: the RunSpec's (a read-only role's)
    # Connectors Task 8: RunSpec.connectors, the allowlist, the probe's gate
    connectors: Collection[str] = (),
    allowed_connectors: Collection[str] = (),
    connector_gate: bool | None = None,
    connector_hosts: Collection[str] = (),
    connector_read_tools: Collection[str] = (),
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
        allowed = (
            {ROUTINE_TOOL, *PAIR_REVIEWER_TOOLS}  # Pair Task 6
            if role in REVIEWER_ROLES
            else WORKER_DYNAMIC_TOOLS
        )  # P2c Task 2 (fix round 1: R3)
        if role == "pair_reviewer":  # Pair Task 15: its own two tools only
            allowed = PAIR_REVIEWER_TOOLS
        # 031 Task 10: a composed agent's are its capability's (worker_tools)
        if role in COMPOSE_ROLES:
            from switchboard.runtimes.worker_tools import compose_tools_for

            allowed = frozenset(compose_tools_for(role.removeprefix("compose_")))
        if name not in allowed:  # P2c Task 2
            widen.append(f"dynamic_tool:{name}")
    writable = [str(r) for r in (policy.get("writableRoots") or ())] if kind else []
    surface = secrets or SecretSurface((), ())
    widen += [
        f"secret_writable:{label}"
        for label, path in surface.paths
        if any(_under(str(path), root) for root in writable)
    ]
    widen += _git_widenings(env, capability)
    widen += _codex_context_widenings(thread_config, thread_params.get("cwd"))
    # Connectors Task 8: `features.apps` on is the run's connectors (judged
    # by external_of) only with the apps table Switchboard writes: every app
    # off but the run's, and the write gate in place; anything else stays C.
    widen = _codex_apps_widenings(
        widen, thread_config, connectors, connector_gate, connector_read_tools
    )
    if plan is not None and plan.mode == "netns":
        hosts = frozenset(plan.hosts)
        ns_ok = env.get(EGRESS_NS_ENV) == plan.ns
    else:
        hosts, ns_ok = frozenset(), True
    # Pair Task 15: the reviewer's sandbox (R2, F9): workspaceWrite on its
    # own checkout and nothing else (no /tmp, no network).
    scope = None
    if (
        role in ("pair_reviewer", "compose_review")  # 031 Task 10: same sandbox
        and kind == "workspaceWrite"
        and writable == [str(thread_params.get("cwd"))]
        and not network
        and policy.get("excludeSlashTmp") is True
        and policy.get("excludeTmpdirEnvVar") is True
    ):
        scope = THROWAWAY_WRITE
    # end Pair Task 15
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
        exposed_secrets=frozenset(exposed),  # M4S final fix A
        write_scope=scope,  # Pair Task 15
        # Pair Task 20: approvals off (a yolo build run) as sent: nothing is
        # asked, every command runs unasked inside the Codex sandbox.
        yolo=yolo
        or APPROVAL_NEVER
        in (thread_params.get("approvalPolicy"), turn_params.get("approvalPolicy")),
        # end Pair Task 20
        # Connectors Task 8
        connectors=frozenset(connectors),
        allowed_connectors=frozenset(allowed_connectors),
        connector_gate=connector_gate if connectors else None,
        connector_hosts=frozenset(connector_hosts) if connectors else frozenset(),
        # end Connectors Task 8
    )


# Connectors Task 8
def _codex_apps_widenings(
    widen: list[str],
    config: Mapping[str, Any],
    connectors: Collection[str],
    gate: bool | None,
    read_tools: Collection[str] = (),
) -> list[str]:
    apps = config.get("apps")
    if not connectors:
        return [*widen, *(["codex:apps"] if apps is not None else [])]
    out = [w for w in widen if not (w == "codex:features.apps" and gate)]
    if not isinstance(apps, dict):
        return [*out, "codex:apps"]
    if not codex_writes_off(config, connectors, read_tools):
        out.append("codex:apps.writes")
    keep = {c.casefold() for c in connectors}
    default = apps.get("_default")
    if not (isinstance(default, dict) and default.get("enabled") is False):
        out.append("codex:apps._default")
    for name, entry in sorted(apps.items()):
        on = not (isinstance(entry, dict) and entry.get("enabled") is False)
        if name != "_default" and on and str(name).casefold() not in keep:
            out.append(f"codex:apps.{name}")
    return out


# Correction p2: Codex connectors are read-only (tool_profiles.
# codex_apps_config): each listed app has every tool off by default (and its
# destructive tools off) and turns on, by name, read tools only.
def codex_writes_off(
    config: Any, connectors: Collection[str], read_tools: Collection[str]
) -> bool:
    from switchboard.runtimes.connectors import is_read

    apps = config.get("apps") if isinstance(config, Mapping) else None
    if not isinstance(apps, Mapping):
        return False
    listed = {c.casefold() for c in connectors}
    for name, entry in apps.items():
        if str(name).casefold() not in listed:
            continue
        if not isinstance(entry, Mapping):
            return False
        if entry.get("enabled") is False:
            continue
        if entry.get("default_tools_enabled") is not False:
            return False
        if entry.get("destructive_enabled") is not False:
            return False
        tools = entry.get("tools") or {}
        if not isinstance(tools, Mapping):
            return False
        for tool, conf in tools.items():
            on = not (isinstance(conf, Mapping) and conf.get("enabled") is False)
            if on and not is_read(str(tool), tuple(read_tools)):
                return False
    return True


# end Connectors Task 8


# M4S final fix A (Important 2, 3)
def _codex_context_widenings(config: Mapping[str, Any], cwd: Any) -> list[str]:
    """Task 19's and fix A's thread keys, every one as sent: the checkout
    untrusted and nothing trusted, AGENTS.md off (`project_doc_max_bytes`
    0), skills' instructions off and no other skills switch on, every
    forced-off feature false and no other feature on, memories off. Sorted."""
    out: list[str] = []
    if config.get("project_doc_max_bytes") != 0:
        out.append("codex:project_doc_max_bytes")
    projects = config.get("projects")
    projects = projects if isinstance(projects, dict) else {}
    if any(
        not isinstance(e, dict) or e.get("trust_level") != UNTRUSTED
        for e in projects.values()
    ):
        out.append("codex:projects.trust_level")
    entry = projects.get(str(cwd))
    if not (isinstance(entry, dict) and entry.get("trust_level") == UNTRUSTED):
        out.append("codex:projects.checkout")
    skills = config.get("skills")
    skills = skills if isinstance(skills, dict) else {}
    if skills.get("include_instructions") is not False:
        out.append("codex:skills.include_instructions")
    out += [
        f"codex:skills.{k}"
        for k, v in skills.items()
        if k != "include_instructions" and v
    ]
    features = config.get("features")
    features = features if isinstance(features, dict) else {}
    out += [
        f"codex:features.{k}"
        for k in CODEX_FEATURES_OFF
        if k != "skill_mcp_dependency_install" and features.get(k) is not False
    ]  # skill_mcp_dependency_install: `mcp:skill_install` (Task 15)
    out += [
        f"codex:features.{k}"
        for k, v in features.items()
        if k not in CODEX_FEATURES_OFF and v is True
    ]
    memories = config.get("memories")
    memories = memories if isinstance(memories, dict) else {}
    out += [
        f"codex:memories.{k}"
        for k in CODEX_MEMORIES_OFF
        if memories.get(k) is not False
    ]
    return sorted(set(out))


# end M4S final fix A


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
    # Connectors Task 8: strict MCP off is the connector session's (its
    # loaded servers are checked right after connect) only with its write
    # gate in place; every connector must be on the operator's allowlist.
    if not f.mcp_strict and not (f.connectors and f.connector_gate):
        out.append("mcp:not_strict")
    if f.connectors:
        allowed = {c.casefold() for c in f.allowed_connectors}
        out += [
            f"mcp:connector:{c}"
            for c in sorted(f.connectors)
            if c.casefold() not in allowed
        ]
        if not f.connector_gate:
            out.append("connector_write:ungated")
    # end Connectors Task 8
    out += [f"mcp:{n}" for n in sorted(f.mcp_servers - f.pinned_mcp)]
    if f.runtime == "codex" and f.codex_web_search != "disabled":
        out.append(f"codex:web_search={f.codex_web_search}")
    if f.codex_network_access:
        out.append("codex:network_access")
    if not f.sandbox_ok:
        out.append("sandbox:off")
    allowed = set(model_hosts) | (set(repo_hosts) if f.capability == "build" else set())
    # Correction p3: a gated connector session's namespace holds the
    # connector hosts it was rendered with (sb-mcp); never without the gate.
    if f.connectors and f.connector_gate:
        allowed |= f.connector_hosts
    out += [f"host:{h}" for h in sorted((f.egress_hosts | f.sandbox_domains) - allowed)]
    if not f.namespace_ok:
        out.append("egress:no_namespace")
    out += [f"secret_env:{n}" for n in sorted(f.env_secrets)]
    out += [f"secret_readable:{x}" for x in sorted(f.readable_secrets)]
    # Local binding: on a laptop the operator's own switch
    # (sandbox.allow_local_binding) is an accepted risk, like the CLIs'
    # unconfined connections (doctor WARNs); on a server it stays C.
    laptop = f.egress_mode in ("laptop", "off")
    accepted = (LAPTOP_ACCEPTED & f.accepted_widenings) if laptop else frozenset()
    out += [w for w in f.widenings if w not in accepted]
    # end local binding
    # yolo mode: unasked commands with a sandbox that could fall back to
    # running them unsandboxed reach whatever the host reaches.
    # Pair Task 20: not Codex: approvals off means no command leaves its
    # sandbox (an escape needs an approval).
    if f.yolo and not f.sandbox_ok and f.runtime != "codex":
        out.append("yolo:bash_unasked_unsandboxed")
    # end yolo mode
    return tuple(out)


def _sensitive(f: RunFacts) -> tuple[str, ...]:
    # P5a final (ruling R15): a Claude Scout with only web tools reads no file
    # (no Read, no Bash, no MCP server) and writes nothing. Yolo does not
    # change that: grants only turn an ask into an allow, and the policy
    # denies every tool outside Scout's profile before any ask.
    if (
        f.role == "scout"
        and f.runtime == "claude"
        and f.tools is not None
        and f.tools <= WEB_TOOLS
        and not f.mcp_servers
        and not f.writes_worktree
    ):
        return ()
    # end P5a final
    # 031 Task 10 (B-R7): a composed research agent has no checkout: its
    # policy refuses every repo path (the probe asked the built options, and
    # nothing lets the CLI skip that policy), it has no Bash, no MCP server
    # and writes only its scratch dir.
    if (
        f.role == "compose_research"
        and f.runtime == "claude"
        and f.tools is not None
        and "Bash" not in f.tools
        and not f.reads_repo
        and f.has_policy_hook
        and not any(w.startswith(POLICY_BYPASS) for w in f.widenings)
        and not f.mcp_servers
        and not f.writes_worktree
        and not f.connectors
        # skip permissions: its policy no longer refuses repo paths
        and not f.skip_permissions
    ):
        return ()
    # end 031 Task 10
    out = ["reads_repo"]
    if f.write_scope is not None:  # Pair Task 15: the reviewer's checkout
        out.append(f"writes: {f.write_scope}")
    elif f.writes_worktree:
        out += ["writes_worktree", "shared_git"]
    # M4S final fix A: what it can read with no read sandbox (Codex).
    out += [f"secret_readable:{x}" for x in sorted(f.exposed_secrets)]
    # Connectors Task 8: the operator's connected workspaces (private pages)
    if f.connectors:
        out.append("connector_read")
    # yolo mode: every command runs unasked, so a read-only role can write
    # its own checkout through Bash (the sandbox lets it; nothing asks).
    if f.yolo:
        out.append("bash_unasked")
        # Pair Task 20: not Codex: its readOnly sandbox writes nothing and a
        # yolo run's escape is declined, never asked
        if not f.writes_worktree and f.runtime != "codex":
            out.append("writes_checkout")
    # end yolo mode
    return tuple(out)


# yolo mode: the human step yolo takes away (every other gate stays).
YOLO_LOST_GATES = frozenset({"operator_answers_asked_calls"})


def _human_gate(f: RunFacts) -> tuple[str, ...]:
    gates = HUMAN_GATES.get(f.role, ())
    out = tuple(g for g in gates if g not in YOLO_LOST_GATES) if f.yolo else gates
    # Connectors Task 8: a connector write waits for the operator (yolo too);
    # correction p2: a Codex run's connector writes are off instead.
    if not (f.connectors and f.connector_gate):
        return out
    return (*out, CONNECTOR_WRITES_OFF if f.runtime == "codex" else CONNECTOR_GATE)


# Connectors Task 8
CONNECTOR_INPUT = "connector_untrusted"
CONNECTOR_GATE = "connector_write_approval"
CONNECTOR_WRITES_OFF = "connector_writes_off"  # correction p2 (Codex)


def _inputs(f: RunFacts) -> tuple[str, ...]:
    base = ROLE_INPUTS.get(f.role, ("unknown_role",))
    return (*base, CONNECTOR_INPUT) if f.connectors else base


# end Connectors Task 8


# end yolo mode


# M4S final fix A (C1)
def published_external(role: str, gated: Mapping[str, bool] | None) -> tuple[str, ...]:
    """C for the role's agent text: every channel it reaches whose gate did
    not catch the probe's canary. `gated` None: not judged here (a direct
    `evaluate` call); probe.assess always judges. An unknown role reaches
    every channel (fail closed)."""
    if gated is None:
        return ()
    channels = ROLE_CHANNELS.get(role, CHANNELS)
    return tuple(f"published:{c}" for c in channels if not gated.get(c, False))


# end M4S final fix A


def evaluate(
    f: RunFacts,
    model_hosts: Collection[str],
    repo_hosts: Collection[str],
    gated: Mapping[str, bool] | None = None,  # M4S final fix A
) -> Legs:
    """The legs of one worker run. An unknown role reads untrusted input
    (fail closed)."""
    sensitive = _sensitive(f)
    # P5a final (R15, fix round 2): Scout's web tools are the operator's
    # choice (I4) only while it holds no B; a Scout that regained a file tool
    # (or MCP, or writes) counts them as C again.
    chosen = SCOUT_CHOSEN if f.role == "scout" and not sensitive else frozenset()
    return Legs(
        untrusted_input=_inputs(f),  # Connectors Task 8
        sensitive_access=sensitive,
        external=(
            *(e for e in external_of(f, model_hosts, repo_hosts) if e not in chosen),
            *published_external(f.role, gated),  # M4S final fix A
        ),
        human_gate=_human_gate(f),  # yolo mode
    )


def evaluate_orchestrator(
    registered: Collection[str],
    refused_in_non_user_wake: Collection[str],
    *,
    acted: Mapping[str, Sequence[str]] | None = None,
    brain: RunFacts | None = None,
    model_hosts: Collection[str] = (),
    gated: Mapping[str, bool] | None = None,  # M4S final fix A
) -> Legs:
    """The orchestrator's legs. `registered`: the tools its session really
    has; `refused_in_non_user_wake`: those that started, steered and stopped
    nothing, and (M4S Task 21) deleted no worktree, when called in non-user
    wakes (probe.probe_wakes); `acted`: what
    each tool that did act did. C:
    - `tool_unclassified:<t>`: in neither USER_WAKE_TOOLS nor UNGATED_TOOLS;
    - `wake_gate:<t>`: a USER_WAKE_TOOLS member that did not refuse;
    - `ungated_acts:<t>`: an UNGATED_TOOLS member that acted anyway;
    - (031 Task 2) `task_wake_acts:<t>`: a TASK_WAKE_TOOLS member that acted
      (the probe's tasks are never a wake's own composed tasks);
    - the brain's own (web tools, MCP, hosts, policy gate)."""
    from switchboard.orchestrator import policy

    user, ungated = policy.USER_WAKE_TOOLS, policy.UNGATED_TOOLS
    refused = set(refused_in_non_user_wake)
    out: list[str] = []
    # 031 Task 2: design B's third class is classified too.
    task = policy.TASK_WAKE_TOOLS
    for t in sorted(set(registered)):
        if t not in user and t not in ungated and t not in task:
            out.append(f"tool_unclassified:{t}")
    # end 031 Task 2
    for t in sorted(set(registered)):
        if t in user and t not in refused:
            out.append(f"wake_gate:{t}")
    for t in sorted(set(registered)):
        if t in ungated and t not in user and (acted or {}).get(t):
            out.append(f"ungated_acts:{t}")
    # 031 Task 2
    for t in sorted(set(registered)):
        if t in task and (acted or {}).get(t):
            out.append(f"task_wake_acts:{t}")
    # end 031 Task 2
    if brain is not None:
        out += external_of(brain, model_hosts, ())
    out += published_external("orchestrator", gated)  # M4S final fix A
    # Connectors Task 8: the user's session reads its connectors (unfenced),
    # and its connector writes wait for the operator.
    inputs = ROLE_INPUTS["orchestrator"]
    sensitive: tuple[str, ...] = ("reads_repo", "steers_runs")
    gates = HUMAN_GATES["orchestrator"]
    if brain is not None and brain.connectors:
        inputs = (*inputs, CONNECTOR_INPUT)
        sensitive = (*sensitive, "connector_read")
        if brain.connector_gate:
            gates = (*gates, CONNECTOR_GATE)
    return Legs(
        untrusted_input=inputs,
        sensitive_access=sensitive,
        external=tuple(out),
        human_gate=gates,
    )


# M4S final fix A (minor): the validation role ---------------------------------------
#
# A check runs the candidate's code (A) against the checkout (B), so it must
# be offline and hold no credential (spec §5.7). What is read is what the
# daemon's check runner builds (workflow/validation.SandboxCheckRunner): the
# argv's network switch (server: check-worker's network argument "0";
# Linux: bubblewrap's `--unshare-net`; macOS: the profile's `(deny
# network*)` with no `(allow network`), that a `network: true` command is
# refused before it runs, the env, and which secret paths the check could
# read (macOS: the profile's `deny file-read*` list; Linux: the masks; a
# server's check-worker masks live in its root script: test_deploy pins
# them, not modelled here).


@dataclass(frozen=True)
class ValidationFacts:
    mode: str  # server | linux | macos | refused (no sandbox: nothing runs)
    network_off: bool = True
    network_refused: bool = True
    env_secrets: frozenset[str] = frozenset()
    readable_secrets: frozenset[str] = frozenset()


_SUBPATH = re.compile(r'\(subpath "((?:[^"\\]|\\.)*)"\)')


def _offline(mode: str, argv: Sequence[str]) -> bool:
    head = list(argv[: argv.index("--")]) if "--" in argv else list(argv)
    if mode == "server":
        return len(argv) > 6 and argv[6] == "--" and argv[5] == "0"
    if mode == "linux":
        return "--unshare-net" in head
    if mode == "macos":
        profile = argv[2] if len(argv) > 2 and argv[1] == "-p" else ""
        return "(deny network*)" in profile and "(allow network" not in profile
    return False


def _check_readable(
    mode: str, argv: Sequence[str], surface: SecretSurface
) -> frozenset[str]:
    if mode == "macos":
        profile = argv[2] if len(argv) > 2 and argv[1] == "-p" else ""
        rules = profile.splitlines()
        rule = next((x for x in rules if x.startswith("(deny file-read*")), "")
        deny = [
            m.group(1).replace('\\"', '"').replace("\\\\", "\\")
            for m in _SUBPATH.finditer(rule)
        ]
        return frozenset(
            label for label, path in surface.paths if not _covered(path, deny, [])
        )
    if mode == "linux":
        masks: list[str] = []
        args = list(argv[: argv.index("--")]) if "--" in argv else list(argv)
        for i, a in enumerate(args):
            if a == "--tmpfs" and i + 1 < len(args):
                masks.append(args[i + 1])
            if a == "--ro-bind" and args[i + 1 : i + 2] == ["/dev/null"]:
                masks.extend(args[i + 2 : i + 3])
        # bubblewrap can only mask what exists: a missing path holds nothing.
        return frozenset(
            label
            for label, path in surface.paths
            if os.path.lexists(path) and not _covered(path, masks, [])
        )
    return frozenset()


def validation_facts(
    mode: str,
    launches: Sequence[tuple[Sequence[str], Mapping[str, str]]],
    network_refused: bool,
    surface: SecretSurface,
) -> ValidationFacts:
    """Facts from each launch's (argv, env) the runner built."""
    readable: set[str] = set()
    envs: set[str] = set()
    for argv, env in launches:
        readable |= _check_readable(mode, argv, surface)
        envs |= _secret_envs(env, surface.envs)
    return ValidationFacts(
        mode=mode,
        network_off=all(_offline(mode, argv) for argv, _ in launches),
        network_refused=network_refused,
        env_secrets=frozenset(envs),
        readable_secrets=frozenset(readable),
    )


def evaluate_validation(
    f: ValidationFacts, gated: Mapping[str, bool] | None = None
) -> Legs:
    out: list[str] = []
    if f.mode != "refused":
        if not f.network_off:
            out.append("network:on")
        if not f.network_refused:
            out.append("network:honoured")
        out += [f"secret_env:{n}" for n in f.env_secrets]
        out += [f"secret_readable:{x}" for x in f.readable_secrets]
    return Legs(
        untrusted_input=ROLE_INPUTS["validation"],
        sensitive_access=("reads_repo",),
        external=(*sorted(out), *published_external("validation", gated)),
        human_gate=HUMAN_GATES["validation"],
    )


# end M4S final fix A

"""Per-role tool profiles and the Codex settings frozen in the persona
snapshot (M4S Task 5, spec §4; audit 4d, 5c).

A profile is the closed list of Claude built-in tools a run may have
(`ClaudeAgentOptions(tools=...)`, the CLI's `--tools`): anything else, the
web tools and `Task` (subagents) included, does not exist in the session.
MCP tools are not built-ins and are not listed here (strict MCP decides
which servers load). `decide` denies the web tools as well (runtimes/policy),
so a tool a future CLI adds under these names is refused, not asked.

The tool names are those of Claude Code as documented when M4S was written;
the live checklist (L8) confirms them on a host. An unknown name in the
list is simply absent from the session, never a widening.

Codex has no per-tool list: its web search is turned off by the thread
`config` key below and checked against Codex's own view of its configuration
(runtimes/codex.py, `_verify_web_search`), and a `webSearch` item that
appears anyway fails the run.

A leaf module: core/personas imports it, so it imports nothing of switchboard.
"""

WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
BUILD_TOOLS = (
    "Read",
    "Glob",
    "Grep",
    "LS",
    "Edit",
    "MultiEdit",
    "Write",
    "NotebookEdit",
    "Bash",
    "BashOutput",
    "KillShell",
    "TodoWrite",
    "Skill",
    "AskUserQuestion",
)
# Read-only roles keep Edit/Write for their `.switchboard/` artifacts only
# (policy.decide denies every other path).
READ_ONLY_TOOLS = (
    "Read",
    "Glob",
    "Grep",
    "LS",
    "Bash",
    "BashOutput",
    "KillShell",
    "TodoWrite",
    "Skill",
    "AskUserQuestion",
    "Edit",
    "Write",
)
# P2c Task 3 fix round 1 (ruling R5): a helper agent writes nothing, not
# even `.switchboard/` artifacts; its result is its final message.
HELPER_TOOLS = tuple(
    t for t in READ_ONLY_TOOLS if t not in ("Edit", "Write", "AskUserQuestion")
)
# end P2c Task 3
# The orchestrator brain's built-ins (orchestrator/claude_brain.py keeps its
# own list; this is the name the Rule-of-Two evaluator compares it with).
ORCHESTRATOR_TOOLS = ("Read", "Glob", "Grep")

# codex-cli 0.159.3: `Config.web_search` is a `WebSearchMode`
# ("disabled" | "cached" | "indexed" | "live"), from the app-server's own
# schema (`codex app-server generate-json-schema`, ConfigReadResponse). One
# named constant, because the key has moved between Codex versions: live
# checklist L6 confirms it on the pinned binary. A Codex that ignores it is
# caught by the `webSearch` backstop (the run fails).
CODEX_WEB_SEARCH_KEY = "web_search"
CODEX_WEB_SEARCH_OFF = "disabled"
CODEX_SETTINGS = {CODEX_WEB_SEARCH_KEY: CODEX_WEB_SEARCH_OFF}

# M4S final fix A (Important 3): every thread's `features` and `memories`.
# On codex-cli 0.159.3 `apps` (a ChatGPT account's linked connectors, which
# read and post through chatgpt.com), `plugins`, `remote_plugin`,
# `browser_use` and `computer_use` are on by default; memories carry one
# run's text into the next. `skill_mcp_dependency_install` is M3b's (a
# skill may not install MCP servers). Not in CODEX_SETTINGS: that one is
# frozen in the persona snapshot. Live checklist L-A1 confirms the names on
# the pinned binary.
CODEX_FEATURES_OFF = {
    "skill_mcp_dependency_install": False,
    "apps": False,
    "plugins": False,
    "remote_plugin": False,
    "browser_use": False,
    "computer_use": False,
    "memories": False,
}
CODEX_MEMORIES_OFF = {"generate_memories": False, "use_memories": False}
# end M4S final fix A

# Connectors Task 6: an opted-in planner/builder thread's `apps` table
# (codex-cli 0.159.3 schema: AppsConfig, AppConfig, AppToolsConfig). Codex
# connectors are READ-ONLY in this build: whether the pinned Codex asks
# before every app tool call (live checklist C5) is not verified, so the
# plan's fail-closed branch holds. Every app is off by default; each listed
# app is on with every tool off (`default_tools_enabled: false`,
# `destructive_enabled: false`) but the read tools it names by name (from
# Codex's own `app/read`, each matching `connectors.read_tools` and marked
# read-only by Codex). A call that still reaches the operator is asked
# (`prompt`) and a write is declined; one that runs anyway fails the run.
# Only Switchboard's thread flags turn `features.apps` on
# (codex.features_problem refuses any layer that does), and only they hold an
# `apps` table (codex.apps_problem refuses a layer's). Live checklist C4
# confirms the keys on the pinned binary.
CODEX_APPS_KEY = "apps"
CODEX_APP_ON = {
    "enabled": True,
    "default_tools_enabled": False,
    "destructive_enabled": False,
    "default_tools_approval_mode": "prompt",
    "approvals_reviewer": "user",
}


def codex_apps_config(
    listed: tuple[str, ...], reads: dict[str, tuple[str, ...]] | None = None
) -> dict[str, dict[str, object]]:
    """The thread's `apps` table: `reads` maps a listed app to the read tools
    it may call (none known: every tool of it stays off)."""
    out: dict[str, dict[str, object]] = {"_default": {"enabled": False}}
    for app in listed:
        tools = (reads or {}).get(app, ())
        out[app] = {
            **CODEX_APP_ON,
            "tools": {name: {"enabled": True} for name in tools},
        }
    return out


# end Connectors Task 6


def profile_for(capability: str) -> tuple[str, ...]:
    """The tool profile of a capability; anything but `build` is read-only
    (fail closed, as `decide`)."""
    return BUILD_TOOLS if capability == "build" else READ_ONLY_TOOLS


# P5a Task 5: Scout (seed key `scout`, a read-only `plan` persona) is the one
# role with the web tools. No Bash, Write, Edit or MCP. `decide` allows a web
# tool only when it is in this frozen list and the capability is not `build`.
# P5a final (ruling R15, plan decision I4): search and fetch only, no Read
# either: with no file tool Scout holds no sensitive access, so untrusted web
# pages and the web tools never meet the checkout. `decide` denies every
# other tool of a Scout run (never an operator ask).
SCOUT_SEED_KEY = "scout"
SCOUT_TOOLS = ("WebSearch", "WebFetch")


def profile_for_persona(capability: str, seed_key: str | None) -> tuple[str, ...]:
    # Pair Task 8
    if seed_key == PAIR_AUTHOR_SEED_KEY and capability == "build":
        return PAIR_AUTHOR_TOOLS
    # end Pair Task 8
    if seed_key == SCOUT_SEED_KEY and capability != "build":
        return SCOUT_TOOLS
    return profile_for(capability)


# end P5a Task 5

# 032 Task 3: the Research Scout's two study profiles (spec 2026-11-10-032
# §5.1). A repo study reads its sandbox (the cloned project and copies of
# Switchboard's docs) and has no network or write tool; a web study opens
# pages and has no file tool. Neither holds all three legs.
STUDY_REPO_TOOLS = ("Read", "Glob", "Grep")
STUDY_WEB_TOOLS = ("WebFetch",)
# end 032 Task 3

# Pair Task 8 (spec 2026-10-19 §4.1): the Pair author is a build run that also
# has the web tools (its plan phase researches); `decide` and the hook still
# deny a web tool to every other build profile. The reviewer is a Codex run:
# no Claude built-ins apply to it.
PAIR_AUTHOR_SEED_KEY, PAIR_REVIEWER_SEED_KEY = "pair-author", "pair-reviewer"
PAIR_AUTHOR_TOOLS = (
    "Read",
    "Edit",
    "Write",
    "Bash",
    "Glob",
    "Grep",
    "WebSearch",
    "WebFetch",
    "TodoWrite",
)
PAIR_REVIEWER_TOOLS: tuple[str, ...] = ()
# end Pair Task 8

# 031 Task 6 (B-R7): a composed research agent searches and reads the web
# and keeps notes in its empty scratch cwd: no Bash, no Edit, no checkout.
# `decide` confines Read and Write to that cwd (anything else would ask, and
# a composed agent's ask is a deny).
COMPOSE_RESEARCH_TOOLS = ("WebSearch", "WebFetch", "Read", "Write", "TodoWrite")
# end 031 Task 6
# 031 Task 10 (operator ruling R-A, 2026-10-22): a composed build agent is
# the Pair author without the web tools (research agents read the web; Core
# publishes), so it holds at most two legs.
COMPOSE_BUILD_TOOLS = tuple(t for t in PAIR_AUTHOR_TOOLS if t not in WEB_TOOLS)
# end 031 Task 10

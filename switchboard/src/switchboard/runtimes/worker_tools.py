"""The `ask_orchestrator` worker tool (M4 Task 13a; spec §10).

A routine question is one a worker raised through this tool, and nothing
else is ever routine: only the orchestrator may answer it (Core enforces
this in `workflow/routine.py` and `RunManager.answer`, not prompt text).

Claude gets it as the in-process SDK MCP server `switchboard_worker`,
passed while `strict_mcp_config` stays on, so repo, user and plugin MCP
config still never load (M3b). Codex gets the same spec as a dynamic tool
behind `delivery.codex_routine_tool` (Task 13b).
"""

import re  # Pair Task 6
from collections.abc import Awaitable, Callable
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool

SERVER = "switchboard_worker"
TOOL = "ask_orchestrator"
TOOL_ID = f"mcp__{SERVER}__{TOOL}"
DESCRIPTION = (
    "Ask the Switchboard orchestrator a routine question about this repository: its "
    "conventions, where something is, which command does what, what a term in the "
    "brief means. Not for product decisions, scope, risk or permissions: use "
    "AskUserQuestion for those. Returns the answer text."
)
INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "minLength": 1, "maxLength": 2000},
        "context": {"type": "string", "maxLength": 2000},
        "options": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 200},
            "maxItems": 6,
        },
    },
    "required": ["question"],
    "additionalProperties": False,
}
# What the tool returns when the run stopped while its question was pending.
STOPPED = "The run was stopped; there is no answer."
Ask = Callable[[dict[str, Any]], Awaitable[str]]


def routine_body(args: Any) -> dict[str, Any]:
    """The question body Core stores (spec §10.1); ValueError on anything else."""
    if not isinstance(args, dict) or set(args) - {"question", "context", "options"}:
        raise ValueError("arguments must be an object with question, context, options")
    question = args.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise ValueError("question must be 1..2000 characters")
    context = args.get("context", "")
    if not isinstance(context, str) or len(context) > 2000:
        raise ValueError("context must be at most 2000 characters")
    options = args.get("options", [])
    if (
        not isinstance(options, list)
        or len(options) > 6
        or not all(isinstance(o, str) and 0 < len(o) <= 200 for o in options)
    ):
        raise ValueError("options must be at most 6 strings of 1..200 characters")
    return {"question": question.strip(), "context": context, "options": options}


def _handler(ask: Ask) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            body = routine_body(args)
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid question: {exc}"}],
                "is_error": True,
            }
        return {"content": [{"type": "text", "text": await ask(body)}]}

    return handler


def build_worker_server(
    ask: Ask | None,
    request: "Request | None" = None,  # P2c Task 2
    pair: "PairCall | None" = None,  # Pair Task 6
    pair_tools: tuple[str, ...] = (),  # Pair Task 6
    *,
    compose_tools: tuple[str, ...] = (),  # 031 Task 6
    park: "Park | None" = None,  # 091 Task 4
) -> McpSdkServerConfig:
    """The in-process server: `ask_orchestrator` when `ask` is given,
    (P2c Task 2) `request_agent` when `request` is and (Pair Task 6) the
    `pair_tools` named when `pair` is; at least one. (031 Task 6) With
    `compose_tools` (a composed agent's, `compose_tools_for`), those
    instead of `pair_tools`, through the same `pair` callback."""
    tools = []
    if ask is not None:
        tools.append(tool(TOOL, DESCRIPTION, INPUT_SCHEMA)(_handler(ask)))
    # P2c Task 2
    if request is not None:
        helper = tool(HELPER_TOOL, HELPER_DESCRIPTION, HELPER_SCHEMA)
        tools.append(helper(_helper_handler(request)))
    # end P2c Task 2
    # 031 Task 6: a composed agent reports to the orchestrator (the reviewer
    # role, so only reviewer verdicts pass pair_body).
    if pair is not None and compose_tools:
        for name in compose_tools:
            desc, schema = _compose_spec(name)
            tools.append(
                tool(name, desc, schema)(_pair_handler(name, "reviewer", pair))
            )
        pair = None
    # end 031 Task 6
    # Pair Task 6: the role is the tool list's: only an author has `done`.
    if pair is not None:
        role = "author" if DONE_TOOL in pair_tools else "reviewer"
        for name in pair_tools:
            if name not in _PAIR_SPECS:
                raise ValueError(f"unknown pair tool {name!r}")
            desc, schema = _PAIR_SPECS[name]
            tools.append(tool(name, desc, schema)(_pair_handler(name, role, pair)))
    # end Pair Task 6
    # 091 Task 4: a native session's `park`, served only on its own server
    if park is not None:
        tools.append(
            tool(PARK_TOOL, PARK_DESCRIPTION, PARK_SCHEMA)(_park_handler(park))
        )
    # end 091 Task 4
    if not tools:
        raise ValueError("the worker server needs at least one tool")
    return create_sdk_mcp_server(SERVER, tools=tools)


def codex_dynamic_tool() -> dict[str, Any]:
    """The Codex `DynamicToolSpec` (Task 13b registers it)."""
    return {
        "type": "function",
        "name": TOOL,
        "description": DESCRIPTION,
        "inputSchema": INPUT_SCHEMA,
    }


# P2c Task 2: `request_agent`, a worker asks Core for a helper agent. Core
# decides (kind allowlist, depth 1, caps, budget: core/runs.RunManager), never
# the orchestrator; the tool only carries the call. Served from the same
# server (Claude) and as a Codex dynamic tool twin.
HELPER_TOOL = "request_agent"
HELPER_TOOL_ID = f"mcp__{SERVER}__{HELPER_TOOL}"
HELPER_KINDS = ("review", "research", "test", "implement")
HELPER_BRIEF_MAX = 4000
HELPER_DESCRIPTION = (
    "Ask Switchboard for a helper: review (a second read of your committed work), "
    "research (read-only investigation of the repository), test (run the "
    "repository's checks on your latest commit), implement (propose a separate "
    "task to the operator). Commit your work first: helpers see your latest "
    "commit only. Returns the helper's result as data."
)
HELPER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(HELPER_KINDS)},
        "brief": {"type": "string", "minLength": 1, "maxLength": HELPER_BRIEF_MAX},
    },
    "required": ["kind", "brief"],
    "additionalProperties": False,
}
# (kind, brief) -> the text the worker is told.
Request = Callable[[str, str], Awaitable[str]]


def helper_body(args: Any) -> tuple[str, str]:
    """(kind, brief) of a `request_agent` call; ValueError on anything else."""
    if not isinstance(args, dict) or set(args) != {"kind", "brief"}:
        raise ValueError("arguments must be an object with exactly kind and brief")
    kind, brief = args["kind"], args["brief"]
    if kind not in HELPER_KINDS:
        raise ValueError(f"kind must be one of {', '.join(HELPER_KINDS)}")
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("brief must be 1..4000 characters")
    if len(brief) > HELPER_BRIEF_MAX:
        raise ValueError("brief must be 1..4000 characters")
    return kind, brief.strip()


def _helper_handler(
    request: Request,
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            kind, brief = helper_body(args)
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid request: {exc}"}],
                "is_error": True,
            }
        return {"content": [{"type": "text", "text": await request(kind, brief)}]}

    return handler


def codex_helper_tool() -> dict[str, Any]:
    """The Codex `DynamicToolSpec` of `request_agent`."""
    return {
        "type": "function",
        "name": HELPER_TOOL,
        "description": HELPER_DESCRIPTION,
        "inputSchema": HELPER_SCHEMA,
    }


# end P2c Task 2


# Pair Task 6: the pair tools (spec 2026-10-19). Core decides everything
# (RunManager.pair_tool -> the Pair engine); the tools only carry the call and
# check its shape. Served from the same server (Claude) and as Codex dynamic
# tools (reviewer: send_to_peer and verdict; the author gets all five).
PEER_TOOL, VERDICT_TOOL, DONE_TOOL = "send_to_peer", "verdict", "done"
LINEAR_READ_TOOL, LINEAR_COMMENT_TOOL = "linear_read", "linear_comment"
AUTHOR_TOOLS = (
    PEER_TOOL,
    VERDICT_TOOL,
    DONE_TOOL,
    LINEAR_READ_TOOL,
    LINEAR_COMMENT_TOOL,
)
REVIEWER_TOOLS = (PEER_TOOL, VERDICT_TOOL)
AUTHOR_VERDICTS = ("ready_for_review", "agree", "escalate")  # R21
REVIEWER_VERDICTS = ("approve", "changes", "escalate")  # R21
PAIR_TOOL_IDS = frozenset(f"mcp__{SERVER}__{t}" for t in AUTHOR_TOOLS)
PAIR_TEXT_MAX_BYTES = 20 * 1024
PAIR_PR_URL = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/pull/[0-9]+$")
# 091 Task 7 fix 2: a team key may start with a digit (1ALL) but holds a letter
_ISSUE_REF = re.compile(
    r"^(?:(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,10}-\d{1,7}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)
# end 091 Task 7 fix 2
PairCall = Callable[[str, dict[str, Any]], Awaitable[str]]  # (name, body) -> text

_PEER_DESC = (
    "Send a message to your peer (the other agent of this pair) and wait for "
    "the reply. At most 20 KB; put long detail in a file and name it."
)
_VERDICT_DESC = (
    "State your verdict for this round. Author kinds: ready_for_review, "
    "agree, escalate. Reviewer kinds: approve, changes, escalate. Say why "
    "in text."
)
_DONE_DESC = (
    "Author only: the pull request is open and approved work is pushed. "
    "Give its URL (https://github.com/<owner>/<repo>/pull/<n>)."
)
_LINEAR_READ_DESC = (
    "Author only: read the Linear issue (an identifier like ENG-123 or a "
    "UUID). Returns the issue as data."
)
_LINEAR_COMMENT_DESC = (
    "Author only: post a comment on this task's Linear issue. Core sends it "
    "later and checks it for leaks first."
)
_PAIR_SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    PEER_TOOL: (
        _PEER_DESC,
        {
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1}},
            "required": ["text"],
            "additionalProperties": False,
        },
    ),
    VERDICT_TOOL: (
        _VERDICT_DESC,
        {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": sorted({*AUTHOR_VERDICTS, *REVIEWER_VERDICTS}),
                },
                "text": {"type": "string"},
            },
            "required": ["kind"],
            "additionalProperties": False,
        },
    ),
    DONE_TOOL: (
        _DONE_DESC,
        {
            "type": "object",
            "properties": {"pr_url": {"type": "string"}},
            "required": ["pr_url"],
            "additionalProperties": False,
        },
    ),
    LINEAR_READ_TOOL: (
        _LINEAR_READ_DESC,
        {
            "type": "object",
            "properties": {"ref": {"type": "string"}},
            "required": ["ref"],
            "additionalProperties": False,
        },
    ),
    LINEAR_COMMENT_TOOL: (
        _LINEAR_COMMENT_DESC,
        {
            "type": "object",
            "properties": {"body": {"type": "string", "minLength": 1}},
            "required": ["body"],
            "additionalProperties": False,
        },
    ),
}


def pair_tools_for(role: str) -> tuple[str, ...]:
    """The tool names a pair role is served."""
    return AUTHOR_TOOLS if role == "author" else REVIEWER_TOOLS


def pair_tool_ids(role: str) -> frozenset[str]:
    """The Claude tool ids (`decide`'s `pair_tools`) of a pair role."""
    return frozenset(f"mcp__{SERVER}__{t}" for t in pair_tools_for(role))


def _text(args: dict[str, Any], key: str, *, required: bool) -> str:
    value = args.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    if len(value.encode()) > PAIR_TEXT_MAX_BYTES:
        raise ValueError(
            f"{key} is over 20 KB; put the detail in a file and name it, "
            "nothing was sent"
        )
    if required and not value.strip():
        raise ValueError(f"{key} must not be empty")
    return value


# 055 Task 4 (spec 2026-11-03-055 D2): a review verdict's optional GitHub
# findings, accepted deltas and follow-ups. A body without them is unchanged.
REVIEW_KEYS = {"findings", "accept", "followups"}
REVIEW_KEYS |= {"checked"}  # CC4 Task 3
REVIEW_KEYS |= {"fix"}  # 002a reviewer-fix
SEVERITIES = ("Critical", "Important", "Minor")
FINDINGS_MAX, NUMBERS_MAX, FINDING_TEXT_MAX = 20, 50, 1000


def _short(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string")
    if len(value) > FINDING_TEXT_MAX:
        raise ValueError(f"{what} is over {FINDING_TEXT_MAX} characters")
    return value


def _number(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{what} must be a finding number (1 or more)")
    return value


def _finding(item: Any) -> dict[str, Any]:
    from switchboard.workflow.schemas import _rel_path

    keys = {"severity", "path", "line", "text"} | FINDING_EXTRA  # CC4 Task 3
    if not isinstance(item, dict) or set(item) - keys:
        raise ValueError(
            "a finding is {severity, path?, line?, text, plain?, confidence?, proven?}"
        )
    if item.get("severity") not in SEVERITIES:
        raise ValueError(f"a finding's severity is one of {', '.join(SEVERITIES)}")
    out: dict[str, Any] = {
        "severity": item["severity"],
        "text": _short(item.get("text"), "a finding's text"),
        "path": None, "line": None,
    }  # fmt: skip
    path, line = item.get("path"), item.get("line")
    if path is not None:
        if not isinstance(path, str) or len(path) > 500:
            raise ValueError("a finding's path must be a string")
        out["path"] = _rel_path(path)
    if line is not None:
        if out["path"] is None:
            raise ValueError("a finding's line needs a path")
        out["line"] = _number(line, "a finding's line")
    _finding_extra(item, out)  # CC4 Task 3
    return out


# CC4 Task 3 (spec 2026-11-10-cc4 D4): a finding's plain words, confidence
# and proof, and the verdict's `checked` list (compose/review_pipeline).
FINDING_EXTRA = {"plain", "confidence", "proven"}
CHECKED_MAX, ITEM_MAX = 40, 100
CHECKED_KEYS = {
    "item", "status", "method", "result", "defect", "reason", "severity", "path",
    "line",
}  # fmt: skip


def _finding_extra(item: dict[str, Any], out: dict[str, Any]) -> None:
    """`plain` leads the text; `confidence` (0 to 1) and `proven` only when
    given."""
    if "plain" in item:
        plain = _short(item["plain"], "a finding's plain")
        out["text"] = f"{plain} — details: {out['text']}"[:FINDING_TEXT_MAX]
    if "confidence" in item:
        c = item["confidence"]
        if isinstance(c, bool) or not isinstance(c, int | float) or not 0 <= c <= 1:
            raise ValueError("a finding's confidence is a number from 0 to 1")
        out["confidence"] = float(c)
    if "proven" in item:
        if not isinstance(item["proven"], bool):
            raise ValueError("a finding's proven is true or false")
        out["proven"] = item["proven"]


def _checked(item: Any) -> dict[str, Any]:
    from switchboard.workflow.schemas import _rel_path

    if not isinstance(item, dict) or set(item) - CHECKED_KEYS:
        raise ValueError(
            "a checked entry is {item, status, method?, result?, defect?, "
            "reason?, severity?, path?, line?}"
        )
    name = _short(item.get("item"), "a checked entry's item")
    if len(name) > ITEM_MAX:
        raise ValueError(f"a checked entry's item is over {ITEM_MAX} characters")
    status = item.get("status")
    out: dict[str, Any] = {
        "item": name, "status": status, "method": None, "result": None,
        "defect": False, "reason": None, "severity": None, "path": None,
        "line": None,
    }  # fmt: skip
    if status == "checked":
        out["method"] = _short(item.get("method"), "a checked entry's method")
        out["result"] = _short(item.get("result"), "a checked entry's result")
    elif status == "not_reached":
        out["reason"] = _short(item.get("reason"), "a not_reached entry's reason")
    else:
        raise ValueError("a checked entry's status is checked or not_reached")
    if "defect" in item:
        if not isinstance(item["defect"], bool):
            raise ValueError("a checked entry's defect is true or false")
        out["defect"] = item["defect"]
    if item.get("severity") is not None:
        if item["severity"] not in SEVERITIES:
            raise ValueError(
                f"a checked entry's severity is one of {', '.join(SEVERITIES)}"
            )
        out["severity"] = item["severity"]
    path, line = item.get("path"), item.get("line")
    if path is not None:
        if not isinstance(path, str) or len(path) > 500:
            raise ValueError("a checked entry's path must be a string")
        out["path"] = _rel_path(path)
    if line is not None:
        if out["path"] is None:
            raise ValueError("a checked entry's line needs a path")
        out["line"] = _number(line, "a checked entry's line")
    return out


# end CC4 Task 3


def review_keys(args: dict[str, Any]) -> dict[str, Any]:
    """The verdict's REVIEW_KEYS, checked; only the keys given."""
    out: dict[str, Any] = {}
    if "findings" in args:
        items = args["findings"]
        if not isinstance(items, list) or len(items) > FINDINGS_MAX:
            raise ValueError(f"findings is a list of at most {FINDINGS_MAX}")
        out["findings"] = [_finding(i) for i in items]
    if "accept" in args:
        nums = args["accept"]
        if not isinstance(nums, list) or len(nums) > NUMBERS_MAX:
            raise ValueError(f"accept is a list of at most {NUMBERS_MAX} numbers")
        out["accept"] = [_number(n, "accept") for n in nums]
    if "followups" in args:
        items = args["followups"]
        if not isinstance(items, list) or len(items) > NUMBERS_MAX:
            raise ValueError(f"followups is a list of at most {NUMBERS_MAX}")
        ups = []
        for i in items:
            if not isinstance(i, dict) or set(i) != {"n", "text"}:
                raise ValueError("a follow-up is {n, text}")
            ups.append({"n": _number(i["n"], "a follow-up's n"),
                        "text": _short(i["text"], "a follow-up's text")})  # fmt: skip
        out["followups"] = ups
    # CC4 Task 3
    if "checked" in args:
        items = args["checked"]
        if not isinstance(items, list) or len(items) > CHECKED_MAX:
            raise ValueError(f"checked is a list of at most {CHECKED_MAX}")
        out["checked"] = [_checked(i) for i in items]
    # end CC4 Task 3
    # 002a reviewer-fix: a diff Core may build as a commit (compose/reviewer_fix)
    if "fix" in args:
        out["fix"] = _fix(args["fix"], len(out.get("findings", [])))
    # end 002a
    return out


# 002a reviewer-fix (spec 2026-11-10-071 D11): the shape only; Core checks
# the bounds (files, lines, paths) when it builds the commit.
FIX_PATCH_MAX, FIX_NOTE_MAX = 20_000, 200


def _fix(item: Any, findings: int) -> dict[str, Any]:
    """`findings` names the verdict's own findings (1-based) the fix is for."""
    if not isinstance(item, dict) or set(item) != {"patch", "note", "findings"}:
        raise ValueError("fix is {patch, note, findings}")
    patch, note, nums = item["patch"], item["note"], item["findings"]
    if not isinstance(nums, list) or not nums or len(nums) > FINDINGS_MAX:
        raise ValueError("fix.findings lists the numbers of the findings it fixes")
    nums = sorted({_number(n, "a fix.findings entry") for n in nums})
    if nums[-1] > findings:
        raise ValueError(
            f"fix.findings names finding {nums[-1]}, and this verdict has {findings}"
        )
    if not isinstance(patch, str) or not patch.strip() or len(patch) > FIX_PATCH_MAX:
        raise ValueError(
            f"fix.patch is a unified diff of at most {FIX_PATCH_MAX} characters"
        )
    note = _short(note, "fix.note")
    if len(note) > FIX_NOTE_MAX or "\n" in note or "\r" in note:
        raise ValueError(f"fix.note is one line of at most {FIX_NOTE_MAX} characters")
    return {"patch": patch, "note": note, "findings": nums}


# end 002a


# end 055 Task 4


def pair_body(name: str, role: str, args: Any) -> dict[str, Any]:
    """The body Core gets for a pair tool call; ValueError on an unknown tool
    for the role, a verdict kind outside the role's list, text over 20 KB or
    a `done.pr_url` that is not a GitHub pull request URL."""
    if name not in pair_tools_for(role):
        raise ValueError(f"unknown tool {name!r} for the {role}")
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    keys = {
        PEER_TOOL: {"text"},
        # 055 Task 4: a reviewer's verdict may carry its GitHub findings
        VERDICT_TOOL: {"kind", "text"} | (REVIEW_KEYS if role == "reviewer" else set()),
        DONE_TOOL: {"pr_url"},
        LINEAR_READ_TOOL: {"ref"},
        LINEAR_COMMENT_TOOL: {"body"},
    }[name]
    if set(args) - keys:
        raise ValueError(f"arguments may only be {', '.join(sorted(keys))}")
    if name == PEER_TOOL:
        return {"text": _text(args, "text", required=True)}
    if name == VERDICT_TOOL:
        kinds = AUTHOR_VERDICTS if role == "author" else REVIEWER_VERDICTS
        kind = args.get("kind")
        if kind not in kinds:
            raise ValueError(f"kind must be one of {', '.join(kinds)}")
        body = {"kind": kind, "text": _text(args, "text", required=False)}
        return {**body, **review_keys(args)}  # 055 Task 4
    if name == DONE_TOOL:
        url = args.get("pr_url")
        if not isinstance(url, str) or not PAIR_PR_URL.fullmatch(url):
            raise ValueError(
                "pr_url must be https://github.com/<owner>/<repo>/pull/<n>"
            )
        return {"pr_url": url}
    if name == LINEAR_READ_TOOL:
        ref = args.get("ref")
        if not isinstance(ref, str) or not _ISSUE_REF.fullmatch(ref):
            raise ValueError("ref must be an issue identifier like ENG-123 or a UUID")
        return {"ref": ref}
    return {"body": _text(args, "body", required=True)}


def _pair_handler(
    name: str, role: str, pair: PairCall
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            body = pair_body(name, role, args)
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid {name} call: {exc}"}],
                "is_error": True,
            }
        return {"content": [{"type": "text", "text": await pair(name, body)}]}

    return handler


def codex_pair_tools(role: str) -> list[dict[str, Any]]:
    """The Codex `DynamicToolSpec`s of a pair role (reviewer: REVIEWER_TOOLS)."""
    return [
        {
            "type": "function",
            "name": n,
            "description": _PAIR_SPECS[n][0],
            "inputSchema": _PAIR_SPECS[n][1],
        }
        for n in pair_tools_for(role)
    ]


# end Pair Task 6


# 031 Task 6 (B-R8, F9): a composed agent's tools. No Pair peer: what it
# sends goes to the orchestrator, which reads it as data (RunManager.
# pair_tool -> compose/agents.ComposeAgentHandler). Never DONE_TOOL,
# LINEAR_COMMENT_TOOL, LINEAR_READ_TOOL or the author verdicts.
COMPOSE_TOOLS = {
    "build": (PEER_TOOL,),
    "read": (PEER_TOOL,),
    "research": (PEER_TOOL,),
    "review": (PEER_TOOL, VERDICT_TOOL),
}
_COMPOSE_PEER_DESC = (
    "Report to the orchestrator (it reads this as data; at most 20 KB). Say "
    "what you did or found, and what is left; put long detail in a file and "
    "name it."
)
_COMPOSE_VERDICT_DESC = (
    "Your review verdict for the orchestrator: approve, changes or escalate. "
    "Say why in text."
    # 055 Task 4
    " When Core posts reviews on GitHub, list each problem in `findings` "
    "(severity, path, line, text); on a recheck, `accept` the finding "
    "numbers whose answer you accept and give `followups` for the others."
    # 002a reviewer-fix
    " With `changes`, for mechanical findings only, you may add `fix` {patch:"
    " a unified diff that only modifies files in the change, at most 3 files"
    " and 50 changed lines; note: one line; findings: the numbers of the"
    " `findings` it fixes}. You never edit files: Core commits it for the"
    " builder, and a fresh review checks the fix."
)


def compose_tools_for(capability: str) -> tuple[str, ...]:
    """The tool names a composed agent of `capability` is served;
    ValueError for an unknown capability."""
    try:
        return COMPOSE_TOOLS[capability]
    except KeyError:
        raise ValueError(f"unknown agent capability {capability!r}") from None


def compose_tool_ids(capability: str) -> frozenset[str]:
    """The Claude tool ids (`decide`'s `pair_tools`) of a composed agent."""
    return frozenset(f"mcp__{SERVER}__{t}" for t in compose_tools_for(capability))


def _compose_spec(name: str) -> tuple[str, dict[str, Any]]:
    if name == PEER_TOOL:
        return _COMPOSE_PEER_DESC, _PAIR_SPECS[PEER_TOOL][1]
    if name == VERDICT_TOOL:
        schema = {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(REVIEWER_VERDICTS)},
                "text": {"type": "string"},
                # 055 Task 4
                "findings": {
                    "type": "array",
                    "maxItems": FINDINGS_MAX,
                    "items": {
                        "type": "object",
                        "properties": {
                            "severity": {"type": "string", "enum": list(SEVERITIES)},
                            "path": {"type": "string"},
                            "line": {"type": "integer", "minimum": 1},
                            "text": {"type": "string", "minLength": 1},
                            # CC4 Task 3
                            "plain": {"type": "string", "minLength": 1},
                            "confidence": {
                                "type": "number",
                                "minimum": 0,
                                "maximum": 1,
                            },
                            "proven": {"type": "boolean"},
                            # end CC4 Task 3
                        },
                        "required": ["severity", "text"],
                        "additionalProperties": False,
                    },
                },
                "accept": {"type": "array", "items": {"type": "integer", "minimum": 1}},
                "followups": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "n": {"type": "integer", "minimum": 1},
                            "text": {"type": "string", "minLength": 1},
                        },
                        "required": ["n", "text"],
                        "additionalProperties": False,
                    },
                },
                # end 055 Task 4
                # CC4 Task 3
                "checked": {
                    "type": "array",
                    "maxItems": CHECKED_MAX,
                    "items": {
                        "type": "object",
                        "properties": {
                            "item": {"type": "string", "minLength": 1},
                            "status": {
                                "type": "string",
                                "enum": ["checked", "not_reached"],
                            },
                            "method": {"type": "string"},
                            "result": {"type": "string"},
                            "defect": {"type": "boolean"},
                            "reason": {"type": "string"},
                            "severity": {"type": "string", "enum": list(SEVERITIES)},
                            "path": {"type": "string"},
                            "line": {"type": "integer", "minimum": 1},
                        },
                        "required": ["item", "status"],
                        "additionalProperties": False,
                    },
                },
                # end CC4 Task 3
                # 002a reviewer-fix
                "fix": {
                    "type": "object",
                    "properties": {
                        "patch": {"type": "string", "minLength": 1},
                        "note": {"type": "string", "minLength": 1},
                        "findings": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "integer", "minimum": 1},
                        },
                    },
                    "required": ["patch", "note", "findings"],
                    "additionalProperties": False,
                },
                # end 002a
            },
            "required": ["kind"],
            "additionalProperties": False,
        }
        return _COMPOSE_VERDICT_DESC, schema
    raise ValueError(f"unknown compose tool {name!r}")


def codex_compose_tools(capability: str) -> list[dict[str, Any]]:
    """The Codex `DynamicToolSpec`s of a composed agent."""
    return [
        {
            "type": "function",
            "name": n,
            "description": _compose_spec(n)[0],
            "inputSchema": _compose_spec(n)[1],
        }
        for n in compose_tools_for(capability)
    ]


# end 031 Task 6


# 091 Task 4: `park`, a native session says it waits for a review, CI or a merge
# (native/service.park decides; the tool carries the call). Served only to a
# run in the native lane (RunSpec.native_lane).
PARK_TOOL = "park"
PARK_TOOL_ID = f"mcp__{SERVER}__{PARK_TOOL}"
PARK_REASON_MAX = 500
PARK_WAITING_MAX = 20
PARK_DESCRIPTION = (
    "Park this task until a review, CI or a merge. Say what you wait on: PR URLs, "
    "or `operator`."
)
PARK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reason": {"type": "string", "minLength": 1, "maxLength": PARK_REASON_MAX},
        "waiting_on": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 300},
            "maxItems": PARK_WAITING_MAX,
        },
    },
    "required": ["reason", "waiting_on"],  # 091 final fix I6
    "additionalProperties": False,
}
Park = Callable[[dict[str, Any]], Awaitable[str]]


def park_body(args: Any) -> dict[str, Any]:
    """The `park` body Core stores ({reason, waiting_on}); ValueError on
    anything else."""
    if not isinstance(args, dict) or set(args) - {"reason", "waiting_on"}:
        raise ValueError("arguments must be an object with reason and waiting_on")
    reason = args.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be 1..500 characters")
    if len(reason) > PARK_REASON_MAX:
        raise ValueError("reason must be 1..500 characters")
    if "waiting_on" not in args:  # 091 final fix I6: required
        raise ValueError("waiting_on is required: PR URLs, or `operator`")
    waiting = args.get("waiting_on")
    if (
        not isinstance(waiting, list)
        or len(waiting) > PARK_WAITING_MAX
        or not all(isinstance(w, str) and 0 < len(w.strip()) <= 300 for w in waiting)
    ):
        raise ValueError("waiting_on must be at most 20 strings")
    return {"reason": reason.strip(), "waiting_on": [w.strip() for w in waiting]}


def _park_handler(
    park: Park,
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            body = park_body(args)
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid park call: {exc}"}],
                "is_error": True,
            }
        return {"content": [{"type": "text", "text": await park(body)}]}

    return handler


# end 091 Task 4

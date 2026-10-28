# switchboard/tests/fakes/fake_codex_app_server.py
"""A scripted stand-in for `codex app-server --listen stdio://` (stdlib only)."""

import json
import os
import signal
import subprocess
import sys
import time

# Tests pass FAKE_CODEX_SCRIPT / FAKE_CODEX_LOG; without them (a fake `codex`
# on PATH, M3c) the script and log live in the account's CODEX_HOME.
SCRIPT_PATH = os.environ.get("FAKE_CODEX_SCRIPT") or os.path.join(
    os.environ["CODEX_HOME"], "fake_script.json"
)
LOG_PATH = os.environ.get("FAKE_CODEX_LOG") or os.path.join(
    os.environ["CODEX_HOME"], "fake.log"
)
with open(SCRIPT_PATH) as _fh:
    RAW = json.load(_fh)
launch = 1
if "launches" in RAW:  # one script per process launch, in launch order
    counter = LOG_PATH + ".launches"
    with open(counter, "a") as fh:
        fh.write("x")
    launch = os.stat(counter).st_size  # 1-based launch number
    SCRIPT = RAW["launches"][min(launch, len(RAW["launches"])) - 1]
else:
    SCRIPT = RAW
LOG = open(LOG_PATH, "a", buffering=1)  # noqa: SIM115
DEFAULT_CONFIG_READ = {
    "config": {},
    "origins": {},
    "layers": [
        {
            "name": {"type": "user", "file": "/h/config.toml", "profile": None},
            "version": "v",
            "config": {},
            "disabledReason": None,
        }
    ],
}
state = {
    "thread": None,
    "turn": 0,
    "interrupted": False,
    "server_id": 1000,
    "turn_index": 0,
}


def log(record: dict) -> None:
    LOG.write(json.dumps(record) + "\n")


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read_message() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    message = json.loads(line)
    log({"recv": message})
    return message


def subst(value):
    if value == "$cwd":
        return os.getcwd()
    if value == "$thread":
        return state["thread"]
    if value == "$turn":
        return f"turn_{state['turn']}"
    if value == "$request":  # the id of the last server request sent
        return state["server_id"]
    if isinstance(value, dict):
        return {k: subst(v) for k, v in value.items()}
    if isinstance(value, list):
        return [subst(v) for v in value]
    return value


def reply(message: dict, result: dict | None = None, error: str | None = None) -> None:
    if error is not None:
        send({"id": message["id"], "error": {"code": -32000, "message": error}})
    else:
        send({"id": message["id"], "result": result or {}})


def handle(message: dict) -> None:
    method = message.get("method")
    if "id" not in message or method is None:
        return  # notification or a response nobody waits for
    # M4 Task 13b: an app-server that refuses the experimental API, or the
    # dynamic tool on thread/start (the client's replies to scripted
    # `item/tool/call` requests are logged by run_steps).
    params = message.get("params") or {}
    if (
        method == "initialize"
        and SCRIPT.get("reject_experimental")
        and (params.get("capabilities") or {}).get("experimentalApi")
    ):
        return reply(message, error="unknown capability: experimentalApi")
    if (
        method == "thread/start"
        and SCRIPT.get("reject_dynamic_tools")
        and "dynamicTools" in params
    ):
        return reply(
            message, error="thread/start.dynamicTools requires experimentalApi"
        )
    # end M4 Task 13b
    if method == "initialize":
        time.sleep(SCRIPT.get("initialize_delay", 0))
        log(
            {
                "env_keys": sorted(os.environ),
                "codex_home": os.environ.get("CODEX_HOME"),
                "tmpdir": os.environ.get("TMPDIR"),
                "git_env": {
                    k: v for k, v in os.environ.items() if k.startswith("GIT_")
                },
            }
        )
        reply(
            message,
            {
                "userAgent": "fake-codex/0.0",
                "codexHome": os.environ.get("CODEX_HOME", ""),
            },
        )
    elif method == "thread/start":
        if SCRIPT.get("thread_start_error"):
            return reply(message, error=SCRIPT["thread_start_error"])
        state["thread"] = f"thr_fake_{launch}"
        reply(message, {"thread": {"id": state["thread"]}, "model": "fake"})
    elif method == "thread/resume":
        if SCRIPT.get("resume_error"):
            return reply(message, error=SCRIPT["resume_error"])
        state["thread"] = message["params"]["threadId"]
        reply(message, {"thread": {"id": state["thread"]}, "model": "fake"})
    elif method == "turn/start":
        state["turn"] += 1
        state["interrupted"] = False
        time.sleep(SCRIPT.get("turn_start_delay", 0))
        reply(
            message,
            {
                "turn": {
                    "id": f"turn_{state['turn']}",
                    "status": "inProgress",
                    "items": [],
                }
            },
        )
        turns = SCRIPT.get("turns", [])
        steps = turns[state["turn_index"]] if state["turn_index"] < len(turns) else []
        state["turn_index"] += 1
        # M4 Task 18
        t18_capture(message.get("params") or {})
        # end M4 Task 18
        run_steps(steps)
    elif method == "turn/interrupt":
        if SCRIPT.get("interrupt_error"):
            return reply(message, error=SCRIPT["interrupt_error"])
        state["interrupted"] = True
        reply(message, {})
    # M4S Task 19: Codex's view once a thread exists (the trust backstop).
    elif (
        method == "config/read"
        and state["thread"]
        and "config_read_after_start_error" in SCRIPT
    ):
        reply(message, error=SCRIPT["config_read_after_start_error"])
    elif (
        method == "config/read"
        and state["thread"]
        and "config_read_after_start" in SCRIPT
    ):
        reply(message, SCRIPT["config_read_after_start"])
    # end M4S Task 19
    elif method == "config/read" and "config_read_error" in SCRIPT:
        reply(message, error=SCRIPT["config_read_error"])
    elif method == "config/read" and "config_read" in SCRIPT:
        reply(message, SCRIPT["config_read"])
    elif method == "config/read" and not SCRIPT.get("config_read_missing"):
        # The real app-server always answers: no project config, an empty
        # user layer (codex-cli 0.159.3 shape).
        reply(message, DEFAULT_CONFIG_READ)
    elif method == "account/read":
        if SCRIPT.get("account_hang"):
            time.sleep(3600)
        if SCRIPT.get("account_error"):
            return reply(message, error=SCRIPT["account_error"])
        if SCRIPT.get("account_null"):  # a JSON null result
            return send({"id": message["id"], "result": None})
        reply(
            message,
            SCRIPT.get("account")
            or {
                "account": {
                    "type": "chatgpt",
                    "email": "fake@example.com",
                    "planType": "pro",
                },
                "requiresOpenaiAuth": False,
            },
        )
    elif method == "account/rateLimits/read":
        if SCRIPT.get("rate_limits_exit"):  # the app-server dies mid-probe
            os._exit(1)
        if SCRIPT.get("rate_limits_error"):
            return reply(message, error=SCRIPT["rate_limits_error"])
        reply(message, SCRIPT.get("rate_limits") or {"rateLimits": {}})
    else:
        send({"id": message["id"], "error": {"code": -32601, "message": method}})


def complete(spec: dict | None) -> None:
    spec = spec or {}
    turn = {
        "id": f"turn_{state['turn']}",
        "status": spec.get("status", "completed"),
        "items": [],
        "error": spec.get("error"),
    }
    send(
        {
            "method": "turn/completed",
            "params": {"threadId": state["thread"], "turn": turn},
        }
    )


# M4 Task 18: a turn step {"write": {"path": "<relative to the thread cwd>",
# "text": "..."}} writes a file before the next step. @STEP_ID@,
# @REVIEWED_SHA@, @BASE_SHA@ and @DIGEST@ (also @REPOSITORY@, @BRANCH@) are
# taken from the "Binding" block of the turn/start input text, so a scripted
# reviewer can echo a binding it was only told in its prompt.
T18_BINDING_KEYS = {
    "step_id": "@STEP_ID@",
    "reviewed_sha": "@REVIEWED_SHA@",
    "base_sha": "@BASE_SHA@",
    "evidence_digest": "@DIGEST@",
    "repository": "@REPOSITORY@",
    "branch": "@BRANCH@",
}


def t18_capture(params: dict) -> None:
    text = "".join(
        item.get("text", "")
        for item in params.get("input") or []
        if isinstance(item, dict)
    )
    binding: dict[str, str] = {}
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("Binding"):
            continue
        for entry in lines[i + 1 :]:
            if not entry.startswith("- "):
                break
            key, _, value = entry[2:].partition(": ")
            if key in T18_BINDING_KEYS:
                binding[key] = value.strip()
        break
    # M4 final security review (M2): a planner's prompt has no Binding block;
    # it names its step as "Your step id is `<id>`".
    if "step_id" not in binding:
        marker = "Your step id is `"
        at = text.find(marker)
        if at >= 0:
            binding["step_id"] = text[at + len(marker) :].split("`", 1)[0]
    state["binding"] = binding
    state["cwd"] = params.get("cwd") or os.getcwd()


def t18_fill(text: str) -> str:
    for key, token in T18_BINDING_KEYS.items():
        text = text.replace(token, state.get("binding", {}).get(key, token))
    return text


def t18_write(spec: dict) -> None:
    text = t18_fill(spec.get("text", ""))
    path = os.path.join(state.get("cwd") or os.getcwd(), t18_fill(spec["path"]))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    log({"wrote": spec["path"]})


# end M4 Task 18


# M4R Task 3: turn steps for the heartbeat and usage scenarios (M4R Tasks 15
# and 16). Each is deterministic: the script drives it, never a clock.
#   {"hang": true}: the turn goes no further: no more notifications and no
#     turn/completed, even after turn/interrupt. Requests are still answered
#     and EOF still ends the process (the model hangs, not the server).
#   {"command_started": {"id": "c1", "command": "pytest -q"}}: item/started
#     for a commandExecution, in codex-cli 0.159.3's ThreadItem shape.
#   {"command_done": {"id": "c1", "exit": 0}}: its item/completed, status
#     completed for exit 0 and failed otherwise, with the exit code
#     (workspace Task 1: and "output" as its aggregatedOutput, "" without).
#   {"token_usage": {"total": {...}, "last": {...}}}: thread/tokenUsage/updated
#     with the value as `tokenUsage`, as given (a test can drop fields).
M4R_HANG = "hang"


def m4r_item_params(item: dict, stamp: str) -> dict:
    return {
        "threadId": state["thread"],
        "turnId": f"turn_{state['turn']}",
        stamp: 0,
        "item": item,
    }


def m4r_command_item(spec: dict, status: str, exit_code) -> dict:
    commands = state.setdefault("m4r_commands", {})
    if "command" in spec:
        commands[spec["id"]] = spec["command"]
    done = status != "inProgress"
    return {
        "type": "commandExecution",
        "id": spec["id"],
        "command": commands.get(spec["id"], ""),
        "cwd": state.get("cwd") or os.getcwd(),
        "commandActions": [],
        "status": status,
        "source": "agent",
        "processId": None,
        "aggregatedOutput": spec.get("output", "") if done else None,
        "exitCode": exit_code,
        "durationMs": 0 if done else None,
    }


def m4r_step(step: dict) -> str | None:
    """Run one M4R verb: its name, or None when the step is not one."""
    if step.get(M4R_HANG):
        return M4R_HANG
    if "command_started" in step:
        item = m4r_command_item(step["command_started"], "inProgress", None)
        params = m4r_item_params(item, "startedAtMs")
        send({"method": "item/started", "params": params})
        return "command_started"
    if "command_done" in step:
        code = step["command_done"].get("exit", 0)
        status = "completed" if code == 0 else "failed"
        item = m4r_command_item(step["command_done"], status, code)
        params = m4r_item_params(item, "completedAtMs")
        send({"method": "item/completed", "params": params})
        return "command_done"
    if "token_usage" in step:
        usage = {"modelContextWindow": None, **step["token_usage"]}
        params = {
            "threadId": state["thread"],
            "turnId": f"turn_{state['turn']}",
            "tokenUsage": usage,
        }
        send({"method": "thread/tokenUsage/updated", "params": params})
        return "token_usage"
    return None


# end M4R Task 3


def run_steps(steps: list) -> None:
    done = False
    for step in steps:
        if "notify" in step:
            send({"method": step["notify"], "params": subst(step.get("params", {}))})
        elif "request" in step:
            state["server_id"] += 1
            rid = state["server_id"]
            send(
                {
                    "id": rid,
                    "method": step["request"],
                    "params": subst(step.get("params", {})),
                }
            )
            log({"sent": step.get("name", step["request"]), "id": rid})
            if step.get("wait") is False:  # leave it pending (e.g. to resolve it)
                continue
            while (msg := read_message()) is not None:
                if msg.get("id") == rid and "method" not in msg:
                    log({"reply": step.get("name", step["request"]), "message": msg})
                    break
                handle(msg)
        elif "spawn" in step:  # a long-lived grandchild; its pid goes to a file
            cmd = "exec sleep 60"
            if step.get("ignore_term"):
                cmd = 'trap "" TERM; ' + cmd
            child = subprocess.Popen(["sh", "-c", cmd])
            with open(step["spawn"], "w") as fh:
                fh.write(str(child.pid))
        elif "sleep" in step:
            time.sleep(step["sleep"])
        elif step.get("wait_interrupt"):
            while not state["interrupted"] and (msg := read_message()) is not None:
                handle(msg)
        elif "raw" in step:
            sys.stdout.write(step["raw"] + "\n")
            sys.stdout.flush()
        elif "exit" in step:
            sys.stdout.flush()
            os._exit(step["exit"])
        elif "complete" in step:
            complete(step["complete"])
            done = True
        # M4 Task 18
        elif "write" in step:
            t18_write(step["write"])
        # end M4 Task 18
        # M4R Task 3
        elif m4r_step(step) == M4R_HANG:  # the other verbs ran in m4r_step
            return  # the turn never ends: no turn/completed
        # end M4R Task 3
    if not done:
        complete(None)


if SCRIPT.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

while (incoming := read_message()) is not None:
    handle(incoming)
if SCRIPT.get("ignore_eof"):
    time.sleep(3600)

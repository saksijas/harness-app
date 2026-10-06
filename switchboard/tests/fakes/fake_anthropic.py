"""A scripted Anthropic Messages API on 127.0.0.1 (M4S Task 19, stdlib only).

The real Claude CLI talks to it through `ANTHROPIC_BASE_URL`. Each model
turn that offers the `Bash` tool gets the next scripted command as a
`tool_use`; once the script is used up the model answers `done`. It records
every request's path, the auth header it carried (what the CLI authenticated
with) and every `tool_result` the CLI sent back (what the command printed).
Nothing leaves the host.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _sse(kind: str, obj: dict[str, Any]) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **obj})}\n\n".encode()


class FakeAnthropic:
    def __init__(self, commands: list[str]) -> None:
        self.commands = list(commands)
        self.paths: list[str] = []
        self.auth: list[str] = []  # "bearer <token>" / "x-api-key <key>" / ""
        self.tool_results: list[dict[str, Any]] = []
        self.bodies: list[str] = []  # every request body, raw (the prompts)
        self._n = 0
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _json(self, obj: Any) -> None:
                out = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self) -> None:
                fake._seen(self.path, self.headers)
                self._json({})

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                with fake._lock:
                    fake.bodies.append(raw.decode("utf-8", "replace"))
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                fake._seen(self.path, self.headers)
                if not self.path.startswith("/v1/messages") or "count_tokens" in (
                    self.path
                ):
                    self._json({"input_tokens": 1})
                    return
                blocks = fake._reply(body)
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    self.wfile.write(fake._stream(blocks))
                else:
                    self._json(fake._message(blocks))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeAnthropic":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _seen(self, path: str, headers: Any) -> None:
        auth = headers.get("authorization") or ""
        key = headers.get("x-api-key") or ""
        with self._lock:
            self.paths.append(path)
            if auth.lower().startswith("bearer "):
                self.auth.append("bearer " + auth[7:])
            elif key:
                self.auth.append("x-api-key " + key)
            else:
                self.auth.append("")

    def _reply(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            seen = {r.get("tool_use_id") for r in self.tool_results}
            for message in body.get("messages") or []:
                content = message.get("content") if isinstance(message, dict) else None
                for block in content if isinstance(content, list) else []:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_result"
                        and block.get("tool_use_id") not in seen
                    ):
                        self.tool_results.append(block)
                        seen.add(block.get("tool_use_id"))
            tools = {
                t.get("name") for t in body.get("tools") or [] if isinstance(t, dict)
            }
            if "Bash" in tools and self.commands:
                self._n += 1
                command = self.commands.pop(0)
                return [
                    {
                        "type": "tool_use",
                        "id": f"toolu_{self._n:04d}",
                        "name": "Bash",
                        "input": {"command": command, "description": "canary"},
                    }
                ]
            return [{"type": "text", "text": "done"}]

    def result_text(self, tool_use_id: str) -> str | None:
        """What the CLI sent back for one tool call (None: not yet)."""
        with self._lock:
            for r in self.tool_results:
                if r.get("tool_use_id") == tool_use_id:
                    content = r.get("content")
                    if isinstance(content, list):
                        return "".join(
                            c.get("text", "") for c in content if isinstance(c, dict)
                        )
                    return str(content or "")
        return None

    @staticmethod
    def _message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
        stop = (
            "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        )
        return {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": blocks,
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    @staticmethod
    def _stream(blocks: list[dict[str, Any]]) -> bytes:
        stop = (
            "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        )
        start = {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        out = [_sse("message_start", {"message": start})]
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                first = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": b["text"]}
            else:
                first = {
                    "type": "tool_use",
                    "id": b["id"],
                    "name": b["name"],
                    "input": {},
                }
                delta = {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(b["input"]),
                }
            out.append(
                _sse("content_block_start", {"index": i, "content_block": first})
            )
            out.append(_sse("content_block_delta", {"index": i, "delta": delta}))
            out.append(_sse("content_block_stop", {"index": i}))
        out.append(
            _sse(
                "message_delta",
                {
                    "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            )
        )
        out.append(_sse("message_stop", {}))
        return b"".join(out)

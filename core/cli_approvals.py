"""One-shot permission replies for live CLI processes, never conversation data."""

from __future__ import annotations

import queue
import secrets
import threading
from collections.abc import Callable
from typing import Any

LineQueue = queue.Queue[str | tuple[str, bool] | None]
_routes: dict[str, LineQueue] = {}
_lock = threading.Lock()


def resolve(request_id: str, approved: bool) -> bool:
    """Wake only the owning subprocess loop. A duplicate cannot write twice."""
    if not isinstance(request_id, str) or type(approved) is not bool:
        return False
    with _lock:
        lines = _routes.pop(request_id, None)
        if lines is None:
            return False
        lines.put((request_id, approved))
        return True


class PendingApprovals:
    def __init__(self, lines: LineQueue) -> None:
        self.lines = lines
        self.requests: dict[str, dict[str, Any]] = {}
        self.replies: dict[str, Callable[[bool], None]] = {}

    def ask(self, tool: str, arguments: dict, reply: Callable[[bool], None]) -> None:
        key = secrets.token_urlsafe(32)
        self.requests[key] = {"id": key, "tool": tool, "arguments": arguments}
        self.replies[key] = reply
        with _lock:
            _routes[key] = self.lines

    def answer(self, key: str, approved: bool) -> None:
        del self.requests[key]
        self.replies.pop(key)(approved)

    def close(self) -> None:
        with _lock:
            for key in self.requests:
                _routes.pop(key, None)


class ClaudeApprovals:
    """Claude's stream-json control protocol, with no session-wide grants."""

    def __init__(self, prompt: str) -> None:
        self.prompt = prompt
        self.finished = False

    def start(self) -> dict:
        return {"type": "user", "message": {"role": "user", "content": self.prompt}}

    def receive(self, line: dict, send: Callable, ask: Callable) -> list[dict]:
        if line.get("type") != "control_request":
            self.finished = line.get("type") == "result"
            return [line]
        request = line["request"]
        request_id = line["request_id"]
        if request.get("subtype") != "can_use_tool":
            raise ValueError("Unsupported Claude Code control request")
        arguments = request["input"]

        def reply(approved: bool) -> None:
            decision = (
                {"behavior": "allow", "updatedInput": arguments}
                if approved
                else {"behavior": "deny", "message": "User denied this tool call."}
            )
            send(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": request_id,
                        "response": decision,
                    },
                },
            )

        ask(request["tool_name"], arguments, reply)
        return []

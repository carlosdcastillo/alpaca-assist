"""One Codex app-server v2 turn, translated to the exec --json event stream.

The caller owns stdio and must configure default_tools_approval_mode="prompt"
on each MCP server. The shell sandbox does not cover MCP tools.
"""

from collections.abc import Callable

Send = Callable[[dict], None]
Ask = Callable[[str, dict, Callable[[bool], None]], None]

_ITEM_TYPES = {
    "agentMessage": "agent_message",
    "reasoning": "reasoning",
    "commandExecution": "command_execution",
    "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call",
    "webSearch": "web_search",
    "plan": "todo_list",
}


def _exec_item(item: dict) -> dict:
    result = {**item, "type": _ITEM_TYPES[item["type"]]}
    if item.get("status") == "declined":
        result["status"] = "failed"
    elif item.get("status") == "inProgress":
        result["status"] = "in_progress"
    if item["type"] == "commandExecution":
        result["aggregated_output"] = result.pop("aggregatedOutput", None) or ""
        result["exit_code"] = result.pop("exitCode", None)
    elif item["type"] == "fileChange":
        result["changes"] = [
            {"path": change["path"], "kind": change["kind"]["type"]}
            for change in item["changes"]
        ]
    return result


class CodexApprovals:
    def __init__(self, model: str, prompt: str, images: list[str], cwd: str | None):
        self.finished = False
        self._thread_params = {
            "model": model,
            "cwd": cwd,
            "ephemeral": True,
            "approvalPolicy": "untrusted",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
        }
        self._input = [
            {"type": "text", "text": prompt, "text_elements": []},
            *({"type": "localImage", "path": path} for path in images),
        ]
        self._thread_id: str | None = None
        self._usage: dict | None = None
        self._changes: dict[str, list] = {}
        self._completed_commands: set[str] = set()

    def start(self) -> dict:
        return {
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "alpaca_assist", "version": "1"}},
        }

    def _fail(self, message: str) -> list[dict]:
        self.finished = True
        return [{"type": "error", "message": message}]

    def receive(self, line: dict, send: Send, ask: Ask) -> list[dict]:
        if self.finished:
            return []
        method = line.get("method")
        params = line.get("params") or {}
        if method and "id" in line:
            # Server request IDs and our client request IDs are independent.
            self._request(line["id"], method, params, send, ask)
            return []
        if not method:
            if "error" in line:
                return self._fail(line["error"]["message"])
            if line.get("id") == 1:
                send({"method": "initialized"})
                send({"id": 2, "method": "thread/start", "params": self._thread_params})
            elif line.get("id") == 2:
                result = line["result"]
                if (
                    result.get("approvalPolicy") != "untrusted"
                    or result.get("approvalsReviewer") != "user"
                    or result.get("sandbox", {}).get("type") != "readOnly"
                ):
                    return self._fail("Codex did not enable manual approval")
                self._thread_id = result["thread"]["id"]
                send(
                    {
                        "id": 3,
                        "method": "turn/start",
                        "params": {"threadId": self._thread_id, "input": self._input},
                    },
                )
                return [{"type": "thread.started", "thread_id": self._thread_id}]
            return []

        if not self._thread_id or params.get("threadId") != self._thread_id:
            return []
        if method == "turn/started":
            return [{"type": "turn.started"}]
        if method in ("item/started", "item/completed"):
            item = params["item"]
            if item["type"] not in _ITEM_TYPES:
                return []
            if item["type"] == "agentMessage" and method == "item/started":
                # The exec consumer extracts text from *both* events.
                item = {**item, "text": ""}
            if item["type"] == "commandExecution" and method == "item/completed":
                # 0.147 can emit both declined and failed for one refusal.
                if item["id"] in self._completed_commands:
                    return []
                self._completed_commands.add(item["id"])
                if item["status"] == "declined" and not item.get("aggregatedOutput"):
                    item = {**item, "aggregatedOutput": "Command declined"}
            if item["type"] == "fileChange":
                if method == "item/started":
                    self._changes[item["id"]] = item["changes"]
                else:
                    self._changes.pop(item["id"], None)
            return [{"type": method.replace("/", "."), "item": _exec_item(item)}]
        if method == "thread/tokenUsage/updated":
            # One ephemeral thread per turn. 'last' excludes earlier tool rounds.
            total = params["tokenUsage"]["total"]
            self._usage = {
                "input_tokens": total["inputTokens"],
                "cached_input_tokens": total["cachedInputTokens"],
                "cache_write_input_tokens": total.get("cacheWriteInputTokens", 0),
                "output_tokens": total["outputTokens"],
            }
        if method == "turn/completed":
            self.finished = True
            turn = params["turn"]
            if turn["status"] != "completed":
                return self._fail(
                    (turn.get("error") or {}).get("message", turn["status"]),
                )
            return [{"type": "turn.completed", "usage": self._usage}]
        return []

    def _request(
        self,
        request_id: int | str,
        method: str,
        params: dict,
        send: Send,
        ask: Ask,
    ) -> None:
        answered = False
        mcp = method == "mcpServer/elicitation/request"

        def decide(allow: bool) -> None:
            nonlocal answered
            if answered or self.finished:
                return
            answered = True
            decision = "accept" if allow is True else "decline"
            result: dict = (
                {"action": decision, "content": {} if allow else None, "_meta": None}
                if mcp
                else {"decision": decision}
            )
            send({"id": request_id, "result": result})

        current = self._thread_id and params.get("threadId") == self._thread_id
        if method == "item/commandExecution/requestApproval":
            if current and params.get("command"):
                ask(
                    "shell",
                    {
                        k: params[k]
                        for k in ("command", "cwd", "reason")
                        if params.get(k)
                    },
                    decide,
                )
            else:
                decide(False)
        elif method == "item/fileChange/requestApproval":
            changes = self._changes.get(params.get("itemId", ""))
            if current and changes and not params.get("grantRoot"):
                ask("edit_files", {"changes": changes}, decide)
            else:
                decide(False)
        elif mcp:
            # Codex encodes tool approvals as empty forms. A generic MCP form
            # or URL is not a yes/no tool decision. There is no itemId here:
            # use this request's own message and parameters, not the last tool.
            meta = params.get("_meta") or {}
            if (
                current
                and params.get("mode") == "form"
                and isinstance(meta, dict)
                and meta.get("codex_approval_kind") == "mcp_tool_call"
                and params.get("requestedSchema")
                == {"type": "object", "properties": {}}
                and params.get("message")
                and params.get("serverName")
            ):
                ask(
                    f"mcp__{params['serverName']}",
                    {
                        "message": params["message"],
                        "arguments": meta.get("tool_params"),
                    },
                    decide,
                )
            else:
                decide(False)
        elif method == "item/permissions/requestApproval":
            send({"id": request_id, "result": {"permissions": {}, "scope": "turn"}})
        else:
            send(
                {
                    "id": request_id,
                    "error": {"code": -32601, "message": "Unsupported request"},
                },
            )

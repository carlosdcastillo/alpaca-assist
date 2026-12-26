"""App-server 0.147 stdio transcript regressions, no Codex install needed."""

from unittest.mock import Mock

import pytest

from core.codex_approvals import CodexApprovals

THREAD = {
    "thread": {"id": "t"},
    "approvalPolicy": "untrusted",
    "approvalsReviewer": "user",
    "sandbox": {"type": "readOnly", "networkAccess": False},
}


@pytest.fixture
def session():
    client = CodexApprovals("model", "prompt", ["/photo"], "/project")
    sent = []
    ask = Mock()
    init = client.start()
    assert init["method"] == "initialize"
    client.receive({"id": init["id"], "result": {}}, sent.append, ask)
    initialized, start = sent
    assert initialized == {"method": "initialized"}
    assert start["method"] == "thread/start"
    assert start["params"] == {
        "model": "model",
        "cwd": "/project",
        "ephemeral": True,
        "sandbox": "read-only",
        "approvalPolicy": "untrusted",
        "approvalsReviewer": "user",
    }
    events = client.receive({"id": start["id"], "result": THREAD}, sent.append, ask)
    assert events == [{"type": "thread.started", "thread_id": "t"}]
    assert sent[-1]["method"] == "turn/start"
    assert sent[-1]["params"] == {
        "threadId": "t",
        "input": [
            {"type": "text", "text": "prompt", "text_elements": []},
            {"type": "localImage", "path": "/photo"},
        ],
    }
    sent.clear()

    def feed(method, request_id=None, **params):
        line = {"method": method, "params": {"threadId": "t", **params}}
        if request_id is not None:
            line["id"] = request_id
        return client.receive(line, sent.append, ask)

    return client, feed, sent, ask


def test_concurrent_one_shot_decisions(session):
    _, feed, sent, ask = session
    feed("item/commandExecution/requestApproval", 0, command="touch a", cwd="/work")
    feed("item/commandExecution/requestApproval", 1, command="touch b")
    first, second = ask.call_args_list
    assert first.args[:2] == ("shell", {"command": "touch a", "cwd": "/work"})
    assert not sent
    second.args[2](False)
    first.args[2](True)
    second.args[2](True)
    assert sent == [
        {"id": 1, "result": {"decision": "decline"}},
        {"id": 0, "result": {"decision": "accept"}},
    ]


def test_patch_review_includes_diff_but_exec_event_does_not(session):
    _, feed, sent, ask = session
    changes = [{"path": "/file", "kind": {"type": "add"}, "diff": "hello"}]
    item = {"type": "fileChange", "id": "f", "changes": changes}
    feed("item/started", item=item)
    feed("item/fileChange/requestApproval", "r", itemId="f")
    assert ask.call_args.args[:2] == ("edit_files", {"changes": changes})
    assert not sent
    ask.call_args.args[2](True)
    assert sent == [{"id": "r", "result": {"decision": "accept"}}]
    (event,) = feed("item/completed", item=item)
    assert event["item"]["changes"] == [{"path": "/file", "kind": "add"}]
    feed("item/fileChange/requestApproval", 4, itemId="f")
    assert sent[-1]["result"] == {"decision": "decline"}


@pytest.mark.parametrize("allow", [False, True])
def test_mcp_approval_form(session, allow):
    _, feed, sent, ask = session
    message = 'Allow the fixture MCP server to run tool "ping"?'
    feed(
        "mcpServer/elicitation/request",
        7,
        serverName="fixture",
        mode="form",
        message=message,
        requestedSchema={"type": "object", "properties": {}},
        _meta={"codex_approval_kind": "mcp_tool_call", "tool_params": {"x": 1}},
    )
    assert not sent
    assert ask.call_args.args[:2] == (
        "mcp__fixture",
        {"message": message, "arguments": {"x": 1}},
    )
    ask.call_args.args[2](allow)
    assert sent[0]["result"] == {
        "action": "accept" if allow else "decline",
        "content": {} if allow else None,
        "_meta": None,
    }


def test_unsupported_requests_never_grant(session):
    _, feed, sent, ask = session
    feed(
        "item/permissions/requestApproval",
        1,
        permissions={"network": {"enabled": True}},
    )
    feed("mcpServer/elicitation/request", 2, mode="url")
    feed("item/commandExecution/requestApproval", 3, threadId="other", command="x")
    feed("item/tool/call", 4)
    ask.assert_not_called()
    assert sent[0]["result"]["permissions"] == {}
    assert sent[1]["result"]["action"] == "decline"
    assert sent[2]["result"]["decision"] == "decline"
    assert sent[3]["error"]["code"] == -32601


def test_exec_stream_has_one_tool_one_message_and_total_usage(session):
    client, feed, _, _ = session
    assert feed("turn/started") == [{"type": "turn.started"}]
    cmd = dict(
        type="commandExecution",
        id="c",
        status="completed",
        aggregatedOutput="ok",
        exitCode=0,
    )
    (event,) = feed("item/completed", item=cmd)
    assert event["item"]["type"] == "command_execution"
    assert event["item"]["aggregated_output"] == "ok"
    assert event["item"]["exit_code"] == 0
    assert not feed("item/completed", item=cmd)
    msg = dict(type="agentMessage", id="m", text="answer")
    assert not feed("item/started", item=msg)[0]["item"]["text"]
    assert feed("item/completed", item=msg)[0]["item"]["text"] == "answer"
    total = dict(
        inputTokens=42,
        cachedInputTokens=2,
        cacheWriteInputTokens=1,
        outputTokens=12,
    )
    feed("thread/tokenUsage/updated", tokenUsage={"total": total, "last": {}})
    assert not client.finished
    assert feed("turn/completed", turn={"status": "completed"}) == [
        {
            "type": "turn.completed",
            "usage": dict(
                input_tokens=42,
                cached_input_tokens=2,
                cache_write_input_tokens=1,
                output_tokens=12,
            ),
        },
    ]
    assert client.finished


def test_failed_turn_stops_pending_replies(session):
    client, feed, sent, ask = session
    feed("item/commandExecution/requestApproval", 0, command="touch a")
    events = feed(
        "turn/completed",
        turn={"status": "failed", "error": {"message": "offline"}},
    )
    assert events == [{"type": "error", "message": "offline"}]
    assert client.finished
    ask.call_args.args[2](True)
    assert not sent


@pytest.mark.parametrize(
    "reply",
    [
        {"error": {"message": "bad config"}},
        {"result": {**THREAD, "approvalPolicy": "never"}},
    ],
)
def test_startup_fails_closed(reply):
    client = CodexApprovals("model", "prompt", [], None)
    sent = []
    assert client.receive({"id": 2, **reply}, sent.append, Mock())[0]["type"] == "error"
    assert client.finished and not sent

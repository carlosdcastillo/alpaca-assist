from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from anthropic_ollama_server import SYSTEM_PROMPT
from anthropic_ollama_server import ClaudeCodeCLIClient
from anthropic_ollama_server import CodexCLIClient
from anthropic_ollama_server import OllamaRequestHandler
from anthropic_ollama_server import _build_claude_mcp_config_file
from anthropic_ollama_server import _codex_mcp_overrides
from anthropic_ollama_server import _extract_claude_cli_usage
from anthropic_ollama_server import _extract_codex_cli_usage
from anthropic_ollama_server import _run_cli_jsonl
from core.chat_tab_streaming import StreamingHandler
from core.cli_approvals import ClaudeApprovals
from core.cli_approvals import resolve
from image_tool_result import encode_image_result

PROJECT_SYSTEM_BLOCKS = [
    {"type": "text", "text": "Base instructions."},
    {
        "type": "text",
        "text": "RUNBOOK: Always test.\nSPINUP: Install dependencies.",
    },
]


@pytest.mark.parametrize(
    ("client", "model", "executable"),
    [
        (ClaudeCodeCLIClient(), "claude-code/sonnet", "claude"),
        (CodexCLIClient(), "codex/gpt-5.6-sol", "codex"),
    ],
)
def test_cli_clients_receive_project_instructions_and_workspace(
    client: ClaudeCodeCLIClient | CodexCLIClient,
    model: str,
    executable: str,
) -> None:
    workspace = "/srv/workspaces/alpaca-session"
    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter(()),
        ) as run_cli,
    ):
        list(
            client.stream_complete(
                messages=[{"role": "user", "content": "Fix the bug."}],
                model=model,
                system=PROJECT_SYSTEM_BLOCKS,
                working_directory=workspace,
            ),
        )

    command, prompt, actual_workspace = run_cli.call_args.args
    assert command[0] == executable
    assert prompt == "User: Fix the bug."
    assert actual_workspace == workspace
    if executable == "claude":
        assert "--dangerously-skip-permissions" in command
        system_text = command[command.index("--append-system-prompt") + 1]
    else:
        assert "--approve-for-me" in command
        config_value = command[command.index("-c") + 1]
        key, encoded_system = config_value.split("=", 1)
        assert key == "developer_instructions"
        system_text = json.loads(encoded_system)
    assert "RUNBOOK: Always test." in system_text
    assert "SPINUP: Install dependencies." in system_text


@pytest.mark.parametrize("approved", [True, False, None])
def test_interactive_stdin_resumes_once_or_stops(tmp_path, approved) -> None:
    marker = tmp_path / "decision.json"
    child = """
import json, sys
from pathlib import Path
assert json.loads(input())['message']['content'] == 'test'
print(json.dumps({'type':'control_request','request_id':'cli-id', 'request':{
    'subtype':'can_use_tool','tool_name':'Bash','input':{'command':'example'}
}}), flush=True)
Path('decision.json').write_text(input())
print(json.dumps({'type':'result'}), flush=True)
"""
    stream = _run_cli_jsonl(
        [sys.executable, "-c", child],
        "test",
        str(tmp_path),
        interactive=ClaudeApprovals("test"),
    )
    try:
        (request,) = next(stream)["requests"]
        assert request["arguments"] == {"command": "example"}
        assert not marker.exists()
        if approved is not None:
            assert resolve(request["id"], approved)
            assert not resolve(request["id"], not approved)
            assert next(stream)["requests"] == []
            assert list(stream) == [{"type": "result"}]
            reply = json.loads(marker.read_text())["response"]
            assert reply["request_id"] == "cli-id"
            assert reply["response"]["behavior"] == ("allow" if approved else "deny")
            if approved:
                assert reply["response"]["updatedInput"] == request["arguments"]
    finally:
        stream.close()
    assert not resolve(request["id"], True)
    assert marker.exists() == (approved is not None)


@pytest.mark.parametrize("client", [ClaudeCodeCLIClient(), CodexCLIClient()])
def test_manual_cli_uses_interactive_permission_protocol(client) -> None:
    with patch("anthropic_ollama_server._run_cli_jsonl", return_value=[]) as run:
        list(client.stream_complete(auto_approve=False))
    command = run.call_args.args[0]
    assert run.call_args.kwargs["interactive"] is not None
    if command[0] == "claude":
        assert "--dangerously-skip-permissions" not in command
        assert command[command.index("--permission-prompt-tool") + 1] == "stdio"
        assert "--strict-mcp-config" in command
        assert "--mcp-config" in command
    else:
        assert "--approve-for-me" not in command
        assert command[1] == "app-server"
        assert (
            'mcp_servers.alpaca-media.default_tools_approval_mode="prompt"' in command
        )


@pytest.mark.parametrize(
    ("client", "model"),
    [
        (ClaudeCodeCLIClient(), "claude-code/sonnet"),
        (CodexCLIClient(), "codex/gpt-5.6-sol"),
    ],
)
def test_cli_clients_forward_heartbeats(
    client: ClaudeCodeCLIClient | CodexCLIClient,
    model: str,
) -> None:
    # A silent CLI tool call (e.g. rendering images/videos) can run long
    # enough that the client-side watchdog would warn without a heartbeat;
    # _run_cli_jsonl's heartbeats keep that from firing, but only if both
    # CLI client classes actually forward them instead of swallowing them
    # as an unknown event.
    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter([{"type": "cli_heartbeat"}]),
        ),
    ):
        events = list(
            client.stream_complete(
                messages=[{"role": "user", "content": "hi"}],
                model=model,
            ),
        )

    assert {"type": "cli_heartbeat"} in events


def _streamed_text(events: list[dict[str, Any]]) -> str:
    return "".join(
        str(event.get("delta", {}).get("text", ""))
        for event in events
        if event.get("type") == "content_block_delta"
        and isinstance(event.get("delta"), dict)
    )


def test_claude_cli_separates_assistant_messages_around_hidden_tool_call() -> None:
    cli_events = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"usage": {}}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "session file"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "."},
            },
        },
        {
            "type": "stream_event",
            "event": {"type": "content_block_stop", "index": 0},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "name": "surface_open"},
            },
        },
        {
            "type": "stream_event",
            "event": {"type": "content_block_stop", "index": 1},
        },
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"usage": {}}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "The surface is open."},
            },
        },
    ]

    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter(cli_events),
        ),
    ):
        events = list(
            ClaudeCodeCLIClient().stream_complete(
                messages=[{"role": "user", "content": "Open the surface."}],
            ),
        )

    assert _streamed_text(events) == "session file.\n\nThe surface is open."


def test_codex_cli_separates_agent_messages_around_hidden_tool_call() -> None:
    cli_events = [
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "session file."},
        },
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "name": "surface_open"},
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "The surface is open."},
        },
    ]

    with patch(
        "anthropic_ollama_server._run_cli_jsonl",
        return_value=iter(cli_events),
    ):
        events = list(
            CodexCLIClient().stream_complete(
                messages=[{"role": "user", "content": "Open the surface."}],
            ),
        )

    assert _streamed_text(events) == "session file.\n\nThe surface is open."


def test_claude_cli_reports_whole_agent_tree_usage_from_result() -> None:
    result = {
        "type": "result",
        "usage": {
            "input_tokens": 1,
            "cache_read_input_tokens": 2,
            "output_tokens": 3,
        },
        "modelUsage": {
            "claude-sonnet": {
                "inputTokens": 100,
                "cacheReadInputTokens": 800,
                "cacheCreationInputTokens": 50,
                "outputTokens": 40,
            },
            "claude-haiku": {
                "inputTokens": 20,
                "cacheReadInputTokens": 30,
                "cacheCreationInputTokens": 0,
                "outputTokens": 10,
            },
        },
    }

    assert _extract_claude_cli_usage(result) == {
        "input_token_count": 1000,
        "cached_input_token_count": 880,
        "output_token_count": 50,
    }

    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter([result]),
        ),
    ):
        events = list(ClaudeCodeCLIClient().stream_complete())

    assert {"type": "cli_usage", "usage": _extract_claude_cli_usage(result)} in events


def test_codex_cli_reports_turn_usage_without_double_counting_subsets() -> None:
    completed = {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 100,
            "cached_input_tokens": 40,
            "cache_write_input_tokens": 10,
            "output_tokens": 30,
            "reasoning_output_tokens": 20,
        },
    }

    assert _extract_codex_cli_usage(completed) == {
        "input_token_count": 100,
        "cached_input_token_count": 50,
        "output_token_count": 30,
    }

    with patch(
        "anthropic_ollama_server._run_cli_jsonl",
        return_value=iter([completed]),
    ):
        events = list(CodexCLIClient().stream_complete())

    assert {"type": "cli_usage", "usage": _extract_codex_cli_usage(completed)} in events


def test_proxy_dispatches_the_project_workspace_to_the_selected_backend() -> None:
    backend = MagicMock()
    backend.stream_complete.return_value = iter(())
    handler = object.__new__(OllamaRequestHandler)
    handler._process_stream = MagicMock()  # type: ignore[method-assign]

    with patch("anthropic_ollama_server.get_client_for_model", return_value=backend):
        handler._handle_request_with_tools(
            messages=[{"role": "user", "content": "Fix the bug."}],
            tools=[],
            model="codex/gpt-5.6-sol",
            request_system="project instructions",
            working_directory="/srv/workspaces/alpaca-session",
            pack_control="/tmp/controller-private.json",
        )

    assert (
        backend.stream_complete.call_args.kwargs["working_directory"]
        == "/srv/workspaces/alpaca-session"
    )
    assert (
        backend.stream_complete.call_args.kwargs["pack_control"]
        == "/tmp/controller-private.json"
    )
    system = backend.stream_complete.call_args.kwargs["system"]
    assert system[0]["text"] == SYSTEM_PROMPT
    assert "without extra workspace discovery" in system[0]["text"]
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert system[1] == {"type": "text", "text": "project instructions"}


@pytest.mark.parametrize(
    ("model", "strict", "expected_status"),
    [
        ("not-a-model", True, 500),
        ("not-a-model", False, 200),
        ("claude-code/sonnet", True, 200),
    ],
)
def test_task_requests_refuse_model_fallback_without_changing_regular_requests(
    model,
    strict,
    expected_status,
) -> None:
    from http.server import ThreadingHTTPServer

    import requests

    backend = MagicMock()
    backend.stream_complete.return_value = iter(())
    server = ThreadingHTTPServer(("127.0.0.1", 0), OllamaRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch(
            "anthropic_ollama_server.get_client_for_model",
            return_value=backend,
        ):
            response = requests.post(
                f"http://127.0.0.1:{server.server_port}/api/chat",
                json={"model": model, "messages": [], "require_exact_model": strict},
                timeout=5,
            )
        assert response.status_code == expected_status
        if expected_status == 500:
            assert "would fall back" in response.text
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.parametrize("workspace", [None, "/srv/workspaces/alpaca-session"])
def test_initial_request_sends_only_a_project_workspace(workspace: str | None) -> None:
    chat = SimpleNamespace(
        stop_streaming_flag=threading.Event(),
        preferences={"api_url": "http://example.test", "model": "codex/test"},
        conversation_id=42,
        workspace_path=workspace,
        _streaming=True,
        is_streaming=True,
        on_streaming_complete=MagicMock(),
        on_streaming_error=MagicMock(),
    )
    tool_handler = MagicMock()
    tool_handler.prepare_continuation_messages.return_value = [
        {"role": "user", "content": "Fix the bug."},
    ]
    processor = MagicMock()
    handler = StreamingHandler(chat, tool_handler, processor)  # type: ignore[arg-type]

    with patch(
        "core.chat_tab_streaming.requests.post",
        return_value=MagicMock(),
    ) as post:
        handler._fetch_response(0, {"model": "codex/test"}, [], "project prompt")

    payload = post.call_args.kwargs["json"]
    if workspace:
        assert payload["working_directory"] == workspace
    else:
        assert "working_directory" not in payload


@pytest.mark.parametrize(
    "surface_socket",
    [None, "/home/carlos/.alpaca_pack/s1/surfaces/control.sock"],
)
def test_initial_request_forwards_the_surface_socket(
    surface_socket: str | None,
) -> None:
    """Only a Pack tab's daemon sets tab.surface_socket (pack_daemon.py);
    a plain local tab has no such attribute, and the payload must not
    fabricate one -- surface_mcp_server.py's own "not a Pack tab" message
    depends on that key being genuinely absent, not an empty string.
    """
    chat = SimpleNamespace(
        stop_streaming_flag=threading.Event(),
        preferences={"api_url": "http://example.test", "model": "codex/test"},
        conversation_id=42,
        workspace_path="/srv/workspaces/alpaca-session",
        surface_socket=surface_socket,
        _streaming=True,
        is_streaming=True,
        on_streaming_complete=MagicMock(),
        on_streaming_error=MagicMock(),
    )
    tool_handler = MagicMock()
    tool_handler.prepare_continuation_messages.return_value = [
        {"role": "user", "content": "Fix the bug."},
    ]
    processor = MagicMock()
    handler = StreamingHandler(chat, tool_handler, processor)  # type: ignore[arg-type]

    with patch(
        "core.chat_tab_streaming.requests.post",
        return_value=MagicMock(),
    ) as post:
        handler._fetch_response(0, {"model": "codex/test"}, [], "project prompt")

    payload = post.call_args.kwargs["json"]
    if surface_socket:
        assert payload["surface_socket"] == surface_socket
    else:
        assert "surface_socket" not in payload


def test_continuation_keeps_project_workspace_and_system_prompt() -> None:
    app_core = MagicMock()
    app_core.api = None
    app_core.get_available_mcp_tools.return_value = []
    app_core.get_system_prompt.return_value = "RUNBOOK and first-turn SPINUP"
    chat = SimpleNamespace(
        stop_streaming_flag=threading.Event(),
        preferences={"api_url": "http://example.test", "model": "codex/test"},
        conversation_id=42,
        workspace_path="/srv/workspaces/alpaca-session",
        _app_core=app_core,
        _streaming=True,
        is_streaming=True,
        on_streaming_complete=MagicMock(),
        on_streaming_error=MagicMock(),
    )
    tool_handler = MagicMock()
    tool_handler.prepare_continuation_messages.return_value = [
        {"role": "user", "content": "Fix the bug."},
    ]
    processor = MagicMock()
    handler = StreamingHandler(chat, tool_handler, processor)  # type: ignore[arg-type]

    with patch(
        "core.chat_tab_streaming.requests.post",
        return_value=MagicMock(),
    ) as post:
        handler.continue_streaming(0)

    payload = post.call_args.kwargs["json"]
    assert payload["working_directory"] == "/srv/workspaces/alpaca-session"
    assert payload["system"] == "RUNBOOK and first-turn SPINUP"


@pytest.mark.parametrize(
    ("client", "model", "executable"),
    [
        (ClaudeCodeCLIClient(), "claude-code/sonnet", "claude"),
        (CodexCLIClient(), "codex/gpt-5.6-sol", "codex"),
    ],
)
def test_cli_clients_materialize_user_images(
    client: ClaudeCodeCLIClient | CodexCLIClient,
    model: str,
    executable: str,
) -> None:
    # 1x1 PNG
    image = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    image_result = encode_image_result("image/png", image, "Generated drawing")

    def inspect_images(command, prompt, workspace, **kwargs):
        import base64
        import re

        paths = re.findall(r"Attached image: (.+)", prompt)
        assert len(paths) == 2
        assert len(set(paths)) == 2
        assert all(Path(path).read_bytes() == base64.b64decode(image) for path in paths)
        assert image not in prompt
        assert "@@ALPACA_IMAGE_RESULT@@" not in prompt
        assert "Generated drawing" in prompt
        assert "Describe it" in prompt
        return iter(())

    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            side_effect=inspect_images,
        ) as run_cli,
    ):
        list(
            client.stream_complete(
                messages=[
                    {"role": "user", "content": "Describe it", "images": [image]},
                    {
                        "role": "tool_result",
                        "content": "Tool execution result:\n"
                        + json.dumps(
                            {"content": [{"type": "text", "text": image_result}]},
                        ),
                    },
                ],
                model=model,
            ),
        )

    command, prompt, _workspace = run_cli.call_args.args
    assert command[0] == executable
    assert "Attached image:" in prompt
    if executable == "codex":
        assert "--image" in command


def test_cli_mcp_config_always_includes_media_bridge(tmp_path: Path) -> None:
    event_path = str(tmp_path / "events.jsonl")
    config_path = _build_claude_mcp_config_file(event_path, "/workspace")
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    media = config["mcpServers"]["alpaca-media"]
    assert media["env"]["ALPACA_CLI_MEDIA_EVENTS"] == event_path
    assert media["env"]["ALPACA_WORKSPACE"] == "/workspace"
    assert media["args"][0].endswith("cli_media_mcp_server.py")

    overrides = _codex_mcp_overrides(event_path, "/workspace")
    # Unquoted: codex's `-c key=value` splits the dotted key on literal
    # dots itself rather than parsing it as TOML, so a quoted name segment
    # ends up with its quote characters baked into the registered server
    # name — silently dropping it from the tools offered to the model
    # (confirmed against a real codex-cli 0.147.0 binary via
    # `codex mcp list --json`).
    assert any("mcp_servers.alpaca-media.command=" in value for value in overrides)
    assert not any('"alpaca-media"' in value for value in overrides)
    assert any("ALPACA_CLI_MEDIA_EVENTS" in value for value in overrides)


def test_cli_mcp_config_includes_conversation_history_with_absolute_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    event_path = str(tmp_path / "events.jsonl")
    config_path = _build_claude_mcp_config_file(event_path, "/other/workspace")
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    history = config["mcpServers"]["conversation-history"]
    assert history["command"] == sys.executable
    assert Path(history["args"][0]).is_absolute()
    assert history["args"][0].endswith("conversation_mcp_server.py")
    assert history["env"]["ALPACA_CONVERSATIONS_DB"] == str(
        tmp_path / "conversations.db",
    )

    overrides = _codex_mcp_overrides(event_path, "/other/workspace")
    assert any(
        "mcp_servers.conversation-history.command=" in value for value in overrides
    )
    assert any(
        "mcp_servers.conversation-history.env.ALPACA_CONVERSATIONS_DB=" in value
        for value in overrides
    )


def test_cli_mcp_config_uses_pack_session_conversation_database(
    tmp_path: Path,
) -> None:
    session_dir = tmp_path / "pack-session"
    socket_path = session_dir / "surfaces" / "control.sock"
    config_path = _build_claude_mcp_config_file(
        str(tmp_path / "events.jsonl"),
        "/workspace",
        str(socket_path),
    )
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    history = config["mcpServers"]["conversation-history"]
    assert history["env"]["ALPACA_CONVERSATIONS_DB"] == str(
        session_dir / "conversations.db",
    )


def test_cli_mcp_config_surface_server_is_absolute_regardless_of_cwd(
    tmp_path: Path,
) -> None:
    """A bare "python" / relative "surface_mcp_server.py" from a raw
    mcp_servers.json entry would only resolve by accident, since the CLI
    subprocess's cwd is the workspace, not the repo -- confirmed as the
    actual cause of a live failure where the model had no surface_open tool
    and fell back to a raw shell command instead.
    """
    config_path = _build_claude_mcp_config_file(
        str(tmp_path / "events.jsonl"),
        None,
        str(tmp_path / "surfaces" / "control.sock"),
    )
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    surface = config["mcpServers"]["alpaca-surface"]
    assert surface["command"] == sys.executable
    assert Path(surface["args"][0]).is_absolute()
    assert surface["args"][0].endswith("surface_mcp_server.py")
    assert Path(surface["args"][0]).is_file()


def test_cli_mcp_config_surface_server_carries_the_session_socket(
    tmp_path: Path,
) -> None:
    """The CLI subprocess's own cwd is the workspace, not the Pack session
    directory, so SurfaceControlClient.discover() can't find the right
    socket by itself once more than one Pack tab is open on the same host
    (confirmed live: 7 concurrent sessions, discover() returning None for
    every one). The exact socket path must ride along as an env var.
    """
    socket_path = str(tmp_path / "surfaces" / "control.sock")
    config_path = _build_claude_mcp_config_file(
        str(tmp_path / "events.jsonl"),
        "/workspace",
        socket_path,
    )
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    surface = config["mcpServers"]["alpaca-surface"]
    assert surface["env"]["ALPACA_SURFACE_SOCKET"] == socket_path

    overrides = _codex_mcp_overrides(
        str(tmp_path / "events.jsonl"),
        "/workspace",
        socket_path,
    )
    assert any(
        f"mcp_servers.alpaca-surface.env.ALPACA_SURFACE_SOCKET={json.dumps(socket_path)}"
        in value
        for value in overrides
    )


def test_cli_mcp_config_surface_server_gets_the_media_event_channel_too(
    tmp_path: Path,
) -> None:
    """Without ALPACA_CLI_MEDIA_EVENTS, surface_mcp_server.py's own
    _record_event has nowhere to write, and a CLI-backed model's
    surface_open result never reaches Alpaca's chat_state at all (confirmed
    live: the model improvised a broken markdown image instead of a real
    live-surface card).
    """
    event_path = str(tmp_path / "events.jsonl")
    config_path = _build_claude_mcp_config_file(
        event_path,
        None,
        str(tmp_path / "surfaces" / "control.sock"),
    )
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    surface = config["mcpServers"]["alpaca-surface"]
    assert surface["env"]["ALPACA_CLI_MEDIA_EVENTS"] == event_path


def test_cli_mcp_config_omits_surface_server_without_a_socket(
    tmp_path: Path,
) -> None:
    """No surface_socket means no Pack daemon set one (see
    pack_daemon.py's tab.surface_socket) -- this is a local tab, where
    surfaces can never work at all (no Xvfb/x11vnc on Windows, or without
    a remote host in the first place). Registering the server there is
    pure risk for zero benefit: an extra MCP subprocess, spawned on every
    single CLI turn, importing a module tree that has only ever been
    exercised inside a Pack session -- confirmed as unrelated but
    concerning after a real local read-timeout incident prompted auditing
    every unconditional per-turn subprocess spawn.
    """
    config_path = _build_claude_mcp_config_file(str(tmp_path / "events.jsonl"), None)
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    assert "alpaca-surface" not in config["mcpServers"]
    # alpaca-media is unrelated to surfaces and must be unaffected.
    assert "alpaca-media" in config["mcpServers"]


def test_cli_mcp_config_surface_server_overrides_a_raw_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale hand-written mcp_servers.json entry (bare command, relative
    path) must not win over the absolute one this module always registers.
    """
    mcp_file = tmp_path / "mcp_servers.json"
    mcp_file.write_text(
        json.dumps(
            {"alpaca-surface": {"command": ["python", "surface_mcp_server.py"]}},
        ),
    )
    monkeypatch.setattr(
        "anthropic_ollama_server.MCP_SERVERS_FILE",
        str(mcp_file),
    )

    config_path = _build_claude_mcp_config_file(
        str(tmp_path / "events.jsonl"),
        None,
        str(tmp_path / "surfaces" / "control.sock"),
    )
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    assert config["mcpServers"]["alpaca-surface"]["command"] == sys.executable


def test_cli_jsonl_forwards_media_side_channel(tmp_path: Path) -> None:
    event_path = tmp_path / "events.jsonl"
    event = {"type": "alpaca_tool_event", "id": "media-1"}
    event_path.write_text(json.dumps(event) + "\n")
    command = [
        sys.executable,
        "-c",
        "import json; print(json.dumps({'type': 'result'}))",
    ]

    output = list(
        _run_cli_jsonl(
            command,
            "",
            media_event_path=str(event_path),
        ),
    )

    assert output == [event, {"type": "result"}]


def test_cli_jsonl_emits_heartbeats_during_a_silent_gap() -> None:
    # A CLI tool call (e.g. rendering several images/videos) can run for
    # minutes without printing a line; heartbeats are what keep the local
    # watchdog from warning during that entirely-legitimate silence. A low
    # heartbeat interval here stands in for the real one so the test
    # doesn't sleep long.
    command = [
        sys.executable,
        "-c",
        "import time, json; time.sleep(0.3); print(json.dumps({'type': 'result'}))",
    ]

    with patch("anthropic_ollama_server._CLI_HEARTBEAT_INTERVAL_SECS", 0.05):
        output = list(_run_cli_jsonl(command, ""))

    assert output[-1] == {"type": "result"}
    assert output[:-1] == [{"type": "cli_heartbeat"}] * (len(output) - 1)
    assert len(output) > 1


def test_cli_mcp_config_registers_artifacts_for_a_local_tab(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlike surfaces, artifacts need no remote display and no daemon --
    publishing is filesystem work on a path this process already reaches.
    Gating them on surface_socket only ever meant "you happen to be in a
    Pack session," which was never a real dependency.
    """
    monkeypatch.chdir(tmp_path)
    config_path = _build_claude_mcp_config_file(str(tmp_path / "events.jsonl"), None)
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    artifact = config["mcpServers"]["alpaca-artifact"]
    assert "ALPACA_ARTIFACT_SOCKET" not in artifact["env"]
    # Absolute: the CLI subprocess runs with the workspace as its cwd, so a
    # relative root would scatter artifacts where attach can never find them.
    root = Path(artifact["env"]["ALPACA_ARTIFACT_ROOT"])
    assert root.is_absolute()
    assert root == tmp_path.resolve()


def test_cli_mcp_config_keeps_the_socket_for_a_pack_tab(tmp_path: Path) -> None:
    config_path = _build_claude_mcp_config_file(
        str(tmp_path / "events.jsonl"),
        None,
        str(tmp_path / "session" / "surfaces" / "control.sock"),
    )
    try:
        config = json.loads(Path(config_path).read_text())
    finally:
        Path(config_path).unlink()

    env = config["mcpServers"]["alpaca-artifact"]["env"]
    assert env["ALPACA_ARTIFACT_SOCKET"] == str(
        tmp_path / "session" / "artifacts" / "control.sock",
    )
    assert "ALPACA_ARTIFACT_ROOT" not in env


def _activity(agent: str, state: str, tool: str = "", detail: str = "") -> dict:
    return {
        "type": "cli_activity",
        "agent": agent,
        "state": state,
        "tool": tool,
        "detail": detail,
    }


def test_claude_cli_mirrors_its_own_tool_calls_as_folds() -> None:
    """The CLI runs these itself, so Alpaca never dispatched them and had
    nothing to fold -- the turn rendered as bare prose with the work
    invisible. These arrive on the completed-call side channel, which
    chat_tab_processor renders without handing anything to the tool
    executor, so mirroring them cannot cause double execution.
    """
    cli_events = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Checking."},
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "Read",
                        "input": {"file_path": "/tmp/a.py"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": [{"type": "text", "text": "print(1)"}],
                    },
                ],
            },
        },
    ]

    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter(cli_events),
        ),
    ):
        events = list(ClaudeCodeCLIClient().stream_complete())

    assert events == [
        _activity("Claude Code", "starting"),
        _activity("Claude Code", "tool", "Read", "/tmp/a.py"),
        {
            "type": "alpaca_tool_event",
            "id": "toolu_01",
            "name": "Read",
            "arguments": {"file_path": "/tmp/a.py"},
            "result": "print(1)",
        },
        _activity("Claude Code", "thinking"),
    ]


def test_claude_cli_leaves_alpaca_mcp_calls_to_their_own_side_channel() -> None:
    """cli_media_mcp_server (and the surface/artifact servers) already write
    a richer completed-call record carrying the sentinels Alpaca renders.
    Mirroring the CLI's view of the same call would fold it twice.
    """
    cli_events = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_02",
                        "name": "mcp__alpaca-media__view_image",
                        "input": {"path": "a.png"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_02",
                        "content": "sentinel",
                    },
                ],
            },
        },
    ]

    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter(cli_events),
        ),
    ):
        events = list(ClaudeCodeCLIClient().stream_complete())

    # No fold, but the call is still visible as live activity while it runs.
    assert events == [
        _activity("Claude Code", "starting"),
        _activity("Claude Code", "tool", "alpaca-media · view_image", "a.png"),
        _activity("Claude Code", "thinking"),
    ]


def test_claude_cli_folds_pack_task_calls_which_report_nothing_themselves() -> None:
    """alpaca-pack-tasks writes no side-channel record, so hiding it like the
    self-reporting alpaca servers made every child-task start invisible."""
    cli_events = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_03",
                        "name": "mcp__alpaca-pack-tasks__start_pack_task",
                        "input": {"prompt": "Fix the build"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_03",
                        "content": '{"task_id": "t1"}',
                    },
                ],
            },
        },
    ]

    with (
        patch(
            "anthropic_ollama_server._build_claude_mcp_config_file",
            return_value=None,
        ),
        patch(
            "anthropic_ollama_server._run_cli_jsonl",
            return_value=iter(cli_events),
        ),
    ):
        events = list(ClaudeCodeCLIClient().stream_complete())

    folds = [e for e in events if e["type"] == "alpaca_tool_event"]
    assert folds == [
        {
            "type": "alpaca_tool_event",
            "id": "toolu_03",
            "name": "mcp__alpaca-pack-tasks__start_pack_task",
            "arguments": {"prompt": "Fix the build"},
            "result": '{"task_id": "t1"}',
        },
    ]


def test_codex_cli_mirrors_its_completed_tool_items_as_folds() -> None:
    """Event shapes copied from a real codex-cli 0.177.4 --json run."""
    cli_events = [
        {"type": "thread.started", "thread_id": "th1"},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {
                "id": "item_3",
                "type": "command_execution",
                "command": "/bin/bash -lc 'ls missing-file'",
                "aggregated_output": "ls: cannot access 'missing-file'\n",
                "exit_code": 2,
                "status": "failed",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "item_4",
                "type": "mcp_tool_call",
                "server": "simple-tools",
                "tool": "summarize_python_file",
                "arguments": {"file_path": "/w/greet.py"},
                "result": {"content": [{"type": "text", "text": "1 function"}]},
                "error": None,
                "status": "completed",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "item_5",
                "type": "mcp_tool_call",
                "server": "alpaca-media",
                "tool": "view_image",
                "arguments": {"path": "a.png"},
                "result": {"content": [{"type": "text", "text": "sentinel"}]},
                "status": "completed",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "item_7",
                "type": "file_change",
                "changes": [
                    {"path": "/w/f.txt", "kind": "update"},
                    {"path": "/w/new.txt", "kind": "add"},
                ],
                "status": "completed",
            },
        },
    ]

    with patch(
        "anthropic_ollama_server._run_cli_jsonl",
        return_value=iter(cli_events),
    ):
        events = list(CodexCLIClient().stream_complete())

    folds = [e for e in events if e["type"] == "alpaca_tool_event"]
    assert folds == [
        {
            "type": "alpaca_tool_event",
            "id": "th1-item_3",
            "name": "shell",
            "arguments": {"command": "ls missing-file"},
            "result": "[tool error]\n[exit code 2]\nls: cannot access 'missing-file'\n",
        },
        {
            "type": "alpaca_tool_event",
            "id": "th1-item_4",
            "name": "mcp__simple-tools__summarize_python_file",
            "arguments": {"file_path": "/w/greet.py"},
            "result": "1 function",
        },
        # alpaca-media (item_5) folds itself through the side channel.
        {
            "type": "alpaca_tool_event",
            "id": "th1-item_7",
            "name": "edit_files",
            "arguments": {"path": "/w/f.txt, /w/new.txt"},
            "result": "update /w/f.txt\nadd /w/new.txt",
        },
    ]


def test_claude_cli_tool_folds_are_bounded_and_never_empty() -> None:
    """Every fold is persisted and replayed on each later turn, so an
    unbounded `Read` of a large file gets paid for repeatedly.
    core.tool_output_gate can't help here -- the CLI ran the tool, so the
    result never passes through it. And chat_tab_processor drops an event
    whose result is empty, which would silently lose the fold entirely.
    """
    from anthropic_ollama_server import _CLI_TOOL_ARG_MAX_CHARS
    from anthropic_ollama_server import _CLI_TOOL_RESULT_MAX_CHARS
    from anthropic_ollama_server import _bound_cli_tool_arguments
    from anthropic_ollama_server import _cli_tool_result_text

    huge = "x" * (_CLI_TOOL_RESULT_MAX_CHARS + 500)
    bounded = _cli_tool_result_text({"content": huge})
    assert bounded.startswith("x" * 100)
    assert "truncated 500 more characters" in bounded

    args = _bound_cli_tool_arguments({"content": "y" * (_CLI_TOOL_ARG_MAX_CHARS + 10)})
    assert "truncated 10 more characters" in args["content"]

    assert _cli_tool_result_text({"content": ""}) == "(no output)"
    assert _cli_tool_result_text({"content": "", "is_error": True}) == "[tool error]"
    assert (
        _cli_tool_result_text(
            {"content": [{"type": "image", "source": {"data": "AAAA"}}]},
        )
        == "[image result omitted]"
    )


def test_stop_and_pop_during_silent_claude_tool() -> None:
    from http.server import ThreadingHTTPServer

    from core.chat_tab import ChatTab

    activity = threading.Event()
    exited = threading.Event()
    app = MagicMock()
    app.get_available_mcp_tools.return_value = []
    app.get_system_prompt.return_value = ""
    app.pack_task_service.return_value.control_file = None
    app.api.on_agent_activity.side_effect = lambda *_: activity.set()
    server = ThreadingHTTPServer(("127.0.0.1", 0), OllamaRequestHandler)
    app.preferences = {
        "model": "claude-code/sonnet",
        "api_url": f"http://127.0.0.1:{server.server_port}",
    }
    tab = ChatTab("test", "Test", app, 42)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def silent_cli(*args, **kwargs):
        try:
            yield from _run_cli_jsonl(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                "",
            )
        finally:
            exited.set()

    try:
        with (
            patch(
                "anthropic_ollama_server.get_client_for_model",
                return_value=ClaudeCodeCLIClient(),
            ),
            patch("anthropic_ollama_server._run_cli_jsonl", silent_cli),
        ):
            tab.handle_user_message("edit me", [])
            assert activity.wait(3)
            # Let the reader block on the next line after the starting event.
            time.sleep(0.1)
            started = time.monotonic()
            tab.stop_streaming()
            assert time.monotonic() - started < 0.75
            assert tab.pop_conversation() == {
                "popped": True,
                "question": "edit me",
                "images": [],
            }
            assert exited.wait(3)
            assert tab.chat_state.questions == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_cli_jsonl_kills_the_cli_when_the_consumer_stops_early() -> None:
    # Stop (or a dropped client) closes the generator mid-run. The CLI must
    # die with it; the old finally block only waited, so a CLI stuck on a
    # hung tool call kept running, holding the server thread, indefinitely.
    command = [
        sys.executable,
        "-c",
        "import json, time; print(json.dumps({'type': 'started'}), flush=True); time.sleep(600)",
    ]
    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen[str]] = []

    def recording_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        spawned.append(real_popen(*args, **kwargs))
        return spawned[-1]

    with patch("anthropic_ollama_server.subprocess.Popen", side_effect=recording_popen):
        stream = _run_cli_jsonl(command, "")
        assert next(stream) == {"type": "started"}
        started = time.monotonic()
        stream.close()
    assert time.monotonic() - started < 15
    assert spawned[0].poll() is not None


def test_cli_jsonl_survives_a_cli_that_floods_stderr() -> None:
    # stderr used to be read only after exit, so a CLI writing more than the
    # pipe buffer to it blocked on that write before it could finish.
    command = [
        sys.executable,
        "-c",
        "import json, sys; sys.stderr.write('x' * 2_000_000); sys.stderr.flush(); "
        "print(json.dumps({'type': 'result'}))",
    ]

    output = list(_run_cli_jsonl(command, ""))

    assert output == [{"type": "result"}]

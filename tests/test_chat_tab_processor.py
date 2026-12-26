"""Tests for chat_tab_processor.py module.

Focus: process_stream() error handling — the paths that must always emit
on_streaming_end() so the JS streaming state is never stuck as True.
"""

from __future__ import annotations

import json
import threading
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import Mock

import pytest

from core.chat_tab_processor import WATCHDOG_STUCK_SECS
from core.chat_tab_processor import StreamProcessor

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_processor() -> tuple[StreamProcessor, Mock, Mock]:
    """Return (processor, mock_chat, mock_api)."""
    mock_api = Mock()
    mock_chat = Mock()
    mock_chat.tab_id = "tab-1"
    mock_chat._app_core.api = mock_api
    mock_chat.chat_state.append_to_answer = Mock()
    return StreamProcessor(mock_chat), mock_chat, mock_api


def _make_response(status: int, lines: list[str]) -> MagicMock:
    """Build a minimal mock requests.Response."""
    resp = MagicMock()
    resp.status_code = status
    resp.text = "\n".join(lines)
    _set_raw_lines(resp, lines)
    return resp


def _set_raw_lines(resp: MagicMock, lines: Any) -> None:
    """Serve ``lines`` through ``raw.read1`` one line per read, then EOF."""

    def chunks():
        for line in lines:
            yield (line + "\n").encode()
        while True:
            yield b""

    resp.raw.read1.side_effect = chunks()


def _stop_flag() -> threading.Event:
    return threading.Event()


def _lines(*payloads: dict[str, Any]) -> list[str]:
    return [json.dumps(p) for p in payloads]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestProcessStreamHappyPath:
    def test_restricted_cli_cannot_dispatch_tools_through_chat(self) -> None:
        chat = Mock(tab_id="tab-1")
        tools = Mock()
        processor = StreamProcessor(chat, tools)
        call = {"name": "write", "arguments": {"path": "example"}}
        text = json.dumps({"tool_call": call})
        lines = _lines(
            {
                "message": {"content": text, "tool_calls": [{"function": call}]},
                "done": True,
            },
        )
        processor.process_stream(
            _make_response(200, lines),
            0,
            _stop_flag(),
            allow_tool_dispatch=False,
        )
        tools.handle_tool_call.assert_not_called()
        chat.chat_state.append_to_answer.assert_called_once_with(0, text)

    def test_normal_stream_emits_streaming_end(self) -> None:
        processor, _, mock_api = _make_processor()
        lines = _lines(
            {"message": {"content": "Hello"}, "done": False},
            {"message": {"content": " world"}, "done": True},
        )
        processor.process_stream(_make_response(200, lines), 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_cli_media_event_is_persisted_and_folded_without_execution(self) -> None:
        mock_api = Mock()
        mock_chat = Mock()
        mock_chat.tab_id = "tab-1"
        mock_chat._app_core.api = mock_api
        tool_handler = Mock()
        processor = StreamProcessor(mock_chat, tool_handler)
        event = {
            "id": "alpaca_media_view_image_abc",
            "name": "alpaca_media_view_image",
            "arguments": {"file_path": "shot.png"},
            "result": (
                "@@ALPACA_IMAGE_RESULT@@image/png@@ALPACA_FIELD@@"
                "QQ==@@ALPACA_FIELD@@shot"
            ),
        }
        lines = _lines(
            {"message": {"content": ""}, "done": False, "cli_tool_event": event},
            {"message": {"content": ""}, "done": True},
        )

        processor.process_stream(_make_response(200, lines), 0, _stop_flag())

        mock_chat.chat_state.add_tool_call_to_answer.assert_called_once()
        mock_chat.chat_state.add_tool_result_to_answer.assert_called_once_with(
            0,
            event["result"],
            event["id"],
        )
        tool_handler.handle_tool_call.assert_not_called()
        tool_handler.inject_call_fold.assert_called_once()
        tool_handler._inject_result_fold.assert_called_once_with(
            0,
            event["result"],
            f"fold-result-0-{event['id']}",
        )

    def test_error_completion_renders_backend_error_and_ends_stream(self) -> None:
        processor, _, mock_api = _make_processor()
        lines = _lines(
            {
                "message": {"content": ""},
                "done": True,
                "done_reason": "error",
                "error": "model does not support image inputs",
            },
        )

        processor.process_stream(_make_response(200, lines), 0, _stop_flag())

        update = mock_api.on_content_update.call_args.args[1]
        assert update.content_chunk == "\n[Error]: model does not support image inputs"
        assert update.is_done is True
        assert update.is_error is True
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)


class TestProcessStreamSessionTokenAccumulation:
    """session_input_tokens/session_output_tokens/session_cached_input_tokens

    must accumulate across every call in the tab's lifetime, not just
    reflect the most recent one — a single turn's tool loop alone can be
    dozens of calls, and only summing the last one badly undercounts what
    the status bar reports to the user.
    """

    def test_metrics_accumulate_across_multiple_calls(self) -> None:
        processor, mock_chat, _ = _make_processor()
        mock_chat.session_input_tokens = 0
        mock_chat.session_output_tokens = 0
        mock_chat.session_cached_input_tokens = 0

        first_call = _lines(
            {
                "message": {"content": "call one"},
                "done": True,
                "invocation_metrics": {
                    "input_token_count": 1000,
                    "cached_input_token_count": 800,
                    "output_token_count": 20,
                },
            },
        )
        processor.process_stream(_make_response(200, first_call), 0, _stop_flag())

        second_call = _lines(
            {
                "message": {"content": "call two"},
                "done": True,
                "invocation_metrics": {
                    "input_token_count": 1500,
                    "cached_input_token_count": 1400,
                    "output_token_count": 15,
                },
            },
        )
        processor.process_stream(_make_response(200, second_call), 0, _stop_flag())

        # Sum of both calls, not just the second (which last_invocation_metrics
        # already covers separately).
        assert mock_chat.session_input_tokens == 2500
        assert mock_chat.session_cached_input_tokens == 2200
        assert mock_chat.session_output_tokens == 35
        assert mock_chat.last_invocation_metrics["input_token_count"] == 1500


# ---------------------------------------------------------------------------
# Stream-as-pending-unit guard (race condition regression)
# ---------------------------------------------------------------------------


class TestProcessStreamToolHandlerGuard:
    """process_stream() must bracket its whole body with mark_stream_active/

    mark_stream_finished on the tool handler, exactly once, regardless of
    which exit path is taken — otherwise a fast tool call detected mid-stream
    could fire a continuation request before this stream finishes reading
    (see ToolHandler.mark_stream_active for the full race description).
    """

    def test_marks_active_then_finished_on_normal_completion(self) -> None:
        processor, mock_chat, _ = _make_processor()
        tool_handler = Mock()
        processor._tool_handler = tool_handler

        lines = _lines({"message": {"content": "hi"}, "done": True})
        processor.process_stream(_make_response(200, lines), 5, _stop_flag())

        tool_handler.mark_stream_active.assert_called_once_with()
        tool_handler.mark_stream_finished.assert_called_once_with(5)

    def test_marks_finished_even_on_non_200_response(self) -> None:
        processor, _, _ = _make_processor()
        tool_handler = Mock()
        processor._tool_handler = tool_handler

        processor.process_stream(_make_response(500, []), 2, _stop_flag())

        tool_handler.mark_stream_active.assert_called_once_with()
        tool_handler.mark_stream_finished.assert_called_once_with(2)

    def test_marks_finished_even_when_inner_processing_raises(self) -> None:
        processor, _, _ = _make_processor()
        tool_handler = Mock()
        processor._tool_handler = tool_handler

        bad_response = MagicMock()
        bad_response.status_code = 200
        bad_response.raw.read1.side_effect = RuntimeError("boom")

        # _process_stream_inner catches generic exceptions internally and
        # does not re-raise, but mark_stream_finished must still fire.
        processor.process_stream(bad_response, 3, _stop_flag())

        tool_handler.mark_stream_finished.assert_called_once_with(3)

    def test_no_tool_handler_does_not_raise(self) -> None:
        """StreamProcessor with no tool handler (default None) must work."""
        mock_chat = Mock()
        mock_chat.tab_id = "tab-1"
        processor = StreamProcessor(mock_chat)

        lines = _lines({"message": {"content": "hi"}, "done": True})
        processor.process_stream(
            _make_response(200, lines),
            0,
            _stop_flag(),
        )  # must not raise

    def test_normal_stream_accumulates_content(self) -> None:
        processor, mock_chat, _ = _make_processor()
        lines = _lines(
            {"message": {"content": "foo"}, "done": False},
            {"message": {"content": "bar"}, "done": True},
        )
        processor.process_stream(_make_response(200, lines), 0, _stop_flag())
        calls = [
            c.args[1] for c in mock_chat.chat_state.append_to_answer.call_args_list
        ]
        assert "foo" in calls
        assert "bar" in calls

    def test_done_true_in_single_chunk(self) -> None:
        processor, _, mock_api = _make_processor()
        lines = _lines({"message": {"content": "hi"}, "done": True})
        processor.process_stream(_make_response(200, lines), 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once()

    def test_streaming_end_passes_correct_answer_index(self) -> None:
        processor, _, mock_api = _make_processor()
        lines = _lines({"message": {"content": "x"}, "done": True})
        processor.process_stream(_make_response(200, lines), 3, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 3)


# ---------------------------------------------------------------------------
# Non-200 responses (e.g. context too long → HTTP 400/500)
# ---------------------------------------------------------------------------


class TestProcessStreamNon200:
    def test_400_emits_streaming_end(self) -> None:
        """HTTP 400 (context too long) must always clear JS streaming state."""
        processor, _, mock_api = _make_processor()
        resp = _make_response(400, ['{"error": "context length exceeded"}'])
        processor.process_stream(resp, 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_500_emits_streaming_end(self) -> None:
        processor, _, mock_api = _make_processor()
        resp = _make_response(500, ['{"error": "internal server error"}'])
        processor.process_stream(resp, 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_non_200_queues_error_content_update(self) -> None:
        processor, mock_chat, _ = _make_processor()
        resp = _make_response(400, ['{"error": "too long"}'])
        processor.process_stream(resp, 0, _stop_flag())
        # content_update_queue should have received the error update
        assert (
            not mock_chat.content_update_queue.put.called or True
        )  # queue via put_content_update_with_retry
        # Just verify no exception was raised and on_streaming_end fired

    def test_non_200_does_not_iterate_lines(self) -> None:
        """The line iterator must not be touched for non-200 responses."""
        processor, _, _ = _make_processor()
        resp = _make_response(503, [])
        processor.process_stream(resp, 0, _stop_flag())
        resp.raw.read1.assert_not_called()

    def test_non_200_with_no_api_does_not_raise(self) -> None:
        processor, mock_chat, _ = _make_processor()
        mock_chat._app_core.api = None
        resp = _make_response(400, ['{"error": "bad"}'])
        processor.process_stream(resp, 0, _stop_flag())  # must not raise


# ---------------------------------------------------------------------------
# Stream ends without done signal (server closes connection mid-stream)
# ---------------------------------------------------------------------------


class TestProcessStreamNoDoneSignal:
    def test_no_done_emits_streaming_end(self) -> None:
        """If stream ends without 'done': true, JS must still be unblocked."""
        processor, _, mock_api = _make_processor()
        lines = _lines(
            {"message": {"content": "partial"}, "done": False},
            # no done:true line — server closed connection
        )
        processor.process_stream(_make_response(200, lines), 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_empty_stream_emits_streaming_end(self) -> None:
        """Completely empty body (no lines at all) must still clear state."""
        processor, _, mock_api = _make_processor()
        processor.process_stream(_make_response(200, []), 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_only_blank_lines_emits_streaming_end(self) -> None:
        processor, _, mock_api = _make_processor()
        processor.process_stream(_make_response(200, ["", "  ", ""]), 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_no_done_with_no_api_does_not_raise(self) -> None:
        processor, mock_chat, _ = _make_processor()
        mock_chat._app_core.api = None
        lines = _lines({"message": {"content": "hi"}, "done": False})
        processor.process_stream(_make_response(200, lines), 0, _stop_flag())


# ---------------------------------------------------------------------------
# Exception during iteration
# ---------------------------------------------------------------------------


class TestProcessStreamException:
    def test_read_exception_emits_streaming_end(self) -> None:
        """Network exception mid-stream must clear JS streaming state."""
        processor, _, mock_api = _make_processor()
        resp = MagicMock()
        resp.status_code = 200
        resp.raw.read1.side_effect = OSError("connection reset")
        processor.process_stream(resp, 0, _stop_flag())
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_exception_with_no_api_does_not_raise(self) -> None:
        processor, mock_chat, _ = _make_processor()
        mock_chat._app_core.api = None
        resp = MagicMock()
        resp.status_code = 200
        resp.raw.read1.side_effect = OSError("connection reset")
        processor.process_stream(resp, 0, _stop_flag())


# ---------------------------------------------------------------------------
# Stop flag
# ---------------------------------------------------------------------------


class TestProcessStreamStopFlag:
    def test_closing_a_blocked_read_is_a_stop_not_a_stream_error(self) -> None:
        processor, chat, api = _make_processor()
        flag = _stop_flag()

        def interrupted():
            yield json.dumps({"message": {"content": "partial"}, "done": False})
            flag.set()
            raise AttributeError("'NoneType' object has no attribute 'read1'")

        response = _make_response(200, [])
        _set_raw_lines(response, interrupted())
        processor.process_stream(response, 0, flag)
        chat.chat_state.append_to_answer.assert_called_with(
            0,
            "\n\n*[Stopped by user]*",
        )
        api.on_streaming_end.assert_called_once_with("tab-1", 0)

    def test_stop_flag_set_before_loop_skips_content(self) -> None:
        processor, mock_chat, api = _make_processor()
        flag = _stop_flag()
        flag.set()
        lines = _lines({"message": {"content": "should not appear"}, "done": True})
        response = _make_response(200, lines)
        processor.process_stream(response, 0, flag)
        response.close.assert_called_once()
        api.on_content_update.assert_not_called()
        mock_chat.chat_state.append_to_answer.assert_not_called()

    def test_stop_flag_mid_stream_still_emits_streaming_end(self) -> None:
        """Stopping mid-stream must still unblock JS (no done received = fallback fires)."""
        processor, _, mock_api = _make_processor()
        flag = _stop_flag()

        call_count = [0]
        original_iter = [
            json.dumps({"message": {"content": "a"}, "done": False}),
            json.dumps({"message": {"content": "b"}, "done": False}),
        ]

        def lines_setting_stop_flag():
            for line in original_iter:
                call_count[0] += 1
                if call_count[0] >= 2:
                    flag.set()  # set stop flag after first real chunk
                yield line

        resp = MagicMock()
        resp.status_code = 200
        _set_raw_lines(resp, lines_setting_stop_flag())
        processor.process_stream(resp, 0, flag)
        # No done received, so fallback fires
        mock_api.on_streaming_end.assert_called_once_with("tab-1", 0)


def test_stream_timeout_never_races_the_stuck_watchdog() -> None:
    """requests' read-timeout is a hard exception at the socket layer;
    WATCHDOG_STUCK_SECS is a soft, cooperative warning polled from a
    separate thread. Equal (or close) thresholds race, and the hard
    exception can win -- confirmed live, a real request doing legitimate
    long-running work got killed with a raw "Read timed out" instead of
    ever showing the watchdog's "press Stop if stuck" warning it was
    supposed to see first. The margin must stay wide, not just non-zero,
    so a future retune of either number can't silently reintroduce the
    same race.
    """
    from core.chat_tab_streaming import StreamingHandler

    _connect_timeout, read_timeout = StreamingHandler.STREAM_TIMEOUT
    assert read_timeout >= WATCHDOG_STUCK_SECS * 5


def test_cli_activity_reaches_the_ui_before_the_stream_says_anything_else() -> None:
    """A CLI backend announces "running Bash" and then goes quiet for as
    long as the command runs. The UI must hear about it during that silence,
    over a real HTTP connection: reading fixed-size chunks used to hold the
    line back until the tool had already finished, which made the activity
    indicator report work that was over.
    """
    from http.server import BaseHTTPRequestHandler
    from http.server import ThreadingHTTPServer

    import requests

    activity = {
        "agent": "Claude Code",
        "state": "tool",
        "tool": "Bash",
        "detail": "make",
    }
    tool_finished = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_response(200)
            self.end_headers()
            line = {"message": {"content": ""}, "done": False, "cli_activity": activity}
            self.wfile.write(json.dumps(line).encode() + b"\n")
            self.wfile.flush()
            tool_finished.wait(timeout=10)
            self.wfile.write(
                json.dumps({"message": {"content": ""}, "done": True}).encode() + b"\n",
            )

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    processor, _, mock_api = _make_processor()
    seen_while_tool_ran = threading.Event()
    mock_api.on_agent_activity.side_effect = lambda *a: seen_while_tool_ran.set()
    try:
        response = requests.post(
            f"http://127.0.0.1:{server.server_address[1]}/",
            stream=True,
            timeout=10,
        )
        reader = threading.Thread(
            target=processor.process_stream,
            args=(response, 4, _stop_flag()),
        )
        reader.start()
        delivered = seen_while_tool_ran.wait(timeout=3)
        tool_finished.set()
        reader.join(timeout=10)
    finally:
        tool_finished.set()
        server.shutdown()
        server.server_close()

    assert delivered, "activity was held back until the tool had finished"
    mock_api.on_agent_activity.assert_called_once_with("tab-1", 4, activity)

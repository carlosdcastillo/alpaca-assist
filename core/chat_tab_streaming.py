"""Streaming lifecycle management module for ChatTab.

This module handles streaming request lifecycle: start, stop, thread management,
and HTTP request preparation. It does not process content (delegated to StreamProcessor).

Key Classes:
    StreamingHandler: Manages streaming request lifecycle and HTTP communication.

Dependencies:
    - chat_tab_processor.StreamProcessor for content processing
    - chat_tab_tools.ToolHandler for continuation message preparation

Thread Safety:
    This module manages threading.Thread instances and uses ChatTabBase.stop_streaming_flag
    as the single stop Event (does NOT create a separate Event).
"""

from __future__ import annotations

import logging
import queue
import socket
import threading
from concurrent.futures import CancelledError
from typing import TYPE_CHECKING
from typing import Any

import requests

import utils
from core.timing import TurnTiming

if TYPE_CHECKING:
    from core.chat_tab_base import ChatTabBase
    from core.chat_tab_processor import StreamProcessor
    from core.chat_tab_tools import ToolHandler

logger = logging.getLogger(__name__)


class StreamingHandler:
    """Manages streaming request lifecycle.

    This class handles:
    - Starting and stopping streaming requests
    - Thread management for streaming
    - HTTP request preparation (payload building, URL normalization)
    - Delegating content processing to StreamProcessor
    - Continuation after tool execution
    """

    # (connect_timeout, read_timeout): read_timeout is the maximum silence
    # between bytes on the open socket.
    #
    # This used to be 120s -- deliberately equal to chat_tab_processor.py's
    # watchdog STUCK_SECS, on the theory that a truly dead connection
    # should close "within 2 minutes instead of 30." That reasoning had a
    # real bug: equal thresholds *race*. requests' own read-timeout is a
    # hard exception fired at the socket layer; the watchdog's "press Stop
    # if stuck" message is a soft, cooperative warning polled every 10s
    # from a separate thread. When both are watching the same 120s clock,
    # the hard exception can win — confirmed live, a local CLI-backed
    # request doing real spinup/codebase work for over 60s got killed with
    # a raw "Read timed out" instead of ever showing the informative
    # watchdog warning it was designed to show first.
    #
    # The fix is to stop coupling them at all. The watchdog's SLOW_SECS/
    # STUCK_SECS remain the *informative* path (running work, no data loss)
    # for exactly this workload — CLI backends have no natural upper bound
    # on legitimate silence (a single tool call, e.g. installing
    # dependencies, can run for many minutes) and the heartbeat mechanism
    # in _run_cli_jsonl exists precisely to keep this socket alive through
    # that. This read_timeout is now a last-resort backstop for a
    # genuinely dead peer, not a UX signal — set high enough that it can
    # never race the watchdog's warnings under any normal operation.
    STREAM_TIMEOUT: tuple[int, int] = (10, 1800)

    def __init__(
        self,
        chat_tab: ChatTabBase,
        tool_handler: ToolHandler,
        processor: StreamProcessor | None = None,
    ) -> None:
        """Initialize the streaming handler.

        Args:
            chat_tab: The ChatTabBase instance for state access.
            tool_handler: ToolHandler for preparing continuation messages.
            processor: Optional StreamProcessor instance (created if not provided).
        """
        self._chat = chat_tab
        self._tool_handler = tool_handler

        # Import here to avoid circular import at module level
        from core.chat_tab_processor import StreamProcessor

        self._processor = processor or StreamProcessor(chat_tab, tool_handler)
        self._current_thread: threading.Thread | None = None
        self._current_response: requests.Response | None = None
        self._auto_approve = True
        # Note: Uses chat_tab.stop_streaming_flag — do NOT create self._stop_flag

    def start(
        self,
        message: str,
        images: list[str],
        answer_index: int,
        *,
        auto_approve: bool = True,
    ) -> None:
        """Start a new streaming request.

        Args:
            message: User message text.
            images: List of image data (if any).
            answer_index: Index from chat_state.add_question() for this turn.
        """
        self._auto_approve = auto_approve
        # Set streaming flags
        self._chat._streaming = True
        self._chat.is_streaming = True

        # Begin timing the turn here rather than at the HTTP request, so the
        # measured wall time includes payload assembly and thread start — the
        # user's wait begins at send, not at socket open.
        self._chat.current_turn_timing = TurnTiming.start()
        self._chat.turn_error = None

        # Clear stop flag
        self._chat.stop_streaming_flag.clear()

        # Notify UI that streaming has started
        api = self._chat._app_core.api
        if api is not None:
            api.on_streaming_start(self._chat.tab_id, answer_index)

        # Get available tools and the tab-specific system prompt.
        tools = self._chat._app_core.get_available_mcp_tools(self._chat)
        system_prompt = self._chat._app_core.get_system_prompt(self._chat)

        # Prepare data payload
        chat_history_images: list[list[str]] = (
            list(self._chat.chat_state.question_images)
            if hasattr(self._chat.chat_state, "question_images")
            else []
        )

        # "llama3.1" was a leftover from an old local-Ollama setup and isn't
        # one of this app's actual models — fall back to the server's own
        # default instead of a name nothing here offers.
        from anthropic_ollama_server import DEFAULT_MODEL

        data_payload: dict[str, Any] = {
            "prompt": message,
            "model": self._chat.preferences.get("model", DEFAULT_MODEL),
            "chat_history_questions": self._chat.chat_state.questions.copy(),
            "chat_history_answers": [
                a.get_text_only_content() for a in self._chat.chat_state.answers
            ],
            "answer_index": answer_index,
            "prompt_images": images or [],
            "chat_history_images": chat_history_images,
        }
        if data_payload["model"].startswith(("claude-code/", "codex/")):
            data_payload["pack_control"] = (
                self._chat._app_core.pack_task_service().control_file
            )

        # Start the streaming request thread
        self._current_thread = threading.Thread(
            target=self._fetch_response,
            args=(answer_index, data_payload, tools, system_prompt),
            daemon=True,
        )
        self._current_thread.start()
        logger.debug(f"[STREAMING] Started thread for answer {answer_index}")

    def stop(self) -> None:
        """Stop the current streaming operation."""
        logger.info("[STREAMING] Stopping streaming...")

        # Set stop flag on ChatTabBase (single source of truth)
        self._chat.stop_streaming_flag.set()
        self._chat._app_core.subagents.stop_tab(self._chat)

        # Interrupt the read, but leave close() to the reader: it needs the
        # buffered reader's lock and can otherwise block the Pack RPC loop.
        response = self._current_response
        thread = self._current_thread
        if response is not None:
            try:
                response.raw.shutdown()
            except (AttributeError, ValueError):
                # urllib3 < 2.3 has no shutdown(). For Connection: close,
                # http.client's file still owns the socket after conn.sock clears.
                try:
                    response.raw._fp.fp.raw._sock.shutdown(socket.SHUT_RD)
                except (AttributeError, OSError, ValueError):
                    logger.debug("Stream socket unavailable during Stop", exc_info=True)
            except (OSError, RuntimeError):
                pass  # Already closed or released to the pool.
        # Let final content and timing reach the bridge before a quick Pop
        # removes the answer. Don't wait indefinitely for connection setup.
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)

        # Reset streaming flags
        self._chat._streaming = False
        self._chat.is_streaming = False

        # Clear content queue
        while not self._chat.content_update_queue.empty():
            try:
                self._chat.content_update_queue.get_nowait()
            except queue.Empty:
                break

        # Finish streaming in chat state
        self._chat.chat_state.finish_streaming()

        # A stopped turn still took the time it took — record it before the
        # timing object is discarded, so the transcript shows the real cost of
        # a run the user cut short.
        self._chat.finalize_turn_timing(self._chat._current_answer_index)

        # Notify UI
        api = self._chat._app_core.api
        if api is not None:
            api.on_streaming_end(self._chat.tab_id, self._chat._current_answer_index)

    def resolve_tool_approval(self, request_id: str, approved: bool) -> bool:
        response = self._current_response
        if (
            response is None
            or self._chat.stop_streaming_flag.is_set()
            or not any(r["id"] == request_id for r in self._chat.tool_approvals)
        ):
            return False
        # Target the live stream's server even if preferences changed meanwhile.
        reply = requests.post(
            response.url.removesuffix("/interactive") + "/decision",
            json={"id": request_id, "approved": approved},
            timeout=5,
            allow_redirects=False,
        )
        return bool(reply.status_code == 204)

    def _request_stream(self, payload: dict[str, Any], answer_index: int) -> None:
        api_url = utils.normalize_api_url(
            self._chat.preferences.get("api_url", "http://localhost:11434"),
        )
        manual = not self._auto_approve and payload["model"].startswith(
            ("claude-code/", "codex/"),
        )
        # A distinct path makes older proxies reject rather than auto-approve.
        path = "/api/chat/interactive" if manual else "/api/chat"
        options: dict[str, Any] = dict(
            json=payload,
            stream=True,
            timeout=self.STREAM_TIMEOUT,
        )
        if getattr(self._chat, "is_pack_worker", False) is True:
            from core.pack_proxy import worker_request

            try:
                response = worker_request(
                    requests.post,
                    api_url,
                    path,
                    stop=self._chat.stop_streaming_flag,
                    **options,
                )
            except CancelledError:
                return
        else:
            response = requests.post(api_url + path, **options)
        self._current_response = response
        try:
            self._processor.process_stream(
                response,
                answer_index,
                self._chat.stop_streaming_flag,
                allow_tool_dispatch=not manual,
            )
        finally:
            response.close()
            if manual and self._chat.tool_approvals:
                self._chat.set_tool_approvals([])

    def continue_streaming(self, answer_index: int) -> None:
        """Continue after tool execution (callback for ToolHandler).

        This is called by ToolHandler when the last tool execution completes.

        Args:
            answer_index: Index of the answer being continued.
        """
        logger.info(f"[CONTINUATION] Starting continuation for answer {answer_index}")

        try:
            # Re-enable streaming state
            self._chat._streaming = True
            self._chat.is_streaming = True
            logger.info("[CONTINUATION] Streaming state re-enabled")

            # Notify UI that streaming has started (critical for toolbar status)
            api = self._chat._app_core.api
            if api is not None:
                api.on_streaming_start(self._chat.tab_id, answer_index)

            # Get continuation messages from tool handler
            messages = self._tool_handler.prepare_continuation_messages(answer_index)
            logger.info(f"[CONTINUATION] Prepared {len(messages)} messages")

            # "llama3.1" was a leftover from an old local-Ollama setup and
            # isn't one of this app's actual models — fall back to the
            # server's own default instead of a name nothing here offers.
            from anthropic_ollama_server import DEFAULT_MODEL

            # Create continuation payload
            ollama_payload: dict[str, Any] = {
                "model": self._chat.preferences.get("model", DEFAULT_MODEL),
                "messages": messages,
                "stream": True,
                "conversation_id": self._chat.conversation_id,
            }

            # Add tools if available
            tools = self._chat._app_core.get_available_mcp_tools(self._chat)
            if tools:
                ollama_payload["tools"] = tools
                logger.info(f"[CONTINUATION] Added {len(tools)} tools")

            system_prompt = self._chat._app_core.get_system_prompt(self._chat)
            if system_prompt:
                ollama_payload["system"] = system_prompt
            workspace_path = getattr(self._chat, "workspace_path", None)
            if workspace_path:
                ollama_payload["working_directory"] = workspace_path
            surface_socket = getattr(self._chat, "surface_socket", None)
            if surface_socket:
                ollama_payload["surface_socket"] = surface_socket

            if ollama_payload["model"].startswith(("claude-code/", "codex/")):
                ollama_payload["pack_control"] = (
                    self._chat._app_core.pack_task_service().control_file
                )
            if getattr(self._chat, "require_exact_model", False):
                ollama_payload["require_exact_model"] = True
            self._request_stream(ollama_payload, answer_index)
            logger.info("[CONTINUATION] Stream processing complete")

            # Reset streaming flags after completion
            self._chat._streaming = False
            self._chat.is_streaming = False

            # Call completion callback only if not stopped
            if not self._chat.stop_streaming_flag.is_set():
                self._chat.on_streaming_complete()

        except Exception as e:
            logger.exception(f"[CONTINUATION] Error: {e}")
            self._chat.on_streaming_error(str(e))
        finally:
            # Always reset streaming flags and clear thread reference
            # This mirrors _fetch_response's finally block
            self._chat._streaming = False
            self._chat.is_streaming = False
            self._current_response = None

    def _fetch_response(
        self,
        answer_index: int,
        data_payload: dict[str, Any],
        tools: list[dict[str, Any]] | None,
        system_prompt: str | None,
    ) -> None:
        """Execute HTTP request and hand response to processor.

        Args:
            answer_index: Index of the answer being generated.
            data_payload: Complete payload for the request (replaces input_queue pattern).
            tools: Available MCP tools for the request.
            system_prompt: Skills and project instructions (if any).

        Note:
            Streaming flags (_streaming, is_streaming) are reset here after
            process_stream() returns, before calling on_streaming_complete().
        """
        try:
            if self._chat.stop_streaming_flag.is_set():
                logger.debug(
                    f"[FETCH] Streaming stopped before request for answer {answer_index}",
                )
                return

            # Build messages via tool handler — same path as continuation requests
            # so tool history from previous turns is preserved consistently.
            # At this point the current answer slot is empty, so it contributes
            # only the user question (no partial tool state).
            messages = self._tool_handler.prepare_continuation_messages(answer_index)

            # Inject images for the current user turn if any
            prompt_images = data_payload.get("prompt_images", [])
            if prompt_images and messages and messages[-1].get("role") == "user":
                messages[-1] = {**messages[-1], "images": prompt_images}

            # "llama3.1" was a leftover from an old local-Ollama setup and
            # isn't one of this app's actual models — fall back to the
            # server's own default instead of a name nothing here offers.
            from anthropic_ollama_server import DEFAULT_MODEL

            # Create Ollama payload
            ollama_payload: dict[str, Any] = {
                "model": data_payload.get(
                    "model",
                    self._chat.preferences.get("model", DEFAULT_MODEL),
                ),
                "messages": messages,
                "stream": True,
                "conversation_id": self._chat.conversation_id,
            }

            # Add tools if available
            if tools:
                ollama_payload["tools"] = tools

            if system_prompt:
                ollama_payload["system"] = system_prompt
            workspace_path = getattr(self._chat, "workspace_path", None)
            if workspace_path:
                ollama_payload["working_directory"] = workspace_path
            surface_socket = getattr(self._chat, "surface_socket", None)
            if surface_socket:
                ollama_payload["surface_socket"] = surface_socket

            if data_payload.get("pack_control"):
                ollama_payload["pack_control"] = data_payload["pack_control"]
            if getattr(self._chat, "require_exact_model", False):
                ollama_payload["require_exact_model"] = True
            self._request_stream(ollama_payload, answer_index)

            # Reset streaming flags before calling completion callback
            # (matches continue_streaming pattern as documented in on_streaming_complete docstring)
            self._chat._streaming = False
            self._chat.is_streaming = False

            # Call completion callback only if not stopped
            if not self._chat.stop_streaming_flag.is_set():
                self._chat.on_streaming_complete()

        except Exception as e:
            logger.exception(f"[FETCH] Error: {e}")
            self._chat.on_streaming_error(str(e))
        finally:
            # Reset streaming flags (covers error path) and clear thread reference
            # On happy path these are already reset, but on error path this is essential
            self._chat._streaming = False
            self._chat.is_streaming = False
            self._current_thread = None
            self._current_response = None

    # Removed _normalize_api_url - now in utils.normalize_api_url
    # Removed _prepare_messages - superseded by tool_handler.prepare_continuation_messages

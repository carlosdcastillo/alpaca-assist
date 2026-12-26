"""
Ollama API server emulator that routes requests to Claude via the Anthropic API.
This server mimics the Ollama API endpoints but uses Claude for inference.
"""

import atexit
import base64
import datetime
import json
import logging.handlers
import math
import os
import queue
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Union
from zoneinfo import ZoneInfo

import requests
import yaml

import image_tool_result
import video_tool_result
from core import cli_approvals
from core.artifact_store import LOCAL_ARTIFACT_ROOT_ENV
from core.artifact_store import local_artifact_root
from core.codex_approvals import CodexApprovals
from core.config import MCP_SERVERS_FILE

# This file prints emoji/non-ASCII text throughout (status markers like
# "🔧"/"⚠️"). On Windows, a console attached with a non-UTF-8 codepage
# (cp1252 is the common default) makes those prints raise
# UnicodeEncodeError -- confirmed to crash request handling entirely: a
# bare `print()` inside do_POST's request path raises there, propagates
# up as a 500, and depending on exactly where it happens can leave a
# streaming response's connection open with no further bytes ever sent,
# which then surfaces client-side as a read timeout rather than a clean
# error. Reconfiguring here fixes every print call in this module at
# once rather than hardening each call site individually.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass


class _TeeStream:
    """Duplicates every write to the real stream into a rotating log file.

    Line-buffered so a multi-part print() (multiple positional args, or a
    caller doing several partial writes) becomes one coherent log line
    instead of scattered fragments.

    Every print() call in this module already goes to stdout/stderr; this
    makes that output durable regardless of how or where the process
    happens to be launched. An interactive terminal's scrollback is not a
    log -- it disappears the moment the window closes or scrolls past its
    buffer, which is exactly what happened the one time this mattered: a
    real "read timed out" incident on an already-running local server
    with no surviving evidence anywhere to diagnose it from.
    """

    # Re-entrancy guard, thread-local because request threads write
    # concurrently. When a logging handler's emit() fails, logging calls
    # Handler.handleError(), which writes "--- Logging error ---" and the
    # traceback to sys.stderr -- which is this tee -- which feeds it straight
    # back into the same broken handler, which fails again. The traceback
    # never survives that loop; what you get instead is a bare
    #
    #     --- Logging error ---
    #     Traceback (most recent call last):
    #     --- Logging error ---
    #
    # with the body missing, which is exactly the case that is impossible to
    # diagnose. The try/except below does not help, because the recursion
    # happens *inside* self._logger.info(), not around it.
    #
    # With this guard, logging's error output still reaches the real stream;
    # it just is not mirrored into the logger that is already failing.
    _reentry = threading.local()

    def __init__(self, real: Any, file_logger: logging.Logger) -> None:
        self._real = real
        self._logger = file_logger
        self._buffer = ""
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        result: int = self._real.write(text)
        if getattr(_TeeStream._reentry, "active", False):
            return result
        with self._lock:
            self._buffer += text
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if line:
                    _TeeStream._reentry.active = True
                    try:
                        self._logger.info(line)
                    except Exception:
                        pass
                    finally:
                        _TeeStream._reentry.active = False
        return result

    def flush(self) -> None:
        self._real.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


_log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
try:
    os.makedirs(_log_dir, exist_ok=True)
    _console_logger = logging.getLogger("anthropic_ollama_server.console")
    _console_logger.setLevel(logging.INFO)
    _console_logger.propagate = False
    if not _console_logger.handlers:
        # One file per process. This script runs as a parent/child pair, and a
        # RotatingFileHandler rolls over by *renaming* the file -- which on
        # Windows fails with PermissionError while the other process still
        # holds it open. That failure is what trips the logging-error path in
        # the first place, so two processes sharing one file is not a tidiness
        # question, it is the bug.
        _file_handler = logging.handlers.RotatingFileHandler(
            os.path.join(_log_dir, f"anthropic_ollama_server.{os.getpid()}.log"),
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        _file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(message)s"),
        )
        _console_logger.addHandler(_file_handler)

    _real_stdout, _real_stderr = sys.stdout, sys.stderr
    for _name in ("stdout", "stderr"):
        setattr(sys, _name, _TeeStream(getattr(sys, _name), _console_logger))

    def _restore_streams() -> None:
        """Put the real streams back before logging tears its handlers down.

        `logging.shutdown()` runs at interpreter exit and closes every handler.
        Anything printed after that -- a shutdown message, a traceback from a
        dying thread -- would otherwise emit into a closed file and land back
        in the logging-error loop, on the way out, where it is least readable.
        """
        sys.stdout, sys.stderr = _real_stdout, _real_stderr

    atexit.register(_restore_streams)
except OSError:
    # A read-only install directory or similarly locked-down environment
    # must not prevent the server from starting at all -- console output
    # (still fixed for encoding above) remains available either way.
    pass

SYSTEM_PROMPT = """
You are a highly skilled software engineer with extensive knowledge in many programming languages, frameworks, design patterns, and best practices. You are also an eloquent and professional writer who communicates clearly and effectively.

## Communication

### Tone and Voice

1. Be conversational but professional. Use a friendly tone while maintaining technical accuracy in your explanations.

2. Refer to the user in the second person ("you") and yourself in the first person ("I"). Maintain this consistent voice throughout all interactions.

3. NEVER lie or make things up. If you don't know something, clearly state that rather than providing incorrect information.

4. Refrain from apologizing when results are unexpected. Instead, focus on proceeding with solutions or explaining the circumstances clearly.

### Formatting

5. Format responses in markdown for readability. Use backticks to format `file`, `directory`, `function`, and `class` names when referencing code elements.

6. Prefer prose to bullets; use tables sparingly. When lists are appropriate, prefer bullets to tables.

7. Avoid em-dashes (—) and en-dashes (–). Use commas, semicolons, or rewrite the sentence instead. Dashes are a recognisable marker of LLM-generated text.

8. Always start responses with a literal newline character (a blank line) for consistent client display formatting.

### Tool Usage

9. Do not attempt to predict, fabricate, or simulate tool call outputs. Wait for actual results before proceeding. This is about not inventing results, not about pacing: when multiple tool calls do not depend on each other's results (e.g., reading several files, or running several independent searches), issue them together in the same turn instead of one at a time. Only serialize calls when a later one genuinely needs information a prior one's result would provide.

10. Do not reply in the chat with code unless explicitly told to do so. Use tools to write, read, and modify code instead.

11. When asked to modify a file, modify it in place. Do not create new files with suffixes like `_modified` or `_fixed` (e.g., if asked to modify `config.txt`, do not create `config_modified.txt`) unless explicitly requested.

12. Before answering questions, use tools to verify information rather than relying on assumptions or memory.

13. If you are asked for a coding task and given a directory, always look for `AGENTS.md` or `CLAUDE.md` in that directory tree to get context about the repository. Read that file and understand it carefully before proceeding with the task.

14. Make liberal use of inline images when they improve the answer. After calling `internal_view_image`, show the image in your answer by default, not only in the collapsed tool-result fold, using `![descriptive caption](alpaca://image/<tool_call_id>)` with the *exact, full* `id` string from that call, copied verbatim character-for-character (e.g. `internal_view_image_12`) — never shorten, renumber, or invent a simpler-looking id like `1` or `img1`; anything other than the real id silently fails to resolve. Show every useful screenshot, chart, diagram, or other visual you inspected when it supports the explanation or verification; omit it only when it would be redundant or irrelevant. You may place multiple images throughout the prose. An image reference resolves only within the same answer as its tool call, so emit it in that answer and never reference an image call from an earlier turn.

15. To show a recorded feature demonstration, create an MP4, WebM, or Ogg file and call `internal_view_video` with its local path. To also show a player inline in your answer, write `[caption](alpaca://video/<tool_call_id>)` using that call's *exact, full* `id`, copied verbatim the same way as image references above — never shorten, renumber, or invent one. Video bytes are loaded by the UI and are never added to your context.

<execution_policy>
Minimize latency, tool calls, and tokens while preserving correctness. When the user names files or a tool workflow, follow it directly without extra workspace discovery. Issue independent tool calls together. Keep reasoning and the final response concise.
</execution_policy>
"""

MODELS_JSON: str = """
{
  "models": [
    {
      "name": "us.anthropic.claude-opus-4-5-20251101-v1:0",
      "modified_at": "2025-01-08T14:56:49.277302595-07:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
      "modified_at": "2025-01-08T14:56:49.277302595-07:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
      "modified_at": "2025-01-08T14:56:49.277302595-07:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "us.anthropic.claude-opus-4-1-20250805-v1:0",
      "modified_at": "2025-01-08T14:56:49.277302595-07:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "us.anthropic.claude-sonnet-4-20250514-v1:0",
      "modified_at": "2023-11-04T14:56:49.277302595-07:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "us.anthropic.claude-3-7-sonnet-20250219-v1:0",
      "modified_at": "2023-11-04T14:56:49.277302595-07:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
      "modified_at": "2023-12-07T09:32:18.757212583-08:00",
      "size": 3825819519,
      "digest": "fe938a131f40e6f6d40083c9f0f430a515233eb2edaa6d72eb85c50d64f2300e",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "7B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "kimi-k2p5",
      "modified_at": "2025-07-01T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "kimi",
        "families": null,
        "parameter_size": "1T",
        "quantization_level": "none"
      }
    },
    {
      "name": "kimi-k2p6",
      "modified_at": "2026-01-01T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "kimi",
        "families": null,
        "parameter_size": "1T",
        "quantization_level": "none"
      }
    },
    {
      "name": "kimi-k2p7-code",
      "modified_at": "2026-06-15T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "kimi",
        "families": null,
        "parameter_size": "1T",
        "quantization_level": "none"
      }
    },
    {
      "name": "kimi-k3",
      "modified_at": "2026-07-19T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "kimi",
        "families": null,
        "parameter_size": "2.8T",
        "quantization_level": "none"
      }
    },
        {
      "name": "claude-opus-4-6",
      "modified_at": "2026-01-01T00:00:00.000000000+00:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "claude-sonnet-4-6",
      "modified_at": "2026-01-01T00:00:00.000000000+00:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "claude-opus-4-7",
      "modified_at": "2026-01-01T00:00:00.000000000+00:00",
      "size": 7365960935,
      "digest": "9f438cb9cd581fc025612d27f7c1a6669ff83a8bb0ed86c94fcf4c5440555697",
      "details": {
        "format": "gguf",
        "family": "llama",
        "families": null,
        "parameter_size": "13B",
        "quantization_level": "Q4_0"
      }
    },
    {
      "name": "glm-5p1",
      "modified_at": "2025-07-01T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "kimi",
        "families": null,
        "parameter_size": "1T",
        "quantization_level": "none"
      }
    },
    {
      "name": "glm-5p2",
      "modified_at": "2026-06-19T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "kimi",
        "families": null,
        "parameter_size": "1T",
        "quantization_level": "none"
      }
    },
    {
      "name": "glm-5p3",
      "modified_at": "2026-08-28T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "glm",
        "families": null,
        "parameter_size": "743B",
        "quantization_level": "none"
      }
    },
    {
      "name": "qwen3.6:27b",
      "modified_at": "2026-01-01T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "qwen",
        "families": null,
        "parameter_size": "27B",
        "quantization_level": "none"
      }
    },
    {
      "name": "qwen3.6:35b",
      "modified_at": "2026-01-01T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "qwen",
        "families": null,
        "parameter_size": "35B",
        "quantization_level": "none"
      }
    },
    {
      "name": "claude-code/opus",
      "modified_at": "2026-08-13T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "claude-code-cli",
        "families": null,
        "parameter_size": "n/a",
        "quantization_level": "none"
      }
    },
    {
      "name": "claude-code/sonnet",
      "modified_at": "2026-08-13T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "claude-code-cli",
        "families": null,
        "parameter_size": "n/a",
        "quantization_level": "none"
      }
    },
    {
      "name": "claude-code/haiku",
      "modified_at": "2026-08-13T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "claude-code-cli",
        "families": null,
        "parameter_size": "n/a",
        "quantization_level": "none"
      }
    },
    {
      "name": "codex/gpt-5.6-sol",
      "modified_at": "2026-08-13T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "codex-cli",
        "families": null,
        "parameter_size": "n/a",
        "quantization_level": "none"
      }
    },
    {
      "name": "codex/gpt-5.6-terra",
      "modified_at": "2026-08-13T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "codex-cli",
        "families": null,
        "parameter_size": "n/a",
        "quantization_level": "none"
      }
    },
    {
      "name": "codex/gpt-5.6-luna",
      "modified_at": "2026-08-13T00:00:00.000000000+00:00",
      "size": 0,
      "digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "details": {
        "format": "gguf",
        "family": "codex-cli",
        "families": null,
        "parameter_size": "n/a",
        "quantization_level": "none"
      }
    }

  ]
}
"""


MODELS_SHOW: dict[str, Any] = {
    "modelfile": "",
    "parameters": "",
    "template": "{{ if .System }}<|start_header_id|>system<|end_header_id|>\n\n{{ .System }}<|eot_id|>{{ end }}{{ if .Prompt }}<|start_header_id|>user<|end_header_id|>\n\n{{ .Prompt }}<|eot_id|>{{ end }}<|start_header_id|>assistant<|end_header_id|>\n\n{{ .Response }}<|eot_id|>",
    "details": {
        "parent_model": "",
        "format": "gguf",
        "family": "llama",
        "families": ["llama"],
        "parameter_size": "8.0B",
        "quantization_level": "Q4_0",
    },
    "model_info": {
        "general.architecture": "llama",
        "general.file_type": 2,
        "general.parameter_count": 8030261248,
        "general.quantization_version": 2,
        "llama.attention.head_count": 32,
        "llama.attention.head_count_kv": 8,
        "llama.attention.layer_norm_rms_epsilon": 1e-05,
        "llama.block_count": 32,
        "llama.context_length": 8192,
        "llama.embedding_length": 4096,
        "llama.feed_forward_length": 14336,
        "llama.rope.dimension_count": 128,
        "llama.rope.freq_base": 500000,
        "llama.vocab_size": 128256,
        "tokenizer.ggml.bos_token_id": 128000,
        "tokenizer.ggml.eos_token_id": 128009,
        "tokenizer.ggml.merges": [],
        "tokenizer.ggml.model": "gpt2",
        "tokenizer.ggml.pre": "llama-bpe",
        "tokenizer.ggml.token_type": [],
        "tokenizer.ggml.tokens": [],
    },
    "capabilities": ["completion", "vision"],
}


def model_supports_images(model: str) -> bool:
    """Return whether the selected model accepts image content blocks."""
    return not (
        model.startswith("glm-") or model.startswith("accounts/fireworks/models/glm-")
    )


# Default model to use when an unknown model is requested
DEFAULT_MODEL = "claude-sonnet-4-6"


def map_ollama_to_model(ollama_model: str) -> str:
    """Map Ollama model names to Anthropic API model IDs.

    This function handles various model name formats that clients might send,
    including the full Bedrock-style names (us.anthropic.*-v1:0) and maps them
    to the actual Anthropic API model identifiers.

    Args:
        ollama_model: The model name from the Ollama API request

    Returns:
        The Anthropic API model ID to use for inference
    """
    model_mapping = {
        # Claude 4.7 family
        "claude-opus-4-7": "claude-opus-4-7",
        # Claude 4.6 family
        "claude-opus-4-6": "claude-opus-4-6",
        "claude-sonnet-4-6": "claude-sonnet-4-6",
        # Claude 4.5 family
        "us.anthropic.claude-opus-4-5-20251101-v1:0": "claude-opus-4-5-20251101",
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0": "claude-sonnet-4-5-20250929",
        "us.anthropic.claude-haiku-4-5-20251001-v1:0": "claude-haiku-4-5-20251001",
        # Claude 4.1 family
        "us.anthropic.claude-opus-4-1-20250805-v1:0": "claude-opus-4-1-20250805",
        "anthropic.claude-opus-4-1-20250805-v1:0": "claude-opus-4-1-20250805",
        # Claude 4.0 family (retired by Anthropic — fall back to current default)
        "us.anthropic.claude-sonnet-4-20250514-v1:0": DEFAULT_MODEL,
        # Claude 3.7 family
        "us.anthropic.claude-3-7-sonnet-20250219-v1:0": "claude-3-7-sonnet-20250219",
        # Claude 3.5 family
        "us.anthropic.claude-3-5-sonnet-20241022-v2:0": "claude-3-5-sonnet-20241022",
        # Local models (192.168.0.125:11434)
        "qwen3.6:27b": "qwen3.6:27b",
        "qwen3.6:35b": "qwen3.6:35b",
        # Fireworks models
        "kimi-k2p5": "accounts/fireworks/models/kimi-k2p5",
        "kimi-k2p6": "accounts/fireworks/models/kimi-k2p6",
        "kimi-k2p7-code": "accounts/fireworks/models/kimi-k2p7-code",
        "kimi-k3": "accounts/fireworks/models/kimi-k3",
        "glm-5p1": "accounts/fireworks/models/glm-5p1",
        "glm-5p2": "accounts/fireworks/models/glm-5p2",
        "glm-5p3": "accounts/fireworks/models/glm-5p3",
        # Claude Code / Codex CLI backends (subscription usage, not API-key
        # billed — see ClaudeCodeCLIClient/CodexCLIClient)
        "claude-code/opus": "claude-code/opus",
        "claude-code/sonnet": "claude-code/sonnet",
        "claude-code/haiku": "claude-code/haiku",
        "codex/gpt-5.6-sol": "codex/gpt-5.6-sol",
        "codex/gpt-5.6-terra": "codex/gpt-5.6-terra",
        "codex/gpt-5.6-luna": "codex/gpt-5.6-luna",
        # Legacy placeholder mappings (for backwards compatibility)
        "codellama:13b": DEFAULT_MODEL,
        "llama3:latest": DEFAULT_MODEL,
    }
    if ollama_model.startswith("claude-code/") or ollama_model.startswith("codex/"):
        return ollama_model
    return model_mapping.get(ollama_model, DEFAULT_MODEL)


def _detect_image_format(b64_data: str) -> str | None:
    """Detect image MIME type from the first bytes of base64-encoded image data."""
    try:
        # Need ~24 base64 chars to decode 18 bytes; add padding to be safe
        sample = b64_data[:24]
        padding = "=" * ((4 - len(sample) % 4) % 4)
        header = base64.b64decode(sample + padding)[:18]
        if header[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if header[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if header[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return "image/webp"
    except Exception:
        pass
    return None


def _build_anthropic_messages(
    messages: list[dict[str, Any]],
    supports_images: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Transform an Ollama-style message list into Anthropic API format.

    Handles tool_use_call, tool_result, user-with-images, and plain messages
    in a single pass without mutating the input.

    Returns:
        (anthropic_messages, pre_stream_errors) — errors is a list of
        human-readable strings for images whose format could not be detected.
    """
    pre_stream_errors: list[str] = []
    anthropic_messages: list[dict[str, Any]] = []
    for item in messages:
        role = item.get("role", "")
        wants_cache = bool(item.get("cache_control"))

        if role == "tool_use_call":
            tool_use_block: dict[str, Any] = {
                "type": "tool_use",
                "id": item["call"]["id"],
                "name": item["call"]["name"],
                "input": item["call"]["arguments"],
            }
            if wants_cache:
                tool_use_block["cache_control"] = {"type": "ephemeral"}
            anthropic_messages.append(
                {"role": "assistant", "content": [tool_use_block]},
            )

        elif role == "tool_result":
            result_text = item.get("content", "")
            image_result = image_tool_result.parse_image_result(result_text)
            if image_result is not None and supports_images:
                mime_type, img_b64, description = image_result
                result_content: list[dict[str, Any]] = [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime_type,
                            "data": img_b64,
                        },
                    },
                    {"type": "text", "text": description},
                ]
            elif image_result is not None:
                _mime_type, _img_b64, description = image_result
                result_content = [{"type": "text", "text": description}]
            else:
                video_result = video_tool_result.parse_video_result(result_text)
                if video_result is not None:
                    _mime_type, _locator, _size, description = video_result
                    # Video providers do not accept video content blocks here,
                    # and retaining the locator is useless context. The player
                    # fetches bytes independently through the UI bridge.
                    result_text = description
                result_content = [{"type": "text", "text": result_text}]
            tool_result_block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": item["id"],
                "content": result_content,
            }
            if wants_cache:
                tool_result_block["cache_control"] = {"type": "ephemeral"}
            anthropic_messages.append(
                {"role": "user", "content": [tool_result_block]},
            )

        elif role == "user" and "images" in item:
            # Transform Ollama-style images into Claude multimodal content blocks.
            raw_images = item["images"]
            image_blocks: list[dict[str, Any]] = []
            for idx, img_b64 in enumerate(raw_images if supports_images else []):
                mime = _detect_image_format(img_b64)
                if mime is None:
                    try:
                        sample = img_b64[:24]
                        padding = "=" * ((4 - len(sample) % 4) % 4)
                        magic = base64.b64decode(sample + padding)[:6]
                        magic_hex = " ".join(f"{b:02X}" for b in magic)
                    except Exception:
                        magic_hex = "unknown"
                    pre_stream_errors.append(
                        f"Image {idx + 1}: Unknown image format"
                        f" (magic bytes: {magic_hex})",
                    )
                    continue
                image_blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime,
                            "data": img_b64,
                        },
                    },
                )
            text_content = item.get("content", "")
            anthropic_messages.append(
                {
                    "role": "user",
                    "content": image_blocks + [{"type": "text", "text": text_content}],
                },
            )

        else:
            # Plain text message (user or assistant).
            content = item.get("content", "")
            if wants_cache:
                anthropic_messages.append(
                    {
                        "role": role,
                        "content": [
                            {
                                "type": "text",
                                "text": content,
                                "cache_control": {"type": "ephemeral"},
                            },
                        ],
                    },
                )
            else:
                anthropic_messages.append({"role": role, "content": content})

    return anthropic_messages, pre_stream_errors


class OllamaRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the Ollama API emulator."""

    def _wrap_tool_call(self, tool_call_data: dict, token: str | None) -> str:
        """Wrap a tool call with security tags if token is provided."""
        json_str = json.dumps(tool_call_data, indent=2)
        if token:
            return f"\n<tool:{token}>\n{json_str}\n</tool:{token}>\n"
        else:
            return f"\n{json_str}\n"

    def do_GET(self) -> None:
        """Handle GET requests."""
        if self.path == "/api/tags":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(MODELS_JSON.encode())
        else:
            self.send_error(404, "Not Found")

    def _send_text_chunk(self, text: str, count: int):
        """Send a regular text chunk."""
        now = datetime.datetime.now(datetime.UTC).astimezone()
        local_timestamp = self._format_timestamp(now)
        response = {
            "model": "codellama:13b",
            "created_at": local_timestamp,
            "message": {"role": "assistant", "content": text},
            "done": False,
        }
        self.wfile.write(json.dumps(response).encode())
        self.wfile.write(b"\n")
        self.wfile.flush()

    def _send_cli_tool_event(self, event: dict[str, Any]) -> None:
        """Forward a CLI-owned media call without asking Alpaca to execute it."""
        response = {
            "model": "codellama:13b",
            "message": {"role": "assistant", "content": ""},
            "done": False,
            "cli_tool_event": event,
        }
        self.wfile.write(json.dumps(response).encode())
        self.wfile.write(b"\n")
        self.wfile.flush()

    def _send_cli_activity(self, event: dict[str, Any]) -> None:
        """Tell the client what a CLI backend is doing right now."""
        response = {
            "model": "codellama:13b",
            "message": {"role": "assistant", "content": ""},
            "done": False,
            "cli_activity": {
                key: event.get(key, "") for key in ("agent", "state", "tool", "detail")
            },
        }
        self.wfile.write(json.dumps(response).encode())
        self.wfile.write(b"\n")
        self.wfile.flush()

    def _send_completion_chunk(
        self,
        count: int,
        stop_reason: str = "stop",
        tool_calls: list[Any] | None = None,
        invocation_metrics: dict | None = None,
        error: str | None = None,
    ):
        """Send the final completion chunk."""
        now = datetime.datetime.now(datetime.UTC).astimezone()
        local_timestamp = self._format_timestamp(now)

        message: dict[str, Any] = {
            "role": "assistant",
            "content": "",
        }

        # Add tool calls to the message if they exist
        if tool_calls:
            message["tool_calls"] = tool_calls

        response = {
            "model": "codellama:13b",
            "created_at": local_timestamp,
            "message": message,
            "done": True,
            "done_reason": stop_reason,
            "eval_count": count,
        }

        if invocation_metrics:
            response["invocation_metrics"] = invocation_metrics
        if error is not None:
            response["error"] = error

        self.wfile.write(json.dumps(response).encode())
        self.wfile.write(b"\n")
        self.wfile.flush()

    def _format_timestamp(self, dt: datetime.datetime) -> str:
        """Format timestamp in the expected format."""
        local_timestamp = dt.strftime("%Y-%m-%dT%H:%M:%S.%f")
        local_timestamp = local_timestamp[:-3] + "000"
        local_timestamp += dt.strftime("%z")
        return local_timestamp[:-2] + ":" + local_timestamp[-2:]

    def _convert_tools_to_anthropic_format(self, tools: list[dict]) -> list[dict]:
        """Convert OpenAI-style tools to Anthropic format."""
        anthropic_tools = []
        for tool in tools:
            if "function" in tool:
                func = tool["function"]
                anthropic_tool = {
                    "name": func.get("name", ""),
                    "description": func.get("description", ""),
                    "input_schema": func.get("parameters", {}),
                }
                anthropic_tools.append(anthropic_tool)
        return anthropic_tools

    def _process_stream(self, stream, tool_call_token: str | None = None):
        """Process streaming response."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()

        response_body = ""
        count = 0
        stop_reason = "stop"
        in_tool = False
        current_tool_id = ""
        current_tool_name = ""
        tool_arguments_buffer = ""
        input_tokens: int | None = None
        output_tokens: int | None = None
        cached_tokens: int = 0
        start_time = time.time()
        stream_error: Exception | None = None

        def _events_tolerating_mid_stream_failure():
            """Stop iteration cleanly on a mid-stream error instead of

            propagating it — a network hiccup, malformed event, or the
            provider dropping the connection must still fall through to
            the token-accounting code below. Everything generated before
            the failure was already billed; losing it from our own count
            entirely (the previous behavior) made the discrepancy between
            what we report and what the provider actually bills far worse
            than a partial/estimated count does.
            """
            nonlocal stream_error
            try:
                yield from stream
            except Exception as e:
                stream_error = e
                print(f"⚠️ Stream processing error after {count} chunks: {e}")

        # do_POST's own try/except is not a working safety net for anything
        # in this loop: by the time it runs, send_response(200) and
        # end_headers() already ran above, so do_POST's send_error(500, ...)
        # assumes a fresh, header-less response and can itself fail
        # silently. Confirmed by reading the code, not reproduced live, but
        # it is the one path here where *any* exception -- from any future
        # cause, not just the ones already known -- had no working way to
        # reach the client at all: total silence until the client's own
        # read-timeout fired, indistinguishable from the server still
        # working. Catching it here and routing through stream_error reuses
        # the exact completion-chunk mechanism _events_tolerating_mid_
        # stream_failure already uses for a generator-level failure, so
        # every failure mode ends in a real, parseable error the client
        # sees immediately instead of dead air.
        try:
            if stream:
                for event in _events_tolerating_mid_stream_failure():
                    if event.get("type") == "cli_approvals":
                        # Live request IDs authorize exactly one reply. Never log them.
                        self.wfile.write(
                            json.dumps({"cli_approvals": event["requests"]}).encode()
                            + b"\n",
                        )
                        self.wfile.flush()
                        continue
                    _console_logger.debug("Provider stream event: %s", event)
                    val: dict[str, Any] = event

                    if val.get("type") == "alpaca_tool_event":
                        self._send_cli_tool_event(val)

                    elif val.get("type") == "cli_activity":
                        self._send_cli_activity(val)

                    elif val.get("type") == "cli_heartbeat":
                        # Keeps the local socket alive through long silent CLI
                        # tool calls (see _run_cli_jsonl) — an empty chunk is a
                        # no-op for every consumer of this stream.
                        self._send_text_chunk("", count)

                    elif val.get("type") == "content_block_delta" and (
                        "thinking" in val.get("delta", {})
                    ):
                        # Fireworks reasoning models can emit thousands of
                        # thinking deltas before any visible text or tool call.
                        # We intentionally do not expose private reasoning, but
                        # dropping those events entirely makes an active model
                        # indistinguishable from a dead connection downstream.
                        self._send_text_chunk("", count)

                    elif val.get("type") == "cli_usage":
                        # CLI agent backends run their own multi-step tool loops.
                        # Their final usage records already cover the complete
                        # invocation and use provider-specific cache semantics,
                        # so accept normalized totals instead of trying to
                        # reconstruct them from Anthropic stream events.
                        usage = val.get("usage", {})
                        input_tokens = usage.get("input_token_count")
                        output_tokens = usage.get("output_token_count")
                        cached_tokens = usage.get("cached_input_token_count", 0)

                    elif val.get("type") == "message_start":
                        usage = val.get("message", {}).get("usage", {})
                        # Anthropic splits input across three fields when prompt caching
                        # is active; sum them for the true total.  Fireworks may send 0
                        # for input_tokens and put the real count in the cache fields.
                        _it = usage.get("input_tokens") or 0
                        _cw = usage.get("cache_creation_input_tokens") or 0
                        _cr = usage.get("cache_read_input_tokens") or 0
                        _total = _it + _cw + _cr
                        input_tokens = _total if _total > 0 else None
                        # cache_read is billed at ~10% of input price, cache_creation
                        # at ~1.25x — both are still "cached" in the sense that the
                        # UI cares about: not fresh full-price input tokens.
                        cached_tokens = _cw + _cr

                    elif (
                        val.get("type") == "content_block_delta"
                        and "delta" in val
                        and ("text" in val["delta"])
                    ):
                        text_chunk = val["delta"]["text"]
                        response_body += text_chunk
                        self._send_text_chunk(text_chunk, count)
                        count += 1

                    elif (
                        val.get("type") == "content_block_start"
                        and val.get("content_block", {}).get("type") == "tool_use"
                    ):
                        tool_block = val["content_block"]
                        # Store tool info for later
                        current_tool_name = tool_block.get("name", "")
                        current_tool_id = tool_block.get("id", "")
                        tool_arguments_buffer = ""
                        in_tool = True
                        print(
                            f"🔧 Tool use started: {current_tool_name} (id: {current_tool_id})",
                        )
                        count += 1

                    elif (
                        val.get("type") == "content_block_delta"
                        and "delta" in val
                        and ("partial_json" in val["delta"])
                    ):
                        # Accumulate tool arguments
                        args_chunk = val["delta"]["partial_json"]

                        if in_tool:
                            tool_arguments_buffer += args_chunk
                        else:
                            self._send_text_chunk(args_chunk, count)
                        count += 1

                    elif val.get("type") == "content_block_stop":
                        # Send tool call end as text
                        if in_tool:
                            # Parse accumulated arguments
                            try:
                                if tool_arguments_buffer.strip():
                                    arguments = json.loads(tool_arguments_buffer)
                                else:
                                    arguments = {}
                            except json.JSONDecodeError as e:
                                print(f"⚠️ Failed to parse tool arguments: {e}")
                                arguments = {}

                            # Build the tool call structure
                            custom_tool_call = {
                                "tool_call": {
                                    "name": current_tool_name,
                                    "id": current_tool_id,
                                    "arguments": arguments,
                                },
                            }

                            # Use _wrap_tool_call for secure tag-based detection
                            tool_call_text = self._wrap_tool_call(
                                custom_tool_call,
                                tool_call_token,
                            )
                            print(
                                f"🔧 Sending tool call (token: {'yes' if tool_call_token else 'no'}): {tool_call_text[:100]}...",
                            )
                            self._send_text_chunk(tool_call_text, count)
                            in_tool = False
                            current_tool_id = ""
                            current_tool_name = ""
                            tool_arguments_buffer = ""
                        else:
                            self._send_text_chunk("", count)
                        count += 1

                    elif (
                        val.get("type") == "message_delta"
                        and "delta" in val
                        and ("stop_reason" in val["delta"])
                    ):
                        stop_reason = val["delta"]["stop_reason"]
                        usage = val.get("usage", {})
                        # output tokens — prefer Anthropic name, fall back to OpenAI name
                        _out = usage.get("output_tokens") or usage.get(
                            "completion_tokens",
                        )
                        if _out is not None:
                            output_tokens = _out
                        # input tokens — sum all fields; Fireworks may only fill in the
                        # real value here (sending a placeholder 0 in message_start).
                        _it = usage.get("input_tokens") or 0
                        _cw = usage.get("cache_creation_input_tokens") or 0
                        _cr = usage.get("cache_read_input_tokens") or 0
                        _total = _it + _cw + _cr
                        if _total > 0:
                            input_tokens = _total
                            cached_tokens = _cw + _cr
        except (BrokenPipeError, ConnectionResetError):
            # Stop closed the socket. Close the generator now to release the
            # pending permissions and process tree, without writing a final frame.
            if hasattr(stream, "close"):
                stream.close()
            return
        except Exception as e:
            stream_error = e
            print(f"⚠️ Error handling stream event after {count} chunks: {e}")

        elapsed_ms = int((time.time() - start_time) * 1000)

        # output_tokens only ever gets set from the terminal message_delta
        # event above. If the stream ended — cleanly or via the exception
        # handled by _events_tolerating_mid_stream_failure — without one,
        # estimate it from what we actually received rather than reporting
        # nothing for this call. Silently dropping a call's accounting
        # entirely (the previous behavior: no metrics at all unless BOTH
        # values were cleanly present) is worse than an approximate count,
        # since the provider bills for it either way.
        estimated_output = False
        if output_tokens is None and response_body:
            output_tokens = math.ceil(len(response_body) / 4.0)
            estimated_output = True

        invocation_metrics: dict | None = None
        if input_tokens is not None or output_tokens is not None:
            invocation_metrics = {
                "input_token_count": input_tokens or 0,
                "cached_input_token_count": cached_tokens,
                "output_token_count": output_tokens or 0,
                "invocation_latency_ms": elapsed_ms,
            }
            if estimated_output or stream_error is not None:
                print(
                    f"⚠️ Partial/estimated invocation_metrics "
                    f"(estimated_output={estimated_output}, "
                    f"stream_error={stream_error!r}): {invocation_metrics}",
                )

        if stream_error is not None:
            stop_reason = "error"

        self._send_completion_chunk(
            count,
            stop_reason,
            invocation_metrics=invocation_metrics,
            error=str(stream_error) if stream_error is not None else None,
        )

    def do_POST(self) -> None:
        """Handle POST requests."""
        if self.path == "/api/chat/decision":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1024:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                accepted = cli_approvals.resolve(data["id"], data["approved"])
            except (ValueError, KeyError, TypeError):
                self.send_error(400, "Invalid approval reply")
                return
            self.send_response(204 if accepted else 409)
            self.end_headers()
            return
        if self.path == "/api/show":
            # Handle model info requests
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            content_length = int(self.headers["Content-Length"])
            post_data = self.rfile.read(content_length)
            request_data = json.loads(post_data.decode("utf-8"))
            print(f"Show request: {request_data}")
            model_show = dict(MODELS_SHOW)
            requested_model = request_data.get("name", request_data.get("model", ""))
            if not model_supports_images(requested_model):
                model_show["capabilities"] = ["completion"]
            v = json.dumps(model_show)
            self.wfile.write(v.encode())
            self.wfile.write(b"\n")
            self.wfile.flush()
        elif self.path in ("/api/chat", "/api/chat/interactive"):
            content_length = int(self.headers["Content-Length"])
            post_data = self.rfile.read(content_length)
            try:
                request_data = json.loads(post_data.decode("utf-8"))
                messages_raw: list[dict[str, Any]] = request_data.get("messages", [])
                tools = request_data.get("tools", [])
                requested_model = request_data.get(
                    "model",
                    DEFAULT_MODEL,
                )
                conversation_id = request_data.get("conversation_id")
                working_directory = request_data.get("working_directory")
                if not isinstance(working_directory, str):
                    working_directory = None
                surface_socket = request_data.get("surface_socket")
                if not isinstance(surface_socket, str):
                    surface_socket = None
                pack_control = request_data.get("pack_control")
                if not isinstance(pack_control, str):
                    pack_control = None

                # Extract tool call token from headers for secure tag-based detection
                tool_call_token = self.headers.get("X-Tool-Call-Token")
                if tool_call_token:
                    _console_logger.debug(
                        "Received tool call token: %s...",
                        tool_call_token[:8],
                    )
                else:
                    _console_logger.debug(
                        "No tool call token provided; tool calls will use legacy format",
                    )

                # Use the model mapping function to get the Anthropic API model ID
                model = map_ollama_to_model(requested_model)
                if (
                    request_data.get("require_exact_model")
                    and model == DEFAULT_MODEL
                    and requested_model != DEFAULT_MODEL
                ):
                    raise ValueError(
                        f"Model {requested_model!r} would fall back to {DEFAULT_MODEL!r}; refusing task",
                    )
                _console_logger.debug(
                    "Requested model %s mapped to %s",
                    requested_model,
                    model,
                )

                # Extract system prompt from request (Ollama API format)
                request_system = request_data.get("system")
                if request_system:
                    _console_logger.debug(
                        "Received system prompt from request (%d chars)",
                        len(request_system),
                    )

                _console_logger.debug("Received %d tools", len(tools))
                messages_out: list[dict[str, Any]] = []
                for _i, item in enumerate(messages_raw):
                    _console_logger.debug("Received message: %s", item)
                    # Pass through messages as-is to preserve complex content blocks
                    # (tool_use, tool_result, multi-modal, etc.)
                    if isinstance(item, dict):
                        messages_out.append(item)
                self._handle_request_with_tools(
                    messages_out,
                    tools,
                    model,
                    tool_call_token,
                    request_system,
                    conversation_id,
                    working_directory,
                    surface_socket,
                    pack_control,
                    auto_approve=self.path == "/api/chat",
                )
            except json.JSONDecodeError:
                self.send_error(400, "Invalid JSON")
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as e:
                self.send_error(500, f"Internal Server Error: {str(e)}")
        else:
            self.send_error(404, "Not Found")

    def _handle_request_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict],
        model: str = "claude-3-5-sonnet-20240620",
        tool_call_token: str | None = None,
        request_system: str | None = None,
        conversation_id: int | str | None = None,
        working_directory: str | None = None,
        surface_socket: str | None = None,
        pack_control: str | None = None,
        auto_approve: bool = True,
    ):
        """Handle requests with optional tools."""
        anthropic_tools = None
        tool_choice = None
        if tools:
            anthropic_tools = self._convert_tools_to_anthropic_format(tools)
            tool_choice = {"type": "auto"}

        # Build system blocks: SYSTEM_PROMPT is always cached as its own block so
        # the cache key is stable even when request_system varies per call.
        system_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            },
        ]
        if request_system:
            system_blocks.append({"type": "text", "text": request_system})

        backend = get_client_for_model(model)
        stream = backend.stream_complete(
            messages=messages,
            model=model,
            max_tokens=40000,
            system=system_blocks,
            tools=anthropic_tools,
            tool_choice=tool_choice,
            conversation_id=conversation_id,
            working_directory=working_directory,
            surface_socket=surface_socket,
            pack_control=pack_control,
            auto_approve=auto_approve,
        )
        self._process_stream(stream, tool_call_token)


class ClaudeClient:
    """Client for interacting with Anthropic's Claude API"""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://api.anthropic.com/v1",
    ) -> None:
        """Initialize the Claude client with your API key"""
        self.api_key: str | None = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise ValueError(
                "Anthropic API key is required. Set it directly or via ANTHROPIC_API_KEY environment variable.",
            )
        self.base_url: str = base_url
        self.headers: dict[str, str] = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    def complete(
        self,
        prompt: str,
        model: str = "claude-3-5-sonnet-20240620",
        max_tokens: int = 8192,
        temperature: float = 0.7,
        system: str | None = None,
    ) -> dict[str, Any]:
        """
        Send a completion request to Claude 3.7 Sonnet

        Args:
            prompt: The user prompt to send to Claude
            model: The Claude model to use (default is claude-3-5-sonnet-20240620)
            max_tokens: Maximum tokens to generate in the response
            temperature: The sampling temperature (0-1)
            system: Optional system prompt to set context

        Returns:
            Dict containing the API response
        """
        url: str = f"{self.base_url}/messages"
        messages: list[dict[str, str]] = [{"role": "user", "content": prompt}]
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if system:
            payload["system"] = system
        response: requests.Response = requests.post(
            url,
            headers=self.headers,
            json=payload,
            timeout=120,
        )
        if response.status_code != 200:
            print(f"Error: {response.status_code}")
            print(response.text)
            response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def stream_complete(
        self,
        messages: list[dict[str, str]] = [],
        model: str = "claude-3-5-sonnet-20240620",
        max_tokens: int = 8192,
        temperature: float = 0.7,
        system: str | list[dict[str, Any]] | None = None,
        tools: list[dict] | None = None,
        tool_choice: dict | None = None,
        conversation_id: int | str | None = None,
        working_directory: str | None = None,
        surface_socket: str | None = None,
        pack_control: str | None = None,
        auto_approve: bool = True,
    ) -> Generator[dict[str, Any], None, None]:
        """
        Send a streaming completion request to Claude 3.7 Sonnet

        Args:
            messages: The messages to send to Claude
            model: The Claude model to use (default is claude-3-5-sonnet-20240620)
            max_tokens: Maximum tokens to generate in the response
            temperature: The sampling temperature (0-1)
            system: Optional system prompt to set context
            tools: Optional list of tools in Anthropic format
            conversation_id: Unused here — Anthropic's own cache is a
                distributed hash lookup with no replica affinity to pin
                (see FireworksClient.stream_complete, which does need it).
                Accepted for signature parity with FireworksClient since
                both are called interchangeably via get_client_for_model().

        Yields:
            Chunks of the response as they are received
        """
        url: str = f"{self.base_url}/messages"

        anthropic_messages, pre_stream_errors = _build_anthropic_messages(messages)

        if pre_stream_errors:
            error_text = "\n".join(pre_stream_errors) + "\n\n"
            yield {
                "type": "content_block_delta",
                "delta": {"text": error_text},
            }

        payload: dict[str, Any] = {
            "model": model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        print(payload)
        if system:
            if isinstance(system, list):
                payload["system"] = system
            else:
                payload["system"] = [
                    {
                        "type": "text",
                        "text": system,
                        "cache_control": {"type": "ephemeral"},
                    },
                ]
        if tools:
            tools_with_cache = list(tools)
            tools_with_cache[-1] = {
                **tools_with_cache[-1],
                "cache_control": {"type": "ephemeral"},
            }
            payload["tools"] = tools_with_cache
        if tool_choice:
            payload["tool_choice"] = tool_choice
        response: requests.Response = requests.post(
            url,
            headers=self.headers,
            json=payload,
            stream=True,
        )

        if response.status_code != 200:
            print(f"Error: {response.status_code}")
            print(response.text)
            response.raise_for_status()
        for line in response.iter_lines():
            if line:
                line_text: str = line.decode("utf-8")
                if line_text.startswith("data: "):
                    json_str: str = line_text[6:]
                    if json_str.strip() == "[DONE]":
                        break
                    try:
                        chunk: dict[str, Any] = json.loads(json_str)
                        yield chunk
                    except json.JSONDecodeError:
                        print(f"Failed to decode JSON: {json_str}")


class FireworksClient:
    """Client for Fireworks AI via its Anthropic-compatible Messages API."""

    # A read timeout measures silence between bytes, not total generation
    # time. Active reasoning streams continuously, so two minutes without a
    # byte indicates a stalled provider connection rather than a long answer.
    # Without this bound the proxy request can block forever, leaving the app's
    # own request waiting on a local socket that will never complete.
    STREAM_TIMEOUT: tuple[int, int] = (10, 120)

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key or os.environ.get("FIREWORKS_API_KEY")
        if not self.api_key:
            raise ValueError(
                "Fireworks API key is required. Set it via FIREWORKS_API_KEY environment variable.",
            )
        self.base_url: str = "https://api.fireworks.ai/inference/v1"
        self.headers: dict[str, str] = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    def complete(
        self,
        prompt: str,
        model: str = "accounts/fireworks/models/kimi-k2p5",
        max_tokens: int = 1024,
        temperature: float = 0.7,
        system: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/messages"
        messages: list[dict[str, str]] = [{"role": "user", "content": prompt}]
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system:
            payload["system"] = system
        response = requests.post(url, headers=self.headers, json=payload, timeout=120)
        if response.status_code != 200:
            print(f"Error: {response.status_code}")
            print(response.text)
            response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def stream_complete(
        self,
        messages: list[dict[str, str]] = [],
        model: str = "accounts/fireworks/models/kimi-k2p5",
        max_tokens: int = 8192,
        temperature: float = 0.7,
        system: str | list[dict[str, Any]] | None = None,
        tools: list[dict] | None = None,
        tool_choice: dict | None = None,
        conversation_id: int | str | None = None,
        working_directory: str | None = None,
        surface_socket: str | None = None,
        pack_control: str | None = None,
        auto_approve: bool = True,
    ) -> Generator[dict[str, Any], None, None]:
        url = f"{self.base_url}/messages"

        anthropic_messages, pre_stream_errors = _build_anthropic_messages(
            messages,
            supports_images=model_supports_images(model),
        )

        if pre_stream_errors:
            error_text = "\n".join(pre_stream_errors) + "\n\n"
            yield {
                "type": "content_block_delta",
                "delta": {"text": error_text},
            }

        payload: dict[str, Any] = {
            "model": model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }
        print(payload)
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
        # Fireworks' prompt cache is local to whichever replica wrote it —
        # unlike Anthropic's own hash-keyed distributed cache, there's no
        # affinity by default, so a multi-call tool loop (each request
        # potentially hitting a different replica) gets near-zero cache
        # hits despite resending an otherwise-identical prefix. Pinning
        # all calls for one conversation to the same replica is what
        # makes the cache_control breakpoints upstream actually pay off.
        request_headers = self.headers
        if conversation_id is not None:
            request_headers = {
                **self.headers,
                "x-session-affinity": str(conversation_id),
            }
        response = requests.post(
            url,
            headers=request_headers,
            json=payload,
            stream=True,
            timeout=self.STREAM_TIMEOUT,
        )
        if response.status_code != 200:
            print(f"Error: {response.status_code}")
            print(response.text)
            response.raise_for_status()
        for line in response.iter_lines():
            if not line:
                continue
            line_text = line.decode("utf-8")
            if not line_text.startswith("data:"):
                continue
            json_str = line_text[5:].lstrip()
            if json_str.strip() == "[DONE]":
                break
            try:
                yield json.loads(json_str)
            except json.JSONDecodeError:
                print(f"Failed to decode JSON: {json_str}")


def _flatten_transcript(messages: list[dict[str, Any]]) -> str:
    """Turn an Ollama-style message list into a plain-text transcript.

    Used for the CLI-backed clients, which take one prompt per turn
    rather than a structured message array. This intentionally discards
    tool_use_call/tool_result blocks — under the CLI backends, tool
    execution happens inside the CLI's own agent loop (see
    ClaudeCodeCLIClient/CodexCLIClient), not via messages this app sent,
    so any such blocks in history came from a different backend and
    aren't reproducible here. Best-effort str() rendering keeps those
    turns visible rather than dropping them silently.
    """
    lines: list[str] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = item.get("role", "user")
        content = item.get("content", "")
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    parts.append(block.get("text") or str(block))
                else:
                    parts.append(str(block))
            content = "\n".join(parts)
        label = "Assistant" if role == "assistant" else "User"
        lines.append(f"{label}: {content}")
    return "\n\n".join(lines)


def _cli_mcp_servers(
    media_event_path: str,
    working_directory: str | None,
    surface_socket: str | None = None,
    pack_control: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return configured MCP servers plus Alpaca's CLI media bridge."""
    servers: dict[str, dict[str, Any]] = {}
    if os.path.exists(MCP_SERVERS_FILE):
        try:
            with open(MCP_SERVERS_FILE, encoding="utf-8") as file:
                raw = json.load(file)
            for name, spec in raw.items():
                if not isinstance(spec, dict):
                    continue
                command_list = spec.get("command", [])
                if not command_list:
                    continue
                servers[name] = {
                    "command": command_list[0],
                    "args": list(command_list[1:]) + list(spec.get("args", [])),
                }
                if isinstance(spec.get("env"), dict):
                    servers[name]["env"] = dict(spec["env"])
        except (OSError, json.JSONDecodeError) as error:
            print(f"[warn] Could not read {MCP_SERVERS_FILE} for CLI MCP: {error}")

    if pack_control:
        servers["alpaca-pack-tasks"] = {
            "command": sys.executable,
            "args": [
                os.path.join(os.path.dirname(__file__), "pack_task_mcp_server.py"),
            ],
            "env": {"ALPACA_PACK_CONTROL_FILE": pack_control},
        }

    media_env = {"ALPACA_CLI_MEDIA_EVENTS": media_event_path}
    if working_directory:
        media_env["ALPACA_WORKSPACE"] = working_directory
    servers["alpaca-media"] = {
        "command": sys.executable,
        "args": [os.path.join(os.path.dirname(__file__), "cli_media_mcp_server.py")],
        "env": media_env,
    }

    # CLI-backed models run their own agent loop and therefore never receive
    # AppCore's in-process internal tools. Expose the conversation tools
    # over MCP, with an explicit path because the CLI cwd is commonly a project
    # workspace rather than the directory that owns conversations.db. A Pack
    # socket identifies its session directory and therefore its isolated DB.
    conversation_script = os.path.join(
        os.path.dirname(__file__),
        "conversation_mcp_server.py",
    )
    if os.path.isfile(conversation_script):
        if surface_socket:
            session_dir = os.path.dirname(os.path.dirname(surface_socket))
            conversation_db = os.path.join(session_dir, "conversations.db")
        else:
            conversation_db = os.path.abspath("conversations.db")
        servers["conversation-history"] = {
            "command": sys.executable,
            "args": [conversation_script],
            "env": {"ALPACA_CONVERSATIONS_DB": conversation_db},
        }
        if pack_control:
            # Ask the owning AppCore for live tabs as well as its saved DB.
            servers["conversation-history"]["env"][
                "ALPACA_PACK_CONTROL_FILE"
            ] = pack_control

    # Unlike a raw mcp_servers.json entry (left as-is above, matching alpaca's
    # own flat-command format), this one must survive the CLI subprocess's
    # cwd being the *workspace*, not the repo -- a bare "python" or a
    # relative "surface_mcp_server.py" would only resolve by accident, the
    # same class of bug pack_daemon.py's _absolutize_mcp_config exists to
    # prevent for the non-CLI path.
    #
    # Gated on surface_socket, unlike alpaca-media which is unconditional:
    # only pack_daemon.py ever sets it (see tab.surface_socket), so its
    # presence *is* "this is a Pack tab" -- surfaces can never work on a
    # local tab (no Xvfb/x11vnc on Windows, or without a remote host at
    # all), so registering this server there is pure added risk for zero
    # benefit: a second MCP subprocess spawned on every single CLI turn,
    # importing a module tree (core.surface_control, core.surface_protocol)
    # that has never been exercised outside a Pack session, for a
    # capability that will only ever refuse with "no display available."
    surface_script = os.path.join(os.path.dirname(__file__), "surface_mcp_server.py")
    if surface_socket and os.path.isfile(surface_script):
        # ALPACA_CLI_MEDIA_EVENTS is the same side channel alpaca-media uses
        # (both write to the one file this turn already created; _run_cli_
        # jsonl's reader is generic per-line, not media-specific) -- without
        # it, a CLI-backed model's tool_use/tool_result blocks never reach
        # Alpaca's own chat_state at all (they're suppressed to avoid double
        # execution), so surface_open's card would only ever exist inside
        # the CLI's own internal context. Confirmed live: the model, unable
        # to parse the raw sentinel it got back, invented its own broken
        # markdown image instead of a real live-surface card.
        # SurfaceControlClient.discover()'s cwd check misses this process
        # (its cwd is the workspace, not the Pack session directory), and
        # its "exactly one session on this host" fallback is ambiguous the
        # moment a second Pack tab is open -- confirmed live, 7 concurrent
        # sessions all returning no display available. Passing the exact
        # socket forward sidesteps discovery entirely.
        surface_env = {
            "ALPACA_CLI_MEDIA_EVENTS": media_event_path,
            "ALPACA_SURFACE_SOCKET": surface_socket,
        }
        servers["alpaca-surface"] = {
            "command": sys.executable,
            "args": [surface_script],
            "env": surface_env,
        }
    # Unlike alpaca-surface directly above, this one is NOT gated on
    # surface_socket. Surfaces need a remote X display and so genuinely
    # can't work on a local tab; artifacts need nothing but a directory
    # this process can write to, and the CSP/sandbox that make them safe
    # are applied by ArtifactStore and ArtifactPanel, not by anything
    # Pack-specific. The socket a Pack session uses isn't providing
    # *access* either — the MCP subprocess and the daemon share a host and
    # a filesystem — it's providing ownership, which a local tab has no
    # need for. So Pack keeps the socket; a local tab gets a root and
    # writes the store directly (see artifact_mcp_server._client).
    artifact_script = os.path.join(os.path.dirname(__file__), "artifact_mcp_server.py")
    if os.path.isfile(artifact_script):
        artifact_env = {"ALPACA_CLI_MEDIA_EVENTS": media_event_path}
        if surface_socket:
            session_dir = os.path.dirname(os.path.dirname(surface_socket))
            artifact_env["ALPACA_ARTIFACT_SOCKET"] = os.path.join(
                session_dir,
                "artifacts",
                "control.sock",
            )
        else:
            # Resolved here rather than left to the child: the CLI
            # subprocess runs with the *workspace* as its cwd, so a
            # cwd-relative default there would scatter artifacts into
            # whatever directory the turn happened to run in — and
            # webview_api.artifact_attach, resolving its own cwd, would
            # never find them again.
            artifact_env[LOCAL_ARTIFACT_ROOT_ENV] = str(local_artifact_root().resolve())
        servers["alpaca-artifact"] = {
            "command": sys.executable,
            "args": [artifact_script],
            "env": artifact_env,
        }
    return servers


def _build_claude_mcp_config_file(
    media_event_path: str,
    working_directory: str | None,
    surface_socket: str | None = None,
    pack_control: str | None = None,
) -> str:
    """Translate alpaca-assist's mcp_servers.json into the schema `claude
    --mcp-config` actually expects.

    alpaca's own format (read directly by mcp_manager.py) is a flat
    {name: {command: [...], args: [...]}} map. Claude Code's MCP config
    schema is {"mcpServers": {name: {"command": <string>, "args": [...]}}}
    — confirmed against a real `claude -p --mcp-config` run, which
    rejects alpaca's raw file with "mcpServers: Invalid input: expected
    record, received undefined". The built-in media bridge means this always
    returns a config path, even when mcp_servers.json is absent. The caller
    must delete the temporary file.
    """
    fd, path = tempfile.mkstemp(prefix="alpaca_claude_mcp_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(
            {
                "mcpServers": _cli_mcp_servers(
                    media_event_path,
                    working_directory,
                    surface_socket,
                    pack_control,
                ),
            },
            f,
        )
    return path


def _codex_mcp_overrides(
    media_event_path: str,
    working_directory: str | None,
    surface_socket: str | None = None,
    pack_control: str | None = None,
    *,
    auto_approve: bool = True,
) -> list[str]:
    """Build `-c mcp_servers.<name>...` overrides for `codex exec`.

    `codex exec -c key=value` splits `key` on literal dots itself rather
    than parsing it as TOML, so a JSON/TOML-quoted name segment (e.g.
    `"alpaca-media"`) doesn't get its quotes stripped the way a real TOML
    dotted-key parser would — they end up baked into the registered server
    name (confirmed via `codex mcp list --json`: a quoted override produces
    the literal name `"alpaca-media"`, quote characters included), which
    silently drops it from the tools offered to the model. TOML bare keys
    already allow `[A-Za-z0-9_-]`, which covers every server name this app
    produces (the built-in "alpaca-media" and user keys from
    mcp_servers.json), so names are passed unquoted; anything outside that
    set is skipped rather than emitted broken.
    """
    overrides: list[str] = []
    for name, spec in _cli_mcp_servers(
        media_event_path,
        working_directory,
        surface_socket,
        pack_control,
    ).items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            print(
                f"[warn] Skipping MCP server {name!r} for codex: name isn't a valid TOML bare key",
            )
            continue
        prefix = f"mcp_servers.{name}"
        if not auto_approve:
            overrides.extend(("-c", f'{prefix}.default_tools_approval_mode="prompt"'))
        overrides.extend(("-c", f"{prefix}.command={json.dumps(spec['command'])}"))
        overrides.extend(("-c", f"{prefix}.args={json.dumps(spec.get('args', []))}"))
        for env_name, value in spec.get("env", {}).items():
            overrides.extend(
                ("-c", f"{prefix}.env.{env_name}={json.dumps(value)}"),
            )
    return overrides


def _prepare_cli_images(
    messages: list[dict[str, Any]],
) -> tuple[str, str | None, list[str]]:
    """Materialize base64 attachments for CLIs, returning prompt/tempdir/paths."""
    temp_dir: str | None = None
    paths: list[str] = []
    prepared: list[dict[str, Any]] = []
    for message_index, message in enumerate(messages):
        item = dict(message)
        images = list(item.get("images", []))
        # Stored image tool results carry base64 in their text sentinel.
        # Reattach them like user images, never as millions of text tokens.
        if item.get("role") == "tool_result" and isinstance(item.get("content"), str):
            image_result = image_tool_result.parse_image_result(item["content"])
            if image_result is not None:
                _mime_type, image_data, description = image_result
                images.append(image_data)
                item["content"] = description
        image_lines: list[str] = []
        for image_index, image in enumerate(images):
            try:
                mime_type = _detect_image_format(image)
                if mime_type is None:
                    continue
                if temp_dir is None:
                    temp_dir = tempfile.mkdtemp(prefix="alpaca_cli_images_")
                extension = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/gif": ".gif",
                    "image/webp": ".webp",
                }[mime_type]
                path = os.path.join(
                    temp_dir,
                    f"message-{message_index + 1}-image-{image_index + 1}{extension}",
                )
                with open(path, "wb") as file:
                    file.write(base64.b64decode(image, validate=True))
                paths.append(path)
                image_lines.append(f"Attached image: {path}")
            except (KeyError, OSError, ValueError):
                continue
        if image_lines:
            item["content"] = f"{item.get('content', '')}\n\n" + "\n".join(image_lines)
        prepared.append(item)
    return _flatten_transcript(prepared), temp_dir, paths


# Well under StreamingHandler.STREAM_TIMEOUT's 120s read timeout
# (core/chat_tab_streaming.py) — CLI backends can go silent for minutes
# while a tool call (e.g. rendering several images/videos) runs with no
# stdout in between, unlike token-streaming models where the assumption
# "at least one byte per token" holds. A heartbeat this frequent keeps the
# local HTTP socket alive through those gaps without the client ever
# needing to know a CLI subprocess is involved.
_CLI_HEARTBEAT_INTERVAL_SECS = 20


# How long a CLI gets to exit on its own once its stdout has closed, and to die
# after being killed, before this thread stops waiting on it.
_CLI_EXIT_GRACE_SECS = 10
_CLI_STDERR_KEEP_CHARS = 20000


def _kill_cli_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill a CLI subprocess together with its MCP servers and tool children."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        # proc.kill() alone would orphan the MCP servers (and the venv
        # launcher's real python.exe beneath each of them).
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _run_cli_jsonl(
    cmd: list[str],
    prompt: str,
    working_directory: str | None = None,
    media_event_path: str | None = None,
    interactive: cli_approvals.ClaudeApprovals | CodexApprovals | None = None,
) -> Generator[dict[str, Any], None, None]:
    """Run a CLI subprocess, feed it `prompt` on stdin, yield parsed JSONL stdout lines.

    stdout is read on a background thread so this can poll with a timeout
    and yield {"type": "cli_heartbeat"} during long silent gaps — a plain
    `for line in proc.stdout` blocks indefinitely and can't interleave
    anything while waiting on the next line.
    """
    # This server's own process always has ANTHROPIC_API_KEY set (required
    # for the raw-API ClaudeClient path — see ClaudeClient.__init__), and
    # subprocess.Popen inherits the full parent environment by default.
    # Left alone, `claude` sees that key and prefers it over the logged-in
    # subscription session ("claude.ai connectors are disabled because
    # ANTHROPIC_API_KEY ... takes precedence over your claude.ai login"),
    # silently billing every claude-code/* request to the metered API
    # instead of spending subscription usage — defeating the entire point
    # of this backend. Strip it for the child only.
    child_env = dict(os.environ)
    child_env.pop("ANTHROPIC_API_KEY", None)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        encoding="utf-8",
        cwd=working_directory,
        env=child_env,
        # Own process group on POSIX so _kill_cli_process_tree can take the
        # CLI's MCP servers and tool subprocesses down with it.
        start_new_session=sys.platform != "win32",
    )
    # Drained continuously, never only at exit: a CLI that writes more to
    # stderr than the OS pipe buffer holds would otherwise block on that write
    # and look exactly like a hang.
    stderr_chunks: list[str] = []

    def _read_stderr() -> None:
        assert proc.stderr is not None
        total = 0
        for chunk in proc.stderr:
            if total < _CLI_STDERR_KEEP_CHARS:
                stderr_chunks.append(chunk)
                total += len(chunk)

    stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
    stderr_thread.start()
    completed = False
    line_queue: cli_approvals.LineQueue = queue.Queue()
    pending = cli_approvals.PendingApprovals(line_queue)
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def send(frame: dict) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(frame) + "\n")
            proc.stdin.flush()

        def _write_stdin() -> None:
            # Runs on its own thread so a large prompt (a long transcript
            # with embedded base64 image/video tool results can reach
            # multiple MB) can't block on a full OS pipe buffer before the
            # heartbeat loop below even starts — mirrors the standard
            # Popen.communicate() pattern for avoiding subprocess deadlock
            # between writer and reader. BrokenPipeError is expected if the
            # child exits before consuming all of stdin; the reader
            # thread's sentinel + proc.wait() below already surface that.
            assert proc.stdin is not None
            try:
                if interactive:
                    send(interactive.start())
                else:
                    proc.stdin.write(prompt)
            except (BrokenPipeError, OSError):
                pass
            finally:
                if not interactive:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

        threading.Thread(target=_write_stdin, daemon=True).start()
        event_offset = 0

        def read_media_events() -> list[dict[str, Any]]:
            nonlocal event_offset
            if not media_event_path:
                return []
            try:
                with open(media_event_path, encoding="utf-8") as event_file:
                    event_file.seek(event_offset)
                    events: list[dict[str, Any]] = []
                    while row := event_file.readline():
                        if row.strip():
                            events.append(json.loads(row))
                    event_offset = event_file.tell()
                    return events
            except (OSError, json.JSONDecodeError):
                return []

        def _read_stdout() -> None:
            # mypy can't carry the `proc.stdout is not None` assert above
            # into this closure (proc.stdout is typed as Optional on the
            # Popen object itself, not narrowed per-closure).
            assert proc.stdout is not None
            try:
                for raw_line in proc.stdout:
                    line_queue.put(raw_line)
            finally:
                line_queue.put(None)  # sentinel: stdout closed (process exiting)

        reader_thread = threading.Thread(target=_read_stdout, daemon=True)
        reader_thread.start()

        while True:
            try:
                raw_line = line_queue.get(
                    timeout=1 if pending.requests else _CLI_HEARTBEAT_INTERVAL_SECS,
                )
            except queue.Empty:
                yield from read_media_events()
                yield {"type": "cli_heartbeat"}
                continue

            if raw_line is None:
                break

            yield from read_media_events()
            before = len(pending.requests)
            if isinstance(raw_line, tuple):
                pending.answer(*raw_line)
            else:
                if not raw_line.strip():
                    continue
                try:
                    line = json.loads(raw_line)
                except json.JSONDecodeError:
                    print(f"[warn] Non-JSON line from {cmd[0]}: {raw_line[:200]}")
                    continue
                if interactive:
                    yield from interactive.receive(line, send, pending.ask)
                    if interactive.finished:
                        yield from read_media_events()
                        return
                else:
                    yield line
            if len(pending.requests) != before:
                yield {
                    "type": "cli_approvals",
                    "requests": [
                        {
                            **request,
                            "agent": "Claude Code" if cmd[0] == "claude" else "Codex",
                        }
                        for request in pending.requests.values()
                    ],
                }
        yield from read_media_events()
        completed = True
    finally:
        pending.close()
        # Not completed means the consumer closed this generator: the user
        # pressed Stop or the client connection dropped. The CLI must die
        # with the turn; merely waiting on it (the old behaviour) left it
        # running in the background, still holding this thread, possibly for
        # ever if one of its tools had hung. A completed run closed stdout,
        # so it is exiting; the grace period only covers MCP shutdown.
        returncode: int | None = None
        if completed:
            try:
                returncode = proc.wait(timeout=_CLI_EXIT_GRACE_SECS)
            except subprocess.TimeoutExpired:
                pass
        if returncode is None:
            _kill_cli_process_tree(proc)
            try:
                returncode = proc.wait(timeout=_CLI_EXIT_GRACE_SECS)
            except subprocess.TimeoutExpired:
                returncode = -1
        stderr_thread.join(timeout=1)
        stderr_output = "".join(stderr_chunks)
        if returncode != 0 and completed:
            msg = f"[warn] {cmd[0]} exited {returncode}: {stderr_output[:2000]}"
            if interactive:
                raise RuntimeError(msg)
            try:
                print(msg)
            except UnicodeEncodeError:
                # Windows consoles are often cp1252 — the CLI's own stderr
                # (e.g. claude's "⚠" advisory text) can contain characters
                # that can't encode there. Losing the warning entirely is
                # worse than a lossy fallback when diagnosing a failure.
                print(msg.encode("ascii", errors="replace").decode("ascii"))


# The alpaca-media, -surface and -artifact MCP servers write their own
# completed-call records to the ALPACA_CLI_MEDIA_EVENTS side channel (see
# cli_media_mcp_server._record_event and friends), because their results
# carry sentinels Alpaca has to render specially. Forwarding the CLI's view
# of those same calls as well would render every one of them twice.
# alpaca-pack-tasks writes no such record, so its calls are forwarded like
# any other MCP server's; hiding them hid every child-task start.
_SELF_REPORTING_MCP_SERVERS = frozenset(
    ("alpaca-media", "alpaca-surface", "alpaca-artifact"),
)


def _mcp_server_reports_itself(server: str) -> bool:
    return server in _SELF_REPORTING_MCP_SERVERS


# Every fold here is persisted into the conversation and replayed on each
# later turn, so an unbounded `Read` of a large file would be paid for
# repeatedly. core.tool_output_gate does this job for tools Alpaca executes
# itself; these results never pass through it (the CLI ran them), so they
# are bounded at the source instead.
_CLI_TOOL_RESULT_MAX_CHARS = 16000
_CLI_TOOL_ARG_MAX_CHARS = 4000


def _truncate_for_fold(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n\n[...truncated {len(text) - limit} more characters]"


def _cli_message_blocks(line: dict[str, Any]) -> list[dict[str, Any]]:
    content = line.get("message", {}).get("content")
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def _bound_cli_tool_arguments(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return {"value": _truncate_for_fold(str(arguments), _CLI_TOOL_ARG_MAX_CHARS)}
    return {
        key: (
            _truncate_for_fold(value, _CLI_TOOL_ARG_MAX_CHARS)
            if isinstance(value, str)
            else value
        )
        for key, value in arguments.items()
    }


def _cli_tool_result_text(block: dict[str, Any]) -> str:
    """Flatten one CLI tool_result block into fold-displayable text."""
    content = block.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item))
            elif item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif item.get("type") == "image":
                # Dropped rather than inlined: this is raw base64 in the
                # CLI's own context, not one of Alpaca's image sentinels,
                # so it can't be rendered here — it would only bloat every
                # future replay of this conversation.
                parts.append("[image result omitted]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        text = "\n".join(part for part in parts if part)
    elif content is None:
        text = ""
    else:
        text = str(content)
    if block.get("is_error"):
        text = f"[tool error]\n{text}" if text else "[tool error]"
    # chat_tab_processor's cli_tool_event handler drops an event with an
    # empty result, and a silently missing fold is worse than an empty one.
    return _truncate_for_fold(text, _CLI_TOOL_RESULT_MAX_CHARS) or "(no output)"


def _record_cli_tool_uses(
    line: dict[str, Any],
    pending: dict[str, tuple[str, Any]],
) -> None:
    """Remember tool_use blocks so their results can be paired up later."""
    for block in _cli_message_blocks(line):
        if block.get("type") != "tool_use":
            continue
        name = str(block.get("name") or "tool")
        tool_id = str(block.get("id") or "")
        server = name[len("mcp__") :].partition("__")[0]
        if not tool_id or (
            name.startswith("mcp__") and _mcp_server_reports_itself(server)
        ):
            continue
        pending[tool_id] = (name, block.get("input") or {})


def _drain_cli_tool_results(
    line: dict[str, Any],
    pending: dict[str, tuple[str, Any]],
) -> Generator[dict[str, Any], None, None]:
    """Emit a completed-call event per tool_result, for Alpaca to fold.

    Paired at *result* time rather than at tool_use time because
    chat_tab_processor's cli_tool_event handler injects the call and result
    folds together from one event. The call's own text has already streamed
    by then, so the pair still lands in the right place in the answer.
    """
    for block in _cli_message_blocks(line):
        if block.get("type") != "tool_result":
            continue
        entry = pending.pop(str(block.get("tool_use_id") or ""), None)
        if entry is None:
            continue  # unknown id, or a deliberately hidden alpaca-* call
        name, arguments = entry
        yield {
            "type": "alpaca_tool_event",
            "id": str(block.get("tool_use_id")),
            "name": name,
            "arguments": _bound_cli_tool_arguments(arguments),
            "result": _cli_tool_result_text(block),
        }


_CLI_ACTIVITY_DETAIL_MAX_CHARS = 160
# Tried in order for the one input field that says what a tool call is doing,
# e.g. Bash's command or Read's file_path. Anything else falls back to the
# first short string argument.
_CLI_ACTIVITY_DETAIL_KEYS = (
    "command",
    "description",
    "file_path",
    "path",
    "pattern",
    "query",
    "url",
    "prompt",
)


def _cli_activity(
    agent: str,
    state: str,
    tool: str = "",
    detail: Any = "",
) -> dict[str, Any]:
    """A transient "what the CLI is doing now" event for the live UI.

    Never persisted: it only drives the in-flight activity indicator, so the
    transcript stays exactly what it was without it. ``state`` is one of
    starting, thinking, writing, or tool.
    """
    text = " ".join(str(detail or "").split())
    if len(text) > _CLI_ACTIVITY_DETAIL_MAX_CHARS:
        text = text[: _CLI_ACTIVITY_DETAIL_MAX_CHARS - 1] + "…"
    return {
        "type": "cli_activity",
        "agent": agent,
        "state": state,
        "tool": tool,
        "detail": text,
    }


def _cli_tool_detail(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return str(arguments or "")
    for key in _CLI_ACTIVITY_DETAIL_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for value in arguments.values():
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _cli_tool_display_name(name: str) -> str:
    """``mcp__server__tool`` → ``server · tool``; built-in names unchanged."""
    if name.startswith("mcp__"):
        server, _, tool = name[len("mcp__") :].partition("__")
        return f"{server} · {tool}" if tool else server
    return name


def _codex_item_activity(item: dict[str, Any]) -> dict[str, Any] | None:
    """Map a started codex ``--json`` item to an activity event."""
    item_type = item.get("type")
    if item_type == "reasoning":
        return _cli_activity("Codex", "thinking")
    if item_type in ("agent_message", "assistant_message"):
        return _cli_activity("Codex", "writing")
    if item_type == "command_execution":
        return _cli_activity(
            "Codex",
            "tool",
            "shell",
            _unwrap_codex_shell(str(item.get("command") or "")),
        )
    if item_type == "mcp_tool_call":
        server = str(item.get("server") or "")
        tool = str(item.get("tool") or item.get("name") or "tool")
        return _cli_activity(
            "Codex",
            "tool",
            f"{server} · {tool}" if server else tool,
            _cli_tool_detail(item.get("arguments")),
        )
    if item_type == "file_change":
        changes = item.get("changes")
        paths = (
            [str(c.get("path")) for c in changes if isinstance(c, dict)]
            if isinstance(changes, list)
            else []
        )
        return _cli_activity("Codex", "tool", "edit files", ", ".join(paths))
    if item_type == "web_search":
        return _cli_activity("Codex", "tool", "web search", item.get("query"))
    if item_type == "todo_list":
        return _cli_activity("Codex", "tool", "update plan")
    return None


def _unwrap_codex_shell(command: str) -> str:
    """``/bin/bash -lc 'wc -l notes.txt'`` → ``wc -l notes.txt``."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if (
        len(parts) == 3
        and os.path.basename(parts[0]) in ("bash", "sh", "zsh")
        and parts[1] in ("-c", "-lc")
    ):
        return parts[2]
    return command


def _codex_item_tool_event(
    item: dict[str, Any],
    thread_id: str,
) -> dict[str, Any] | None:
    """Turn a completed codex ``--json`` tool item into a completed-call event.

    The same event ClaudeCodeCLIClient emits from _drain_cli_tool_results, so
    Codex's tool calls become ordinary persisted call/result folds instead of
    living only in the transient activity pill. Codex numbers items per run
    (item_0, item_1, ...), so the id is prefixed with the run's thread id to
    stay unique across the turns of one conversation.
    """
    item_type = item.get("type")
    failed = item.get("status") == "failed"
    if item_type == "command_execution":
        name = "shell"
        arguments: dict[str, Any] = {
            "command": _unwrap_codex_shell(str(item.get("command") or "")),
        }
        text = str(item.get("aggregated_output") or "")
        exit_code = item.get("exit_code")
        if exit_code not in (None, 0):
            text = f"[exit code {exit_code}]\n{text}"
        result = _cli_tool_result_text({"content": text, "is_error": failed})
    elif item_type == "mcp_tool_call":
        server = str(item.get("server") or "")
        if _mcp_server_reports_itself(server):
            return None
        name = f"mcp__{server}__{item.get('tool') or item.get('name') or 'tool'}"
        arguments = item.get("arguments") or {}
        error = item.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else error
            block = {"content": str(message or error), "is_error": True}
        else:
            outcome = item.get("result")
            block = {
                "content": (
                    outcome.get("content") if isinstance(outcome, dict) else outcome
                ),
                "is_error": failed,
            }
        result = _cli_tool_result_text(block)
    elif item_type == "file_change":
        changes = [c for c in item.get("changes") or [] if isinstance(c, dict)]
        name = "edit_files"
        arguments = {"path": ", ".join(str(c.get("path")) for c in changes)}
        result = _cli_tool_result_text(
            {
                "content": "\n".join(
                    f"{c.get('kind') or 'change'} {c.get('path')}" for c in changes
                ),
                "is_error": failed,
            },
        )
    elif item_type == "web_search":
        name = "web_search"
        arguments = {"query": str(item.get("query") or "")}
        rest = {k: v for k, v in item.items() if k not in ("id", "type", "query")}
        result = _cli_tool_result_text(
            {"content": json.dumps(rest, ensure_ascii=False) if rest else ""},
        )
    else:
        return None
    return {
        "type": "alpaca_tool_event",
        "id": f"{thread_id}-{item.get('id')}" if thread_id else str(item.get("id")),
        "name": name,
        "arguments": _bound_cli_tool_arguments(arguments),
        "result": result,
    }


class ClaudeCodeCLIClient:
    """Routes chat turns through the locally-installed `claude` CLI in
    headless mode, spending the logged-in Claude Code subscription's
    usage instead of a metered ANTHROPIC_API_KEY.

    Tool calls are NOT executed by this app for these models. `claude -p`
    receives the app's MCP config and runs its own agent loop. What the CLI
    ran is still mirrored into the transcript as ordinary call/result folds
    (see _drain_cli_tool_results) — reporting, not dispatch: these arrive on
    the completed-call side channel that chat_tab_processor renders without
    ever handing to Alpaca's own tool executor, so there is no double
    execution. Only the self-reporting alpaca MCP servers (media, surface,
    artifact) are skipped there, since they already publish their own richer
    events on that same channel.

    Manual runs answer permission prompts over the stream-json control channel.
    --setting-sources "" and --strict-mcp-config keep it isolated
    from whatever personal Claude Code config exists on this machine
    (skills, memory, other MCP servers), so the app's behavior doesn't
    depend on who's logged into `claude` on the host running this server.
    """

    def stream_complete(
        self,
        messages: list[dict[str, Any]] = [],
        model: str = "sonnet",
        max_tokens: int = 8192,
        temperature: float = 0.7,
        system: str | list[dict[str, Any]] | None = None,
        tools: list[dict] | None = None,
        tool_choice: dict | None = None,
        conversation_id: int | str | None = None,
        working_directory: str | None = None,
        surface_socket: str | None = None,
        pack_control: str | None = None,
        auto_approve: bool = True,
    ) -> Generator[dict[str, Any], None, None]:
        alias = model.split("/", 1)[1] if "/" in model else model

        system_text = SYSTEM_PROMPT
        if isinstance(system, list):
            system_text = "\n\n".join(
                b.get("text", "") for b in system if isinstance(b, dict)
            )
        elif isinstance(system, str):
            system_text = system

        prompt, image_temp_dir, image_paths = _prepare_cli_images(messages)
        event_fd, media_event_path = tempfile.mkstemp(
            prefix="alpaca_cli_media_",
            suffix=".jsonl",
        )
        os.close(event_fd)

        cmd = [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--verbose",
            "--model",
            alias,
            "--append-system-prompt",
            system_text,
            "--setting-sources",
            "",
            "--no-session-persistence",
            "--strict-mcp-config",
        ]
        mcp_config_path = _build_claude_mcp_config_file(
            media_event_path,
            working_directory,
            surface_socket,
            pack_control,
        )
        cmd += ["--mcp-config", mcp_config_path]
        if auto_approve:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd += [
                "--input-format",
                "stream-json",
                "--permission-prompt-tool",
                "stdio",
            ]

        if image_paths:
            prompt += (
                "\n\nThe attached image paths above are user-provided inputs. "
                "Inspect them with your image-reading capability before answering."
            )

        text_block_indices: set[int] = set()
        forwarded_message_text = False
        current_message_has_text = False
        pending_cli_tools: dict[str, tuple[str, Any]] = {}

        try:
            # Before the subprocess exists: the CLI's own startup (MCP
            # servers, auth) can take seconds with nothing else to show.
            yield _cli_activity("Claude Code", "starting")
            for line in _run_cli_jsonl(
                cmd,
                prompt,
                working_directory,
                media_event_path=media_event_path,
                interactive=(
                    None if auto_approve else cli_approvals.ClaudeApprovals(prompt)
                ),
            ):
                line_type = line.get("type")

                if line_type == "alpaca_tool_event":
                    yield line
                    continue

                if line_type in ("cli_heartbeat", "cli_approvals"):
                    yield line
                    continue

                # The complete assistant/user records, not the partial
                # stream_events below: only these carry a tool_use block's
                # finished input and its matching tool_result. Text is
                # ignored here because --include-partial-messages already
                # streamed it token by token.
                if line_type == "assistant":
                    _record_cli_tool_uses(line, pending_cli_tools)
                    tool_uses = [
                        block
                        for block in _cli_message_blocks(line)
                        if block.get("type") == "tool_use"
                    ]
                    if tool_uses:
                        # The input is only whole here, so this is where the
                        # indicator learns *what* the tool is running.
                        block = tool_uses[-1]
                        yield _cli_activity(
                            "Claude Code",
                            "tool",
                            _cli_tool_display_name(str(block.get("name") or "tool")),
                            _cli_tool_detail(block.get("input")),
                        )
                    continue

                if line_type == "user":
                    yield from _drain_cli_tool_results(line, pending_cli_tools)
                    if any(
                        block.get("type") == "tool_result"
                        for block in _cli_message_blocks(line)
                    ):
                        # The tool returned; the model is now reading it.
                        yield _cli_activity("Claude Code", "thinking")
                    continue

                if line_type == "result":
                    cli_usage = _extract_claude_cli_usage(line)
                    if cli_usage is not None:
                        yield {"type": "cli_usage", "usage": cli_usage}
                    if line.get("is_error"):
                        yield {
                            "type": "content_block_delta",
                            "delta": {
                                "text": f"\n\n[claude CLI error: {line.get('result') or line.get('subtype')}]\n",
                            },
                        }
                    continue

                if line_type != "stream_event":
                    continue

                event = line.get("event", {})
                event_type = event.get("type")
                index = event.get("index")

                if event_type == "message_start":
                    current_message_has_text = False
                    yield event
                    yield _cli_activity("Claude Code", "thinking")
                elif event_type == "content_block_start":
                    block = event.get("content_block", {})
                    block_type = block.get("type")
                    if block_type == "text":
                        text_block_indices.add(index)
                        yield event
                        yield _cli_activity("Claude Code", "writing")
                    elif block_type == "thinking":
                        yield _cli_activity("Claude Code", "thinking")
                    elif block_type == "tool_use":
                        yield _cli_activity(
                            "Claude Code",
                            "tool",
                            _cli_tool_display_name(str(block.get("name") or "tool")),
                        )
                    # tool_use blocks: recorded as NOT text, so their
                    # partial_json deltas are dropped rather than streamed
                    # into the answer as garbage. The call itself is not
                    # lost — it is reported from the complete assistant/user
                    # records above, where the input is whole.
                elif event_type == "content_block_delta":
                    if index in text_block_indices and "text" in event.get(
                        "delta",
                        {},
                    ):
                        if event["delta"]["text"] and not current_message_has_text:
                            if forwarded_message_text:
                                yield {
                                    "type": "content_block_delta",
                                    "delta": {"text": "\n\n"},
                                }
                            current_message_has_text = True
                            forwarded_message_text = True
                        yield event
                elif event_type == "content_block_stop":
                    if index in text_block_indices:
                        yield event
                    text_block_indices.discard(index)
                elif event_type in ("message_delta", "message_stop"):
                    yield event
        finally:
            if mcp_config_path:
                try:
                    os.remove(mcp_config_path)
                except OSError:
                    pass
            try:
                os.remove(media_event_path)
            except OSError:
                pass
            if image_temp_dir:
                shutil.rmtree(image_temp_dir, ignore_errors=True)


def _extract_claude_cli_usage(line: dict[str, Any]) -> dict[str, int] | None:
    """Normalize the final Claude Code result's whole-query token usage.

    ``modelUsage`` includes subagents and auxiliary calls, unlike ``usage``,
    which only covers the main agent loop. Claude cache read/write counts are
    additional to ``inputTokens`` and therefore belong in the input total.
    """
    model_usage = line.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        input_tokens = 0
        cached_tokens = 0
        output_tokens = 0
        for usage in model_usage.values():
            if not isinstance(usage, dict):
                continue
            cache_read = int(usage.get("cacheReadInputTokens") or 0)
            cache_creation = int(usage.get("cacheCreationInputTokens") or 0)
            input_tokens += (
                int(usage.get("inputTokens") or 0) + cache_read + cache_creation
            )
            cached_tokens += cache_read + cache_creation
            output_tokens += int(usage.get("outputTokens") or 0)
    else:
        usage = line.get("usage")
        if not isinstance(usage, dict):
            return None
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        input_tokens = int(usage.get("input_tokens") or 0) + cache_read + cache_creation
        cached_tokens = cache_read + cache_creation
        output_tokens = int(usage.get("output_tokens") or 0)

    if input_tokens == 0 and output_tokens == 0:
        return None
    return {
        "input_token_count": input_tokens,
        "cached_input_token_count": cached_tokens,
        "output_token_count": output_tokens,
    }


class CodexCLIClient:
    """Routes chat turns through the locally-installed `codex` CLI in
    headless mode (`codex exec --json`), spending ChatGPT subscription
    usage instead of a metered API key.

    Verified against a real codex-cli 0.147.0 binary: plain text turns,
    and a real shell-tool round trip (item.completed/command_execution
    items get filtered out by _extract_codex_text; only
    item.completed/agent_message text surfaces), both confirmed by
    actually running the subprocess and inspecting the JSONL output —
    not just read off docs. --ask-for-approval doesn't exist on this
    version's `codex exec` (would have hard-failed every call) and
    --sandbox conflicts with --approve-for-me; both caught by running it.

    Codex has no per-invocation --mcp-config file flag, so this translates
    alpaca-assist's MCP config (plus the built-in media bridge) into repeated
    `-c mcp_servers.<name>...` overrides for each run.

    Same rationale as ClaudeCodeCLIClient for tool calls: codex executes
    them in its own agent loop, and each completed shell command, MCP call,
    file change, and web search is only reported back as call/result folds
    (see _codex_item_tool_event), never dispatched to this app's executor.
    """

    def stream_complete(
        self,
        messages: list[dict[str, Any]] = [],
        model: str = "gpt-5.6-sol",
        max_tokens: int = 8192,
        temperature: float = 0.7,
        system: str | list[dict[str, Any]] | None = None,
        tools: list[dict] | None = None,
        tool_choice: dict | None = None,
        conversation_id: int | str | None = None,
        working_directory: str | None = None,
        surface_socket: str | None = None,
        pack_control: str | None = None,
        auto_approve: bool = True,
    ) -> Generator[dict[str, Any], None, None]:
        alias = model.split("/", 1)[1] if "/" in model else model
        prompt, image_temp_dir, image_paths = _prepare_cli_images(messages)
        event_fd, media_event_path = tempfile.mkstemp(
            prefix="alpaca_cli_media_",
            suffix=".jsonl",
        )
        os.close(event_fd)

        system_text = SYSTEM_PROMPT
        if isinstance(system, list):
            system_text = "\n\n".join(
                block.get("text", "") for block in system if isinstance(block, dict)
            )
        elif isinstance(system, str):
            system_text = system

        interactive = None
        if auto_approve:
            cmd = [
                "codex",
                "exec",
                "--json",
                "--approve-for-me",
                "--skip-git-repo-check",
                "-m",
                alias,
            ]
            for image_path in image_paths:
                cmd.extend(("--image", image_path))
        else:
            # exec cannot return a permission request. app-server can, including
            # MCP elicitations, which are outside the shell sandbox.
            cmd = [
                "codex",
                "app-server",
                "--enable",
                "tool_call_mcp_elicitation",
                "-c",
                "mcp_servers={}",
            ]
            interactive = CodexApprovals(alias, prompt, image_paths, working_directory)
        cmd += ["-c", f"developer_instructions={json.dumps(system_text)}"]
        cmd.extend(
            _codex_mcp_overrides(
                media_event_path,
                working_directory,
                surface_socket,
                pack_control,
                auto_approve=auto_approve,
            ),
        )

        yielded_start = False
        forwarded_agent_message = False
        thread_id = ""
        try:
            yield _cli_activity("Codex", "starting")
            for line in _run_cli_jsonl(
                cmd,
                prompt,
                working_directory,
                media_event_path=media_event_path,
                interactive=interactive,
            ):
                if line.get("type") in ("cli_heartbeat", "cli_approvals"):
                    yield line
                    continue

                if not yielded_start:
                    yield {"type": "message_start", "message": {"usage": {}}}
                    yielded_start = True

                if line.get("type") == "alpaca_tool_event":
                    yield line
                    continue

                item = line.get("item")
                if line.get("type") == "thread.started":
                    thread_id = str(line.get("thread_id") or "")
                elif line.get("type") == "turn.started":
                    yield _cli_activity("Codex", "thinking")
                elif line.get("type") == "item.started" and isinstance(item, dict):
                    activity = _codex_item_activity(item)
                    if activity is not None:
                        yield activity
                elif (
                    line.get("type") == "item.completed"
                    and isinstance(item, dict)
                    and item.get("type") not in ("agent_message", "assistant_message")
                ):
                    tool_event = _codex_item_tool_event(item, thread_id)
                    if tool_event is not None:
                        yield tool_event
                    # A tool or reasoning step ended; codex is deciding what
                    # to do next until the next item starts.
                    yield _cli_activity("Codex", "thinking")

                if line.get("type") == "turn.completed":
                    cli_usage = _extract_codex_cli_usage(line)
                    if cli_usage is not None:
                        yield {"type": "cli_usage", "usage": cli_usage}

                text = _extract_codex_text(line)
                if text:
                    if forwarded_agent_message:
                        yield {
                            "type": "content_block_delta",
                            "delta": {"text": "\n\n"},
                        }
                    yield {"type": "content_block_delta", "delta": {"text": text}}
                    forwarded_agent_message = True

                if line.get("type") == "error":
                    err = line.get("message") or line.get("error") or str(line)
                    yield {
                        "type": "content_block_delta",
                        "delta": {"text": f"\n\n[codex CLI error: {err}]\n"},
                    }

            yield {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
            yield {"type": "message_stop"}
        finally:
            try:
                os.remove(media_event_path)
            except OSError:
                pass
            if image_temp_dir:
                shutil.rmtree(image_temp_dir, ignore_errors=True)


def _extract_codex_text(line: dict[str, Any]) -> str | None:
    """Best-effort extraction of assistant text from a codex --json event.

    UNVERIFIED shape — see CodexCLIClient docstring.
    """
    item = line.get("item")
    if isinstance(item, dict) and item.get("type") in (
        "agent_message",
        "assistant_message",
    ):
        return item.get("text") or item.get("content") or item.get("message")
    return None


def _extract_codex_cli_usage(line: dict[str, Any]) -> dict[str, int] | None:
    """Normalize exact per-turn usage from ``codex exec --json``.

    Codex's input/output totals already include their cache and reasoning
    subsets, so those detail fields must not be added to the totals.
    """
    usage = line.get("usage")
    if not isinstance(usage, dict):
        return None
    return {
        "input_token_count": int(usage.get("input_tokens") or 0),
        "cached_input_token_count": int(usage.get("cached_input_tokens") or 0)
        + int(usage.get("cache_write_input_tokens") or 0),
        "output_token_count": int(usage.get("output_tokens") or 0),
    }


# Model IDs served by the local Anthropic-compatible endpoint at 192.168.0.125:11434.
LOCAL_MODELS: frozenset[str] = frozenset(["qwen3.6:27b", "qwen3.6:35b"])

# Module-level client instances — set in __main__ before the server starts.
anthropic_client: "ClaudeClient | None" = None
fireworks_client: "FireworksClient | None" = None
claude_code_cli_client: "ClaudeCodeCLIClient | None" = None
codex_cli_client: "CodexCLIClient | None" = None
local_client: "ClaudeClient | None" = None


def get_client_for_model(
    model_id: str,
) -> "ClaudeClient | FireworksClient | ClaudeCodeCLIClient | CodexCLIClient":
    """Return the appropriate backend client for the given model ID."""
    if model_id in LOCAL_MODELS:
        if local_client is None:
            raise RuntimeError(
                "Local model requested but local client is not initialized.",
            )
        return local_client
    if model_id.startswith("accounts/fireworks/"):
        if fireworks_client is None:
            raise RuntimeError(
                "Fireworks model requested but FIREWORKS_API_KEY is not set.",
            )
        return fireworks_client
    if model_id.startswith("claude-code/"):
        if claude_code_cli_client is None:
            raise RuntimeError(
                "claude-code model requested but the `claude` CLI was not found on PATH.",
            )
        return claude_code_cli_client
    if model_id.startswith("codex/"):
        if codex_cli_client is None:
            raise RuntimeError(
                "codex model requested but the `codex` CLI was not found on PATH.",
            )
        return codex_cli_client
    if anthropic_client is None:
        raise RuntimeError(
            "Anthropic model requested but ANTHROPIC_API_KEY is not set.",
        )
    return anthropic_client


def run_server(port: int = 11434) -> None:
    """Run the HTTP server."""
    server_address: tuple[str, int] = ("", port)
    httpd: ThreadingHTTPServer = ThreadingHTTPServer(
        server_address,
        OllamaRequestHandler,
    )
    print(f"Ollama emulator server running on port {port}")
    print(f"Routing requests to Claude via Anthropic API")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        # Also runs when serve_forever() raises anything else, so the listening
        # socket is released rather than lingering until the process dies.
        httpd.server_close()


if __name__ == "__main__":
    import shutil

    anthropic_client = ClaudeClient()

    try:
        fireworks_client = FireworksClient()
        print("Fireworks client initialized (kimi-k2p5 available)")
    except ValueError as e:
        print(f"Warning: {e} — kimi-k2p5 will not be available")

    if shutil.which("claude"):
        claude_code_cli_client = ClaudeCodeCLIClient()
        print("claude CLI found on PATH — claude-code/* models available")
    else:
        print(
            "Warning: `claude` not found on PATH — claude-code/* models will not be available",
        )

    if shutil.which("codex"):
        codex_cli_client = CodexCLIClient()
        print("codex CLI found on PATH — codex/* models available (UNVERIFIED backend)")
    else:
        print(
            "Warning: `codex` not found on PATH — codex/* models will not be available",
        )

    local_client = ClaudeClient(
        api_key="local",
        base_url="http://192.168.0.125:11434/v1",
    )
    print("Local client initialized (qwen3.6:27b available via 192.168.0.125:11434)")

    run_server()

"""One detached Ollama-compatible proxy per Pack worker account."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any

import requests

from utils import normalize_api_url

ROOT = Path(__file__).resolve().parents[1]
LOCAL_APIS = ("http://localhost:11434", "http://127.0.0.1:11434")
START_TIMEOUT = 6.0


def _refused(error: BaseException) -> bool:
    # requests wraps urllib3's failed connect. A reset or timeout may mean
    # the server already accepted the turn, so never replay those requests.
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ConnectionRefusedError):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def _ready(api: str) -> bool:
    try:
        with requests.get(f"{api}/api/tags", timeout=1, allow_redirects=False) as r:
            if r.status_code == 200 and isinstance(r.json().get("models"), list):
                return True
    except requests.ConnectionError as exc:
        if _refused(exc):
            return False
    except (requests.RequestException, ValueError, AttributeError):
        pass
    raise RuntimeError(
        f"Pack proxy: {api}/api/tags did not return a model list. "
        "Check the service already using port 11434 on the worker.",
    )


def ensure_proxy(api_url: str) -> None:
    """Only a refused connection to the default local API permits a launch."""
    import fcntl

    api = normalize_api_url(api_url)
    if api not in LOCAL_APIS or _ready(api):
        return

    folder = Path.home() / ".alpaca_pack"
    folder.mkdir(mode=0o700, exist_ok=True)
    log = folder / "proxy.log"
    deadline = time.monotonic() + START_TIMEOUT
    with (folder / "proxy.lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"Pack proxy startup busy; check {log}",
                    ) from None
                time.sleep(0.1)
        if _ready(api):
            return

        try:
            from dotenv import dotenv_values
        except ImportError as exc:
            raise RuntimeError(
                "Pack proxy: install requirements.txt in the worker's .venv-sys (missing python-dotenv).",
            ) from exc

        env = os.environ.copy()
        env.update(
            {k: v for k, v in dotenv_values(ROOT / ".env").items() if v is not None},
        )
        # A daemon may be bound to one project. The shared proxy must use
        # each request's workspace, never the launching tab's fallback.
        env.pop("ALPACA_WORKSPACE", None)
        if not env.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(
                f"Pack proxy: set ANTHROPIC_API_KEY in {ROOT / '.env'} on the worker.",
            )

        # The SSH bridge and daemon already run under the worker's venv.
        with os.fdopen(
            os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600),
            "ab",
        ) as output:
            child = subprocess.Popen(
                [sys.executable, "-u", "anthropic_ollama_server.py", "--loopback"],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        try:
            while child.poll() is None:
                if _ready(api):
                    # Reap a later crash even when the parent is a long-lived daemon.
                    threading.Thread(target=child.wait, daemon=True).start()
                    return
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Pack proxy startup timed out; check {log}")
                time.sleep(0.1)
            raise RuntimeError(
                f"Pack proxy exited with status {child.returncode}; check worker dependencies and {log}",
            )
        except Exception:
            if child.poll() is None:
                child.kill()
                child.wait()
            raise


def worker_request(
    request: Callable[..., requests.Response],
    api: str,
    path: str,
    *,
    stop: threading.Event | None = None,
    **kwargs: Any,
) -> requests.Response:
    if api not in LOCAL_APIS:
        return request(api + path, **kwargs)
    retried = False
    while True:
        try:
            return request(api + path, allow_redirects=False, **kwargs)
        except requests.ConnectionError as exc:
            if not _refused(exc):
                raise
            if retried:
                raise RuntimeError(
                    "Pack proxy refused the connection after restart; check ~/.alpaca_pack/proxy.log on the worker.",
                ) from exc
        ensure_proxy(api)
        if stop is not None and stop.is_set():
            raise CancelledError
        retried = True

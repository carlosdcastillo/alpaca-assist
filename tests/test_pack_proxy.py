"""Exercise real connection refusals and detached launches on a disposable port."""

import json
import socket
import subprocess
import threading
from concurrent.futures import CancelledError
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
import requests

pytest.importorskip("fcntl")

import pack_bridge
from core import pack_proxy
from core.chat_tab_streaming import StreamingHandler


@pytest.fixture
def worker(tmp_path, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    api = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(pack_proxy, "ROOT", tmp_path)
    monkeypatch.setattr(pack_proxy, "LOCAL_APIS", (api,))
    (tmp_path / ".env").write_text(f"ANTHROPIC_API_KEY=fixture\nPORT={port}\n")
    (tmp_path / "anthropic_ollama_server.py").write_text(
        """
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
assert os.environ['ANTHROPIC_API_KEY'] == 'fixture'
assert '--loopback' in sys.argv
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"models": []}' if self.path == '/api/tags' else b'wrong')
    def do_POST(self):
        data = self.rfile.read(int(self.headers['Content-Length']))
        with open('messages', 'ab') as f:
            f.write(self.path.encode() + b' ' + data + b'\\n')
        self.send_response(200)
        self.end_headers()
HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
""",
    )
    children = []
    launch = subprocess.Popen

    def track(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", track)
    try:
        yield api, children
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=5)


def test_concurrent_tabs_reuse_proxy_and_recover_interactive_turn(worker, tmp_path):
    api, children = worker
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(pack_proxy.ensure_proxy, [api + "/api/chat"] * 5))
    pack_proxy.ensure_proxy(api)
    assert len(children) == 1
    children[0].kill()
    children[0].wait(timeout=5)

    chat = Mock(is_pack_worker=True, preferences={"api_url": api}, tool_approvals=[])
    chat.stop_streaming_flag = threading.Event()
    processor = Mock()
    handler = StreamingHandler(chat, Mock(), processor)
    handler._auto_approve = False
    payload = {"model": "codex/test", "messages": [{"content": "only once"}]}
    handler._request_stream(payload, 0)
    assert len(children) == 2
    path, body = (tmp_path / "messages").read_text().split(" ", 1)
    assert path == "/api/chat/interactive"
    assert json.loads(body) == payload
    processor.process_stream.call_args.args[0].close()


def test_failed_start_reports_log_and_leaves_no_child(worker, tmp_path):
    api, children = worker
    (tmp_path / "anthropic_ollama_server.py").write_text("raise SystemExit('failed')")
    with pytest.raises(RuntimeError, match="proxy.log"):
        pack_proxy.ensure_proxy(api)
    assert children[0].poll() == 1
    assert "failed" in (tmp_path / ".alpaca_pack/proxy.log").read_text()


def test_bridge_reports_missing_credentials_but_relays_history(
    worker,
    tmp_path,
    monkeypatch,
    capsys,
):
    api, children = worker
    (tmp_path / ".env").unlink()
    session = tmp_path / ".alpaca_pack" / "saved"
    session.mkdir(parents=True)
    (session / "preferences.json").write_text(json.dumps({"api_url": api}))
    monkeypatch.setattr("sys.argv", ["pack_bridge.py", "saved"])
    sock = Mock()
    monkeypatch.setattr(pack_bridge, "_launch_or_attach", lambda *_: sock)
    relay = Mock()
    monkeypatch.setattr(pack_bridge, "_relay", relay)
    pack_bridge.main()
    warning = json.loads(capsys.readouterr().out)
    assert warning["method"] == "on_error"
    assert "ANTHROPIC_API_KEY" in warning["params"]["message"]
    relay.assert_called_once_with(sock)
    assert not children


def test_no_replay_after_disconnect_or_custom_endpoint(worker, monkeypatch):
    api, children = worker
    post = Mock(side_effect=requests.ConnectionError("connection reset"))
    with pytest.raises(requests.ConnectionError):
        pack_proxy.worker_request(post, api, "/api/chat")
    assert post.call_count == 1
    monkeypatch.setattr(pack_proxy, "LOCAL_APIS", ())
    with pytest.raises(requests.ConnectionError):
        pack_proxy.worker_request(requests.post, api, "/api/chat")
    assert not children


def test_second_refusal_stops_after_one_retry(worker, monkeypatch):
    api, _ = worker
    monkeypatch.setattr(pack_proxy, "ensure_proxy", lambda _: None)
    post = Mock(wraps=requests.post)
    with pytest.raises(RuntimeError, match="after restart"):
        pack_proxy.worker_request(post, api, "/api/chat")
    assert post.call_count == 2


def test_stop_during_startup_prevents_replay(worker, monkeypatch):
    api, _ = worker
    stop = threading.Event()
    monkeypatch.setattr(pack_proxy, "ensure_proxy", lambda _: stop.set())
    post = Mock(wraps=requests.post)
    with pytest.raises(CancelledError):
        pack_proxy.worker_request(post, api, "/api/chat", stop=stop)
    assert post.call_count == 1


def test_wrong_service_is_left_alone(worker, monkeypatch):
    api, children = worker
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"unrelated": true}'
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: response)
    with pytest.raises(RuntimeError, match="port 11434"):
        pack_proxy.ensure_proxy(api)
    assert not children


def test_hung_start_is_bounded_and_reaped(worker, tmp_path, monkeypatch):
    api, children = worker
    monkeypatch.setattr(pack_proxy, "START_TIMEOUT", 0.3)
    (tmp_path / "anthropic_ollama_server.py").write_text("import time; time.sleep(30)")
    with pytest.raises(RuntimeError, match="timed out"):
        pack_proxy.ensure_proxy(api)
    assert children[0].poll() is not None

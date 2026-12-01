"""OllamaBackend against a stub server that speaks the parts of Ollama's API it uses."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from s1aip.models import ModelError, OllamaBackend

DIGEST = "46e0c10c039e019119339687c3c1757cc81b9da49709a3b3924863ba87ca666e"


class Stub(BaseHTTPRequestHandler):
    chats: list = []
    chat_reply: dict | None = None
    chat_status = 200

    def log_message(self, *a):
        pass

    def _send(self, status, body):
        data = json.dumps(body).encode() if not isinstance(body, bytes) else body
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/tags":
            self._send(200, {"models": [{"name": "llama3.1:latest", "digest": DIGEST}, {"name": "nodigest:latest"}]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Stub.chats.append(body)
        if Stub.chat_status != 200:
            self._send(Stub.chat_status, {"error": "model failed to load"})
            return
        self._send(200, Stub.chat_reply)


@pytest.fixture
def ollama():
    Stub.chats = []
    Stub.chat_status = 200
    Stub.chat_reply = {
        "model": "llama3.1:latest",
        "message": {"role": "assistant", "content": "Two drones are due."},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 120,
        "eval_count": 6,
        "load_duration": 1_500_000,
    }
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield OllamaBackend(f"http://127.0.0.1:{srv.server_address[1]}", timeout=5)
    srv.shutdown()


def test_describe_reports_digest_and_normalises_tag(ollama):
    info = ollama.describe("llama3.1")
    assert (info.backend, info.name, info.digest) == ("ollama", "llama3.1:latest", DIGEST)
    assert info.endpoint.startswith("http://127.0.0.1:")


def test_describe_refuses_unknown_or_undigested_models(ollama):
    with pytest.raises(ModelError, match="not installed"):
        ollama.describe("mistral")
    with pytest.raises(ModelError, match="no digest"):
        ollama.describe("nodigest")


def test_chat_sends_options_and_reads_counts(ollama):
    msgs = [{"role": "user", "content": "hi"}]
    done = ollama.chat("llama3.1:latest", msgs, {"temperature": 0.0, "seed": 0})
    assert Stub.chats[-1] == {
        "model": "llama3.1:latest",
        "messages": msgs,
        "stream": False,
        "options": {"temperature": 0.0, "seed": 0},
    }
    assert (done.text, done.done_reason, done.prompt_tokens, done.completion_tokens, done.load_ms) == (
        "Two drones are due.",
        "stop",
        120,
        6,
        1.5,
    )


def test_http_error_becomes_model_error(ollama):
    Stub.chat_status = 500
    with pytest.raises(ModelError, match="HTTP 500"):
        ollama.chat("llama3.1:latest", [], {})


def test_reply_without_content_is_an_error(ollama):
    Stub.chat_reply = {"done": True}
    with pytest.raises(ModelError, match="no message content"):
        ollama.chat("llama3.1:latest", [], {})


def test_unreachable_server_is_a_model_error():
    with pytest.raises(ModelError, match="cannot reach"):
        OllamaBackend("http://127.0.0.1:9", timeout=2).list()


def test_tools_are_sent_and_tool_calls_read(ollama):
    Stub.chat_reply = {
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"function": {"name": "get_object", "arguments": {"object_type": "RemotePilot", "key": "P"}}},
                {"function": {"name": "triage_queues", "arguments": "{}"}},
                {"function": {"name": "get_object", "arguments": "not json"}},
            ],
        },
        "done_reason": "stop",
    }
    tools = [{"type": "function", "function": {"name": "get_object", "parameters": {"type": "object"}}}]
    done = ollama.chat("llama3.1:latest", [], {}, tools=tools)
    assert Stub.chats[-1]["tools"] == tools
    assert done.text == "" and done.tool_calls == [
        {"name": "get_object", "arguments": {"object_type": "RemotePilot", "key": "P"}},
        {"name": "triage_queues", "arguments": {}},
        {"name": "get_object", "arguments": {"_unparsed": "not json"}},
    ]


def test_no_tools_key_without_tools(ollama):
    ollama.chat("llama3.1:latest", [], {})
    assert "tools" not in Stub.chats[-1]

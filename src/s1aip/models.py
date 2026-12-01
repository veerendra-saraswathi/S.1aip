"""Model backends behind the gateway.

Each backend says exactly which model answered: its name and a content digest
(for Ollama, the digest of the model's manifest). A trace without that digest
could not tell two builds of 'llama3.1' apart.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol


class ModelError(Exception):
    pass


@dataclass(frozen=True)
class ModelInfo:
    backend: str
    name: str
    digest: str
    endpoint: str = ""


@dataclass
class Completion:
    text: str
    done_reason: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    load_ms: float | None = None
    extra: dict = field(default_factory=dict)


class Backend(Protocol):
    def describe(self, model: str) -> ModelInfo: ...

    def chat(self, model: str, messages: list[dict], options: dict) -> Completion: ...


class FakeBackend:
    """A deterministic backend for tests and offline demos.

    It answers with a fixed reply, or with `reply_fn(messages)` when given, so
    a test can check what the gateway sent without a model.
    """

    def __init__(self, reply: str = "This is the fake model's answer.", reply_fn=None, fail: str | None = None):
        self.reply = reply
        self.reply_fn = reply_fn
        self.fail = fail
        self.calls: list[tuple[str, list[dict], dict]] = []

    def describe(self, model: str) -> ModelInfo:
        return ModelInfo(backend="fake", name=model, digest=hashlib.sha256(f"fake:{model}".encode()).hexdigest())

    def chat(self, model: str, messages: list[dict], options: dict) -> Completion:
        self.calls.append((model, messages, options))
        if self.fail:
            raise ModelError(self.fail)
        text = self.reply_fn(messages) if self.reply_fn else self.reply
        return Completion(text=text, done_reason="stop", prompt_tokens=0, completion_tokens=0)


def _normalise(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


class OllamaBackend:
    """Ollama's HTTP API, standard library only."""

    def __init__(self, url: str = "http://127.0.0.1:11434", timeout: float = 300.0):
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.url + path, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise ModelError(f"ollama {path}: HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ModelError(f"ollama {path}: cannot reach {self.url}: {e}") from e
        except json.JSONDecodeError as e:
            raise ModelError(f"ollama {path}: reply is not JSON") from e

    def list(self) -> list[ModelInfo]:
        tags = self._request("GET", "/api/tags")
        return [
            ModelInfo(backend="ollama", name=m["name"], digest=m.get("digest", ""), endpoint=self.url)
            for m in tags.get("models", [])
        ]

    def describe(self, model: str) -> ModelInfo:
        want = _normalise(model)
        for m in self.list():
            if m.name == want:
                if not m.digest:
                    raise ModelError(f"ollama reports no digest for {want}")
                return m
        raise ModelError(f"model {want} is not installed in ollama at {self.url}")

    def chat(self, model: str, messages: list[dict], options: dict) -> Completion:
        reply = self._request(
            "POST",
            "/api/chat",
            {"model": _normalise(model), "messages": messages, "stream": False, "options": options},
        )
        msg = reply.get("message") or {}
        if "content" not in msg:
            raise ModelError("ollama /api/chat: reply has no message content")
        load_ns = reply.get("load_duration")
        return Completion(
            text=msg["content"],
            done_reason=reply.get("done_reason", ""),
            prompt_tokens=reply.get("prompt_eval_count"),
            completion_tokens=reply.get("eval_count"),
            load_ms=round(load_ns / 1e6, 1) if isinstance(load_ns, (int, float)) else None,
        )


def monotonic_ms() -> float:
    return time.monotonic() * 1000.0

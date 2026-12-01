"""The model gateway: every question goes through here, and every call is traced.

A0 has no tools: the model answers from its prompt alone, and the trace says
so (`tool_calls` and `records_read` are empty). A1 fills them.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from . import __version__
from .models import Backend, ModelError, monotonic_ms
from .prompts import PromptStore
from .trace import TraceLog, canonical


@dataclass(frozen=True)
class Subject:
    """Who asked. A0 takes the name it is given; A1 takes it from a verified token."""

    name: str
    verified: bool = False


@dataclass
class Answer:
    text: str
    trace: dict

    @property
    def ok(self) -> bool:
        return self.trace["status"] == "ok"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Gateway:
    def __init__(self, backend: Backend, prompts: PromptStore, log: TraceLog):
        self.backend = backend
        self.prompts = prompts
        self.log = log

    def ask(
        self,
        question: str,
        *,
        prompt_ref: str,
        model: str,
        subject: Subject,
        temperature: float = 0.0,
        seed: int | None = 0,
    ) -> Answer:
        if not question.strip():
            raise ValueError("question is empty")
        # A prompt or model that cannot be resolved fails before any call:
        # there is nothing to trace yet.
        prompt = self.prompts.resolve(prompt_ref)
        info = self.backend.describe(model)

        messages = [
            {"role": "system", "content": prompt.text},
            {"role": "user", "content": question},
        ]
        options: dict = {"temperature": temperature}
        if seed is not None:
            options["seed"] = seed

        record: dict = {
            "trace_id": str(uuid.uuid4()),
            "time": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "gateway_version": __version__,
            "subject": {"name": subject.name, "verified": subject.verified},
            "prompt": {"id": prompt.id, "version": prompt.version, "sha256": prompt.sha256},
            "model": {"backend": info.backend, "name": info.name, "digest": info.digest, "endpoint": info.endpoint},
            "options": options,
            "request": {"question": question, "messages_sha256": hashlib.sha256(canonical(messages)).hexdigest()},
            "tool_calls": [],
            "records_read": [],
        }

        start = monotonic_ms()
        try:
            done = self.backend.chat(info.name, messages, options)
        except ModelError as e:
            record["status"] = "error"
            record["error"] = str(e)
            record["latency_ms"] = round(monotonic_ms() - start, 1)
            stored = self.log.append(record)
            return Answer(text="", trace=stored)

        record["status"] = "ok"
        record["latency_ms"] = round(monotonic_ms() - start, 1)
        record["response"] = {
            "text": done.text,
            "sha256": _sha(done.text),
            "done_reason": done.done_reason,
            "prompt_tokens": done.prompt_tokens,
            "completion_tokens": done.completion_tokens,
            "load_ms": done.load_ms,
        }
        stored = self.log.append(record)
        return Answer(text=done.text, trace=stored)

"""The model gateway: every question goes through here, and every call is traced.

Without an S2 session the model answers from its prompt alone (A0). With one
(A1), the model may call read tools. Each tool call goes to S2 with the asking
person's own token, and the trace lists every call and every record it read.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import __version__
from .models import Backend, Completion, ModelError, monotonic_ms
from .prompts import PromptError, PromptStore
from .s2 import Identity, S2Client
from .tools import Registry, result_digest
from .trace import TraceLog, canonical

MAX_STEPS = 6


@dataclass(frozen=True)
class Subject:
    """Who asked. `verified` is True only when S2 itself said so, from the token."""

    name: str
    verified: bool = False
    subject_id: str | None = None
    roles: tuple[str, ...] = ()

    @classmethod
    def from_identity(cls, me: Identity) -> Subject:
        return cls(name=me.username or me.subject, verified=True, subject_id=me.subject, roles=me.roles)

    def as_trace(self) -> dict:
        out: dict = {"name": self.name, "verified": self.verified}
        if self.verified:
            out["subject_id"] = self.subject_id
            out["roles"] = sorted(self.roles)
        return out


@dataclass
class ReadSession:
    """S2 as seen by one person: their client, who S2 says they are, and their tools."""

    client: S2Client
    identity: Identity
    registry: Registry

    @classmethod
    def open(cls, client: S2Client) -> ReadSession:
        me = client.me()
        return cls(client, me, Registry.load(client, me))

    @property
    def subject(self) -> Subject:
        return Subject.from_identity(self.identity)


@dataclass
class Answer:
    text: str
    trace: dict

    @property
    def ok(self) -> bool:
        return self.trace["status"] == "ok"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def text_tool_calls(text: str, known: set[str]) -> list[dict]:
    """Tool calls a model wrote as JSON text instead of using the tool-call channel.

    llama3.1 sometimes answers with `{"name": "get_object", "parameters": {...}}`
    as plain content. Only a reply that is wholly such JSON, naming a known tool,
    counts; anything else is an answer.
    """
    body = text.strip()
    if body.startswith("```"):
        body = body.strip("`").removeprefix("json").strip()
    start = body.find("{")
    if start < 0:
        return []
    try:
        obj, end = json.JSONDecoder().raw_decode(body[start:])
    except json.JSONDecodeError:
        return []
    if body[start + end :].strip():
        return []  # prose after the JSON: treat it as an answer
    if not isinstance(obj, dict) or obj.get("name") not in known:
        return []
    args = obj.get("parameters", obj.get("arguments", {}))
    return [{"name": obj["name"], "arguments": args if isinstance(args, dict) else {}, "from_text": True}]


def _record_id(r: dict) -> tuple:
    return (r["object_type"], r["primary_key"], r.get("version"), r.get("series"))


@dataclass
class _Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    load_ms: float = 0.0
    steps: int = 0
    done_reason: str = ""

    def add(self, c: Completion) -> None:
        self.steps += 1
        self.prompt_tokens += c.prompt_tokens or 0
        self.completion_tokens += c.completion_tokens or 0
        self.load_ms += c.load_ms or 0.0
        self.done_reason = c.done_reason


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
        subject: Subject | None = None,
        session: ReadSession | None = None,
        temperature: float = 0.0,
        seed: int | None = 0,
        num_ctx: int | None = None,
        max_steps: int = MAX_STEPS,
    ) -> Answer:
        if not question.strip():
            raise ValueError("question is empty")
        if session is not None:
            subject = session.subject  # S2's word, never the caller's
        if subject is None:
            raise ValueError("a subject or an S2 session is required")
        # A prompt or model that cannot be resolved fails before any call:
        # there is nothing to trace yet.
        needs = "s2-read" if session is not None else ""
        if "@" in prompt_ref:
            prompt = self.prompts.resolve(prompt_ref)
            if prompt.needs != needs:
                raise PromptError(
                    f"prompt {prompt.ref} is written for {prompt.needs or 'no tools'!r}, "
                    f"but this question runs with {needs or 'no tools'!r}"
                )
        else:
            prompt = self.prompts.latest(prompt_ref, needs)
        info = self.backend.describe(model)

        messages: list[dict] = [{"role": "system", "content": prompt.text}]
        if session is not None:
            messages.append({"role": "system", "content": session.registry.catalogue()})
        messages.append({"role": "user", "content": question})
        tools = session.registry.specs() if session is not None else None

        options: dict = {"temperature": temperature}
        if seed is not None:
            options["seed"] = seed
        if num_ctx is not None:
            options["num_ctx"] = num_ctx

        record: dict = {
            "trace_id": str(uuid.uuid4()),
            "time": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "gateway_version": __version__,
            "subject": subject.as_trace(),
            "prompt": {"id": prompt.id, "version": prompt.version, "sha256": prompt.sha256},
            "model": {"backend": info.backend, "name": info.name, "digest": info.digest, "endpoint": info.endpoint},
            "options": options,
            "request": {"question": question, "messages_sha256": hashlib.sha256(canonical(messages)).hexdigest()},
            "tools_offered": sorted(t["function"]["name"] for t in tools) if tools else [],
            "s2": {"api": session.client.api_url} if session is not None else None,
            "tool_calls": [],
            "records_read": [],
        }
        if record["s2"] is None:
            del record["s2"]

        usage = _Usage()
        seen: set[tuple] = set()
        start = monotonic_ms()
        final: Completion | None = None
        try:
            for step in range(1, max(1, max_steps) + 1):
                last = step == max_steps
                # On the last step the model gets no tools, so it must answer.
                done = self.backend.chat(info.name, messages, options, tools=None if last else tools)
                usage.add(done)
                if session is not None and not last and not done.tool_calls:
                    done.tool_calls = text_tool_calls(done.text, set(session.registry.tools))
                    if done.tool_calls:
                        done.text = ""
                if not done.tool_calls or session is None or last:
                    final = done
                    break
                messages.append(
                    {
                        "role": "assistant",
                        "content": done.text,
                        "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in done.tool_calls],
                    }
                )
                for call in done.tool_calls:
                    args = call["arguments"]
                    shown = dict(args) if isinstance(args, dict) else args  # as the model sent it
                    t0 = monotonic_ms()
                    result = session.registry.call(session.client, call["name"], args)
                    record["tool_calls"].append(
                        {
                            "step": step,
                            "name": call["name"],
                            **({"from_text": True} if call.get("from_text") else {}),
                            "arguments": shown,
                            "status": result.status,
                            "http_status": result.http_status,
                            "records": len(result.records),
                            "result_sha256": result_digest(result),
                            "latency_ms": round(monotonic_ms() - t0, 1),
                            **({"leak_refused": result.leak} if result.leak else {}),
                        }
                    )
                    for r in result.records:
                        if _record_id(r) not in seen:
                            seen.add(_record_id(r))
                            record["records_read"].append({k: v for k, v in r.items() if v is not None})
                    messages.append({"role": "tool", "content": result.for_model(), "tool_name": call["name"]})
        except ModelError as e:
            record["status"] = "error"
            record["error"] = str(e)
            record["latency_ms"] = round(monotonic_ms() - start, 1)
            record["usage"] = usage.__dict__
            return Answer(text="", trace=self.log.append(record))

        assert final is not None
        messages.append({"role": "assistant", "content": final.text})
        record["status"] = "ok"
        record["latency_ms"] = round(monotonic_ms() - start, 1)
        record["usage"] = usage.__dict__
        record["response"] = {
            "text": final.text,
            "sha256": _sha(final.text),
            "done_reason": final.done_reason,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "load_ms": round(usage.load_ms, 1) if usage.load_ms else final.load_ms,
            "transcript_sha256": hashlib.sha256(canonical(messages)).hexdigest(),
        }
        return Answer(text=final.text, trace=self.log.append(record))

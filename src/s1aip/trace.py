"""The trace log: one hash-chained JSON line per model call.

Each record carries `prev_hash` (the previous record's hash, or 64 zeros) and
`hash`, the SHA-256 of the record's canonical JSON without `hash`. Editing,
dropping or reordering a line breaks the chain, and `verify` names the first
line that does not hold. The head hash is small enough to anchor elsewhere
(S2's audit chain does the same for its own entries).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

SCHEMA = "s1aip.trace/v1"
GENESIS = "0" * 64


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def record_hash(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical(body)).hexdigest()


@dataclass
class VerifyResult:
    ok: bool
    count: int
    head: str
    problem: str = ""
    line: int = 0


class TraceLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    def append(self, record: dict) -> dict:
        """Chain `record` to the log and write it. Returns the stored record."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Hold an exclusive lock across read-last and append, so two callers
        # cannot both chain to the same head.
        with open(self.path, "a+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                seq, prev = self._tail(f)
                rec = dict(record)
                rec["schema"] = SCHEMA
                rec["seq"] = seq + 1
                rec["prev_hash"] = prev
                rec.pop("hash", None)
                rec["hash"] = record_hash(rec)
                f.seek(0, os.SEEK_END)
                f.write(canonical(rec) + b"\n")
                f.flush()
                os.fsync(f.fileno())
                return rec
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @staticmethod
    def _tail(f) -> tuple[int, str]:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size == 0:
            return 0, GENESIS
        # Read back far enough to hold the last full line.
        block = 64 * 1024
        pos = size
        buf = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            lines = buf.rstrip(b"\n").split(b"\n")
            if len(lines) > 1 or pos == 0:
                last = json.loads(lines[-1])
                return int(last["seq"]), last["hash"]
        raise AssertionError("unreachable")

    def records(self):
        if not self.path.exists():
            return
        with open(self.path, "rb") as f:
            for n, line in enumerate(f, start=1):
                if line.strip():
                    yield n, line

    def find(self, trace_id: str) -> dict | None:
        for _, line in self.records():
            rec = json.loads(line)
            if rec.get("trace_id") == trace_id:
                return rec
        return None

    def last(self) -> dict | None:
        out = None
        for _, line in self.records():
            out = line
        return json.loads(out) if out else None

    def verify(self) -> VerifyResult:
        prev, seq, count = GENESIS, 0, 0
        for n, line in self.records():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                return VerifyResult(False, count, prev, "line is not JSON", n)
            if line.rstrip(b"\n") != canonical(rec):
                return VerifyResult(False, count, prev, "line is not in canonical form", n)
            if rec.get("schema") != SCHEMA:
                return VerifyResult(False, count, prev, f"unknown schema {rec.get('schema')!r}", n)
            if rec.get("seq") != seq + 1:
                return VerifyResult(False, count, prev, f"seq {rec.get('seq')} follows {seq}", n)
            if rec.get("prev_hash") != prev:
                return VerifyResult(False, count, prev, "prev_hash does not match the line before", n)
            if rec.get("hash") != record_hash(rec):
                return VerifyResult(False, count, prev, "hash does not match the record", n)
            prev, seq, count = rec["hash"], rec["seq"], count + 1
        return VerifyResult(True, count, prev)

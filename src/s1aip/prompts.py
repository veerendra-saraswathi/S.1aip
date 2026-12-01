"""Versioned prompts.

A prompt lives at prompts/<id>/v<version>.md. The file starts with a header
between two `---` lines that repeats its id and version, then the system text.
A trace records the prompt by id, version and the SHA-256 of the file's bytes,
so an answer can be tied to the exact text that produced it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_FILE = re.compile(r"^v([1-9][0-9]*)\.md$")


class PromptError(Exception):
    pass


@dataclass(frozen=True)
class Prompt:
    id: str
    version: int
    purpose: str
    text: str
    sha256: str
    # What the prompt is written for: "" (no tools), "s2-read" (S2 read tools)
    # or "s2-propose" (read tools plus filing a draft for approval).
    needs: str = ""

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"


def _parse(path: Path) -> Prompt:
    raw = path.read_bytes()
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise PromptError(f"{path}: not UTF-8") from e
    lines = body.split("\n")
    if not lines or lines[0].strip() != "---":
        raise PromptError(f"{path}: must start with a '---' header")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise PromptError(f"{path}: header is not closed with '---'") from None
    header: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise PromptError(f"{path}: header line {line!r} is not 'key: value'")
        header[key.strip()] = value.strip()
    for key in ("id", "version", "purpose"):
        if not header.get(key):
            raise PromptError(f"{path}: header lacks {key!r}")
    text = "\n".join(lines[end + 1 :]).strip()
    if not text:
        raise PromptError(f"{path}: prompt text is empty")

    m = _FILE.match(path.name)
    if not m:
        raise PromptError(f"{path}: file name must be v<N>.md")
    if header["id"] != path.parent.name:
        raise PromptError(f"{path}: header id {header['id']!r} does not match folder {path.parent.name!r}")
    if header["version"] != m.group(1):
        raise PromptError(f"{path}: header version {header['version']!r} does not match file name")
    return Prompt(
        id=header["id"],
        version=int(header["version"]),
        purpose=header["purpose"],
        text=text,
        sha256=hashlib.sha256(raw).hexdigest(),
        needs=_needs(path, header.get("needs", "")),
    )


NEEDS = ("", "s2-read", "s2-propose")


def _needs(path: Path, value: str) -> str:
    if value not in NEEDS:
        raise PromptError(f"{path}: needs {value!r} is not one of {', '.join(repr(n) for n in NEEDS if n)}")
    return value


class PromptStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def resolve(self, ref: str) -> Prompt:
        """Resolve 'id@N' to that version, or a bare 'id' to its highest version."""
        pid, sep, ver = ref.partition("@")
        if not _ID.match(pid):
            raise PromptError(f"bad prompt id {pid!r}")
        folder = self.root / pid
        if sep:
            if not ver.isdigit() or ver.startswith("0"):
                raise PromptError(f"bad prompt version in {ref!r}")
            path = folder / f"v{ver}.md"
            if not path.is_file():
                raise PromptError(f"no prompt {ref} (looked for {path})")
            return _parse(path)
        versions = self.versions(pid)
        if not versions:
            raise PromptError(f"no prompt {pid!r} under {self.root}")
        return _parse(folder / f"v{versions[-1]}.md")

    def latest(self, pid: str, needs: str) -> Prompt:
        """The highest version of `pid` written for `needs`."""
        if not _ID.match(pid):
            raise PromptError(f"bad prompt id {pid!r}")
        if not self.versions(pid):
            raise PromptError(f"no prompt {pid!r} under {self.root}")
        for v in reversed(self.versions(pid)):
            p = _parse(self.root / pid / f"v{v}.md")
            if p.needs == needs:
                return p
        raise PromptError(f"no version of prompt {pid!r} is written for {needs or 'no tools'!r}")

    def versions(self, pid: str) -> list[int]:
        folder = self.root / pid
        if not folder.is_dir():
            return []
        found = []
        for p in folder.iterdir():
            m = _FILE.match(p.name)
            if m:
                found.append(int(m.group(1)))
        return sorted(found)

    def all(self) -> list[Prompt]:
        if not self.root.is_dir():
            return []
        out = []
        for folder in sorted(p for p in self.root.iterdir() if p.is_dir()):
            for v in self.versions(folder.name):
                out.append(_parse(folder / f"v{v}.md"))
        return out

from pathlib import Path

import pytest

from s1aip.gateway import Gateway
from s1aip.models import FakeBackend
from s1aip.prompts import PromptStore
from s1aip.trace import TraceLog

REPO = Path(__file__).resolve().parent.parent


def write_prompt(root: Path, pid: str, version: int, text: str = "Be helpful.", purpose: str = "test") -> Path:
    path = root / pid / f"v{version}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nid: {pid}\nversion: {version}\npurpose: {purpose}\n---\n{text}\n")
    return path


@pytest.fixture
def prompts(tmp_path) -> PromptStore:
    root = tmp_path / "prompts"
    write_prompt(root, "qa", 1, "Version one.")
    write_prompt(root, "qa", 2, "Version two.")
    return PromptStore(root)


@pytest.fixture
def log(tmp_path) -> TraceLog:
    return TraceLog(tmp_path / "var" / "trace.jsonl")


@pytest.fixture
def gateway(prompts, log):
    backend = FakeBackend(reply_fn=lambda msgs: "echo: " + msgs[-1]["content"])
    return Gateway(backend, prompts, log), backend

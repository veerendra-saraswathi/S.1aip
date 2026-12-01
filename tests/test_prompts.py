import hashlib

import pytest

from conftest import REPO, write_prompt
from s1aip.prompts import PromptError, PromptStore


def test_resolves_pinned_and_latest(prompts):
    assert prompts.resolve("qa@1").text == "Version one."
    latest = prompts.resolve("qa")
    assert (latest.version, latest.text, latest.ref) == (2, "Version two.", "qa@2")


def test_hash_is_of_the_file_bytes(prompts):
    p = prompts.resolve("qa@1")
    assert p.sha256 == hashlib.sha256((prompts.root / "qa" / "v1.md").read_bytes()).hexdigest()


def test_any_edit_changes_the_hash(prompts):
    before = prompts.resolve("qa@1").sha256
    path = prompts.root / "qa" / "v1.md"
    path.write_text(path.read_text() + " ")
    assert prompts.resolve("qa@1").sha256 != before


@pytest.mark.parametrize("ref", ["qa@3", "nope", "qa@0", "qa@x", "../etc@1", "QA@1"])
def test_unknown_or_bad_refs_fail(prompts, ref):
    with pytest.raises(PromptError):
        prompts.resolve(ref)


def test_header_must_match_path(tmp_path):
    root = tmp_path / "p"
    path = write_prompt(root, "qa", 1)
    path.write_text(path.read_text().replace("version: 1", "version: 2"))
    with pytest.raises(PromptError, match="does not match file name"):
        PromptStore(root).resolve("qa@1")

    path.write_text("---\nid: other\nversion: 1\npurpose: x\n---\ntext\n")
    with pytest.raises(PromptError, match="does not match folder"):
        PromptStore(root).resolve("qa@1")


@pytest.mark.parametrize(
    "content, problem",
    [
        ("no header\n", "must start"),
        ("---\nid: qa\nversion: 1\npurpose: x\ntext\n", "not closed"),
        ("---\nid: qa\nversion: 1\n---\ntext\n", "lacks 'purpose'"),
        ("---\nid: qa\nversion: 1\npurpose: x\n---\n\n", "empty"),
    ],
)
def test_malformed_files_fail(tmp_path, content, problem):
    path = tmp_path / "p" / "qa" / "v1.md"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    with pytest.raises(PromptError, match=problem):
        PromptStore(tmp_path / "p").resolve("qa@1")


def test_shipped_prompts_load():
    store = PromptStore(REPO / "prompts")
    shipped = store.all()
    assert shipped, "the repo ships at least one prompt"
    for p in shipped:
        assert "civilian" in p.text.lower(), f"{p.ref} must state the civilian-use rule"

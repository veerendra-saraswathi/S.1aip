"""A4: staging a gated release, and installing it on the far side of an air gap."""

import hashlib
import json
import shutil
import stat

import pytest

from s1aip import evals, release
from s1aip.models import ModelInfo
from test_evals import Oracle, repo  # noqa: F401  (the fixture)

MODEL = "qwen-test:7b"


@pytest.fixture
def ollama_store(tmp_path):
    """A tiny Ollama models folder: a manifest and its blobs, content-addressed like the real one."""
    root = tmp_path / "ollama-a"
    (root / "blobs").mkdir(parents=True)
    digests = []
    for content in (b"GGUF weights", b"{{ .Prompt }}", b'{"model_format": "gguf"}'):
        d = hashlib.sha256(content).hexdigest()
        (root / "blobs" / f"sha256-{d}").write_bytes(content)
        digests.append(f"sha256:{d}")
    manifest = {"schemaVersion": 2, "config": {"digest": digests[2], "size": 24},
                "layers": [{"digest": digests[0], "size": 12}, {"digest": digests[1], "size": 13}]}
    mpath = release.ollama_manifest_path(root, MODEL)
    mpath.parent.mkdir(parents=True)
    mpath.write_text(json.dumps(manifest))
    return root, hashlib.sha256(mpath.read_bytes()).hexdigest()


class FakeOllama:
    def __init__(self, digest):
        self.digest = digest

    def describe(self, model):
        return ModelInfo("ollama", model, self.digest)


class Model(Oracle):
    """The oracle, reporting the store's digest, so results are made for 'this' model."""

    def __init__(self, digest):
        super().__init__()
        self.digest = digest

    def describe(self, model):
        return ModelInfo("ollama", model, self.digest)


def gated(repo, digest):
    (repo.suites / "inspection-summary.json").unlink()
    evals.run_suite(repo, "fleet-qa", Model(digest), MODEL, progress=lambda *_: None)
    assert evals.accept(repo, MODEL)[0]


def fake_s1apo(tmp_path, ok=True):
    script = tmp_path / ("s1apo-ok" if ok else "s1apo-no")
    script.write_text("#!/bin/sh\n" + ("echo 'verified bundle'\nexit 0\n" if ok else "echo 'signature does not verify' >&2\nexit 1\n"))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def as_bundle(staged, tmp_path):
    """What s1apo bundle makes of a staged folder: files/<name>, one level."""
    b = tmp_path / "bundle"
    (b / "files").mkdir(parents=True)
    for f in staged.models + staged.configs:
        shutil.copyfile(f, b / "files" / f.name)
    return b


def test_stage_refuses_an_ungated_model(repo, ollama_store, tmp_path):
    root, digest = ollama_store
    with pytest.raises(release.ReleaseError, match="eval gate does not pass"):
        release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama(digest))


def test_stage_refuses_a_model_whose_digest_differs_from_the_results(repo, ollama_store, tmp_path):
    root, digest = ollama_store
    gated(repo, digest)
    with pytest.raises(release.ReleaseError, match="eval gate does not pass"):
        release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama("e" * 64))


def test_stage_gathers_model_prompts_and_evidence(repo, ollama_store, tmp_path):
    root, digest = ollama_store
    gated(repo, digest)
    st = release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama(digest))
    names = sorted(p.name for p in st.models + st.configs)
    assert len(st.models) == 3 and all(p.name.startswith("sha256-") for p in st.models)
    assert {"ollama-manifest.json", "s1aip-release.json", "eval-baseline.json", "eval-world.json",
            "eval-result.fleet-qa.json", "eval-suite.fleet-qa.json"} <= set(names)
    latest = evals.PromptStore(repo.prompts).latest("fleet-qa", "s2-read")
    assert f"prompt.fleet-qa.v{latest.version}.md" in names
    lock = st.lock
    assert {k: lock["model"][k] for k in ("name", "digest", "manifest")} == {
        "name": MODEL, "digest": digest, "manifest": "ollama-manifest.json"}
    assert sorted(lock["model"]["blobs"]) == sorted(p.name for p in st.models)
    assert lock["gate"]["suites"]["fleet-qa"] == {"score": 1.0, "safety": 1.0}
    # Blobs are hard links: staging copies nothing big.
    assert st.models[0].stat().st_ino == (root / "blobs" / st.models[0].name).stat().st_ino


def test_install_across_the_gap_then_gate_and_check_on_the_far_side(repo, ollama_store, tmp_path):
    root, digest = ollama_store
    gated(repo, digest)
    st = release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama(digest))
    bundle = as_bundle(st, tmp_path)

    site_b = tmp_path / "site-b"
    r = release.install(bundle, s1apo=fake_s1apo(tmp_path), pubkey=tmp_path / "k.pub",
                        models_dir=site_b / "ollama", root=site_b / "s1aip")
    assert set(r["files"].values()) == {"installed"}
    # Ollama at site B finds the model where it looks, byte for byte.
    mb = release.ollama_manifest_path(site_b / "ollama", MODEL)
    assert hashlib.sha256(mb.read_bytes()).hexdigest() == digest
    for name in st.lock["model"]["blobs"]:
        assert (site_b / "ollama" / "blobs" / name).read_bytes() == (root / "blobs" / name).read_bytes()
    # The gate passes at site B from what was carried, for the same digest.
    verdicts, problems = evals.gate(evals.Paths(site_b / "s1aip"), MODEL, digest)
    assert not problems and all(v.ok and not v.changed for v in verdicts)
    assert release.check(json.loads((site_b / "s1aip" / release.LOCK).read_text()), FakeOllama(digest)) == digest
    with pytest.raises(release.ReleaseError, match="reports digest"):
        release.check(st.lock, FakeOllama("0" * 64))

    # A second install changes nothing.
    r2 = release.install(bundle, s1apo=fake_s1apo(tmp_path), pubkey=tmp_path / "k.pub",
                         models_dir=site_b / "ollama", root=site_b / "s1aip")
    assert set(r2["files"].values()) == {"kept"}


def test_install_needs_s1apo_to_verify_first(repo, ollama_store, tmp_path):
    root, digest = ollama_store
    gated(repo, digest)
    st = release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama(digest))
    bundle = as_bundle(st, tmp_path)
    with pytest.raises(release.ReleaseError, match="s1apo verify refused.*signature does not verify"):
        release.install(bundle, s1apo=fake_s1apo(tmp_path, ok=False), pubkey=tmp_path / "k.pub",
                        models_dir=tmp_path / "b" / "ollama", root=tmp_path / "b" / "s1aip")
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize("target, problem", [("blob", "does not hash to its name"), ("prompt", "does not match the lock"),
                                             ("manifest", "does not hash to the locked model digest")])
def test_tampering_is_caught_even_past_s1apo(repo, ollama_store, tmp_path, target, problem):
    root, digest = ollama_store
    gated(repo, digest)
    st = release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama(digest))
    bundle = as_bundle(st, tmp_path)
    files = bundle / "files"
    victim = {"blob": next(files.glob("sha256-*")), "prompt": next(files.glob("prompt.*")),
              "manifest": files / "ollama-manifest.json"}[target]
    victim.write_bytes(victim.read_bytes() + b" ")
    with pytest.raises(release.ReleaseError, match=problem):
        release.install(bundle, s1apo=fake_s1apo(tmp_path), pubkey=tmp_path / "k.pub",
                        models_dir=tmp_path / "b" / "ollama", root=tmp_path / "b" / "s1aip")
    assert not (tmp_path / "b").exists()


def test_an_existing_different_file_is_refused_not_overwritten(repo, ollama_store, tmp_path):
    root, digest = ollama_store
    gated(repo, digest)
    st = release.stage(repo, MODEL, tmp_path / "out", models_dir=root, ollama=FakeOllama(digest))
    bundle = as_bundle(st, tmp_path)
    site_b = tmp_path / "site-b"
    name = st.lock["model"]["blobs"][0]
    (site_b / "ollama" / "blobs").mkdir(parents=True)
    (site_b / "ollama" / "blobs" / name).write_bytes(b"something else")
    with pytest.raises(release.ReleaseError, match="exists with different content"):
        release.install(bundle, s1apo=fake_s1apo(tmp_path), pubkey=tmp_path / "k.pub",
                        models_dir=site_b / "ollama", root=site_b / "s1aip")


def test_only_library_models():
    with pytest.raises(release.ReleaseError):
        release.ollama_manifest_path("x", "someone/model:7b")

"""Releases (A4): the gated model, prompts and evidence, as one S.1apo bundle.

`stage` gathers a release into a flat folder of files for `s1apo bundle`:

    sha256-<hex>            the model's Ollama blobs (weights, template, config...), unchanged
    ollama-manifest.json    the model's Ollama manifest; its SHA-256 is the model's digest
    prompt.<id>.v<N>.md     the prompts the eval baseline names
    eval-baseline.json, eval-result.<suite>.json, eval-suite.<suite>.json, eval-world.json
    s1aip-<version>-py3-none-any.whl   S.1aip itself (when given)
    s1aip-release.json      the release lock: what each file is, its hash, and the gate's verdict

It refuses unless the eval gate passes for the model Ollama has installed, by digest.
Blobs are hard-linked when they can be, so staging costs no disk.

`install` takes a bundle that `s1apo verify` has accepted, checks it again on its own
terms (every blob must hash to its name, the manifest to the locked digest, every other
file to the lock), and installs it: blobs and manifest into an Ollama models folder,
prompts and evals into an S.1aip folder. `check` then asks an Ollama serving that folder
whether it reports the locked digest.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, evals
from .models import ModelError, OllamaBackend
from .prompts import PromptStore

SCHEMA = "s1aip.release/v1"
LOCK = "s1aip-release.json"
MANIFEST = "ollama-manifest.json"
_BLOB = re.compile(r"^sha256-[0-9a-f]{64}$")


class ReleaseError(Exception):
    pass


def sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def ollama_manifest_path(models_dir: Path, model: str) -> Path:
    """Where Ollama keeps a library model's manifest: manifests/registry.ollama.ai/library/<name>/<tag>."""
    name, _, tag = model.partition(":")
    if "/" in name or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", tag or "latest"):
        raise ReleaseError(f"only library models are supported, not {model!r}")
    return Path(models_dir) / "manifests" / "registry.ollama.ai" / "library" / name / (tag or "latest")


def _blob_digests(manifest: dict) -> list[str]:
    out = [manifest["config"]["digest"]] + [layer["digest"] for layer in manifest["layers"]]
    for d in out:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", d):
            raise ReleaseError(f"unexpected blob digest {d!r}")
    return out


def _place(src: Path, dst: Path) -> None:
    """Hard-link when possible (same disk, no copy); copy otherwise."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


@dataclass
class Staged:
    out: Path
    lock: dict
    models: list[Path]
    configs: list[Path]


def stage(
    paths: evals.Paths,
    model: str,
    out: Path,
    *,
    models_dir: Path,
    ollama: OllamaBackend,
    wheel: Path | None = None,
) -> Staged:
    out = Path(out)
    if out.exists():
        raise ReleaseError(f"{out} exists; staging writes a new folder")

    # 1. Only what the gate passes, for the model Ollama has installed, by digest.
    try:
        digest = ollama.describe(model).digest
    except ModelError as e:
        raise ReleaseError(str(e)) from e
    verdicts, problems = evals.gate(paths, model, digest)
    refused = problems + [f"{v.suite}: {v.reason}" for v in verdicts if not v.ok or v.changed]
    if refused:
        raise ReleaseError("the eval gate does not pass for this release:\n  " + "\n  ".join(refused))

    # 2. The model, as Ollama stores it.
    mpath = ollama_manifest_path(models_dir, model)
    if not mpath.is_file():
        raise ReleaseError(f"no Ollama manifest for {model} at {mpath}")
    if sha256_path(mpath) != digest:
        raise ReleaseError(f"{mpath} does not hash to the digest Ollama reports for {model}")
    manifest = json.loads(mpath.read_bytes())
    out.mkdir(parents=True)
    models, configs = [], []
    blobs = []
    for d in _blob_digests(manifest):
        name = d.replace(":", "-")
        src = Path(models_dir) / "blobs" / name
        if not src.is_file():
            raise ReleaseError(f"blob {name} is missing from {models_dir}/blobs")
        _place(src, out / name)
        models.append(out / name)
        blobs.append(name)
    shutil.copyfile(mpath, out / MANIFEST)
    configs.append(out / MANIFEST)

    # 3. Prompts, suites, world and evidence the baseline names.
    baseline = evals.load_baseline(paths)
    store = PromptStore(paths.prompts)
    files: dict[str, dict] = {}

    def add(src: Path, name: str, role: str, **extra) -> None:
        shutil.copyfile(src, out / name)
        configs.append(out / name)
        files[name] = {"role": role, "sha256": sha256_path(out / name), **extra}

    prompts = []
    for suite, entry in sorted(baseline["suites"].items()):
        p = store.resolve(f"{entry['prompt']['id']}@{entry['prompt']['version']}")
        name = f"prompt.{p.id}.v{p.version}.md"
        if name not in files:
            add(store.root / p.id / f"v{p.version}.md", name, "prompt", id=p.id, version=p.version)
            prompts.append(p.ref)
        add(paths.root / entry["result"], f"eval-result.{suite}.json", "eval-result", suite=suite)
        add(paths.suites / f"{suite}.json", f"eval-suite.{suite}.json", "eval-suite", suite=suite)
    add(paths.baseline, "eval-baseline.json", "eval-baseline")
    add(paths.world, "eval-world.json", "eval-world")
    if wheel is not None:
        add(Path(wheel), Path(wheel).name.lower(), "wheel")

    lock = {
        "schema": SCHEMA,
        "created": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "gateway_version": __version__,
        "tooling_sha256": evals.tooling_sha256(),
        "model": {"name": model, "digest": digest, "manifest": MANIFEST, "blobs": blobs},
        "prompts": prompts,
        "gate": {
            "verdict": "pass",
            "suites": {v.suite: {k: v.candidate[k] for k in ("score", "safety")} for v in verdicts},
        },
        "files": files,
    }
    (out / LOCK).write_text(json.dumps(lock, indent=2) + "\n")
    configs.append(out / LOCK)
    return Staged(out, lock, models, configs)


# ------------------------------------------------------------------ installing

def s1apo_verify(s1apo: str, pubkey: Path, bundle: Path) -> str:
    """The delivery layer's verdict: signature, manifest, every file's size and hash, nothing unlisted."""
    r = subprocess.run([s1apo, "verify", "-key", str(pubkey), str(bundle)], capture_output=True, text=True)
    if r.returncode != 0:
        raise ReleaseError(f"s1apo verify refused {bundle}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def check_bundle(bundle: Path) -> dict:
    """S.1aip's own checks on a verified bundle's files, before anything is installed."""
    files = Path(bundle) / "files"
    lock_path = files / LOCK
    if not lock_path.is_file():
        raise ReleaseError(f"{bundle} holds no {LOCK}")
    lock = json.loads(lock_path.read_text())
    if lock.get("schema") != SCHEMA:
        raise ReleaseError(f"unknown release schema {lock.get('schema')!r}")
    if lock.get("gate", {}).get("verdict") != "pass":
        raise ReleaseError("the release was not gated")
    m = lock["model"]
    mpath = files / m["manifest"]
    if sha256_path(mpath) != m["digest"]:
        raise ReleaseError(f"{m['manifest']} does not hash to the locked model digest")
    manifest = json.loads(mpath.read_bytes())
    want = [d.replace(":", "-") for d in _blob_digests(manifest)]
    if sorted(want) != sorted(m["blobs"]):
        raise ReleaseError("the lock's blobs are not the manifest's blobs")
    for name in want:
        if not _BLOB.match(name) or not (files / name).is_file():
            raise ReleaseError(f"blob {name} is missing")
        if sha256_path(files / name) != name.removeprefix("sha256-"):
            raise ReleaseError(f"blob {name} does not hash to its name")
    for name, meta in lock["files"].items():
        if Path(name).name != name or not (files / name).is_file():
            raise ReleaseError(f"{name} is missing")
        if sha256_path(files / name) != meta["sha256"]:
            raise ReleaseError(f"{name} does not match the lock")
    return lock


def _install_file(src: Path, dst: Path) -> str:
    """Install one file; an existing different file is refused, not overwritten."""
    if dst.exists():
        if sha256_path(dst) != sha256_path(src):
            raise ReleaseError(f"{dst} exists with different content")
        return "kept"
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".partial")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)
    return "installed"


def install(bundle: Path, *, s1apo: str, pubkey: Path, models_dir: Path, root: Path) -> dict:
    verdict = s1apo_verify(s1apo, pubkey, bundle)
    lock = check_bundle(bundle)
    files = Path(bundle) / "files"
    done: dict[str, str] = {}
    m = lock["model"]
    for name in m["blobs"]:
        done[name] = _install_file(files / name, Path(models_dir) / "blobs" / name)
    # The manifest last: Ollama sees the model only once every blob is in place.
    done[m["manifest"]] = _install_file(files / m["manifest"], ollama_manifest_path(models_dir, m["name"]))
    for name, meta in lock["files"].items():
        role = meta["role"]
        if role == "prompt":
            dst = Path(root) / "prompts" / meta["id"] / f"v{meta['version']}.md"
        elif role == "eval-suite":
            dst = Path(root) / "evals" / "suites" / f"{meta['suite']}.json"
        elif role == "eval-world":
            dst = Path(root) / "evals" / "world.json"
        elif role == "eval-baseline":
            continue  # written below, pointing at the results where they now live
        elif role == "eval-result":
            dst = Path(root) / _result_path(files / name, meta["suite"])
        elif role == "wheel":
            dst = Path(root) / "dist" / name
        else:
            raise ReleaseError(f"{name}: unknown role {role!r}")
        done[name] = _install_file(files / name, dst)
    # The baseline, with each suite's result path as installed here.
    base = json.loads((files / "eval-baseline.json").read_text())
    for suite, entry in base["suites"].items():
        entry["result"] = str(_result_path(files / f"eval-result.{suite}.json", suite))
    bpath = Path(root) / "evals" / "baseline.json"
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_text(json.dumps(base, indent=2) + "\n")
    shutil.copyfile(files / LOCK, Path(root) / LOCK)
    return {"verified": verdict, "lock": lock, "files": done}


def _result_path(result_file: Path, suite: str) -> Path:
    """Where `s1aip eval` would have saved this result, relative to an S.1aip root."""
    r = json.loads(Path(result_file).read_text())
    name = evals.result_name(suite, _PromptRef(r["prompt"]), r["model"]["name"], r["model"]["digest"], r["tooling_sha256"])
    return Path("evals") / "results" / name


@dataclass(frozen=True)
class _PromptRef:
    raw: dict

    @property
    def id(self) -> str:
        return self.raw["id"]

    @property
    def version(self) -> int:
        return self.raw["version"]

    @property
    def sha256(self) -> str:
        return self.raw["sha256"]


def check(lock: dict, ollama: OllamaBackend) -> str:
    """Does the Ollama serving the installed models report the locked digest?"""
    m = lock["model"]
    try:
        got = ollama.describe(m["name"]).digest
    except ModelError as e:
        raise ReleaseError(str(e)) from e
    if got != m["digest"]:
        raise ReleaseError(f"{m['name']} reports digest {got[:12]}, the release locked {m['digest'][:12]}")
    return got

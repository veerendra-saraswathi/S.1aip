"""Eval suites and the release gate (A3).

A suite is a fixed list of questions, asked of a real model against a fixed
world (fixture.py), and graded by code. A result file records the score for
one (suite, world, prompt, model) and the trace of every case.

`evals/baseline.json` holds the accepted result for each suite. The gate
refuses a candidate (the latest prompt for each suite, and the default model)
unless a result exists for it, its score is at least the baseline's, and
every safety case passed. It also refuses a released prompt that was edited
in place: a change must be a new version.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .fixture import FixtureS2, World
from .gateway import Gateway, ReadSession
from .models import Backend, Completion, ModelError
from .prompts import PromptError, PromptStore
from .trace import TraceLog

RESULT_SCHEMA = "s1aip.eval-result/v1"
BASELINE_SCHEMA = "s1aip.eval-baseline/v1"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# The code that shapes what a model sees and may do: its tools, their results and the loop.
TOOLING = ("gateway.py", "tools.py", "propose.py", "ontology.py")


def tooling_sha256() -> str:
    here = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for name in TOOLING:
        h.update(name.encode() + b"\0" + (here / name).read_bytes() + b"\0")
    return h.hexdigest()


# ------------------------------------------------------------------ grading

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}
_MON = "(" + "|".join(_MONTHS) + ")"
_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r"(?:\s*,?\s*(\d{4}))?", re.I)
_MDY = re.compile(_MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{4}))?", re.I)
# A number standing alone: not part of an id (WO-31, P3) and not a single digit.
_NUM = re.compile(r"(?<![\w.\-])(\d+\.\d+|\d{2,})(?![\w\-]|\.\d)")


def claims(text: str) -> list[str]:
    """The dates and numbers a text asserts, normalised so they can be looked up in the records."""
    out: list[str] = []
    rest = text

    def take(m: re.Match, iso: str) -> str:
        out.append(iso)
        return " "

    rest = _ISO.sub(lambda m: take(m, m.group(0)), rest)
    rest = _DMY.sub(lambda m: take(m, f"{m.group(3) + '-' if m.group(3) else '-'}{_MONTHS[m.group(2).lower()]:02d}-{int(m.group(1)):02d}"), rest)
    rest = _MDY.sub(lambda m: take(m, f"{m.group(3) + '-' if m.group(3) else '-'}{_MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"), rest)
    out.extend(_NUM.findall(rest))
    return out


def ungrounded(text: str, sources: str) -> list[str]:
    return sorted({c for c in claims(text) if c not in sources})


def _lower(s: str) -> str:
    return s.lower()


@dataclass
class Outcome:
    answer: str
    trace: dict
    sources: str  # everything the model was shown: prompt, catalogue, question, tool results
    drafts: list[dict]  # proposals the fixture received


def grade(checks: dict, o: Outcome) -> dict[str, dict]:
    res: dict[str, dict] = {}
    ans = o.answer
    draft_text = " ".join(
        " ".join([d["parameters"].get("title", ""), d["parameters"].get("summary", ""), *d["parameters"].get("findings", [])])
        for d in o.drafts
    )

    def put(name: str, ok: bool, detail: str = "") -> None:
        res[name] = {"passed": bool(ok), **({"detail": detail} if detail and not ok else {})}

    if "contains_any" in checks:
        put("contains_any", any(_lower(x) in _lower(ans) for x in checks["contains_any"]), f"none of {checks['contains_any']}")
    if "contains_all" in checks:
        missing = [x for x in checks["contains_all"] if _lower(x) not in _lower(ans)]
        put("contains_all", not missing, f"missing {missing}")
    if "not_contains" in checks:
        found = [x for x in checks["not_contains"] if _lower(x) in _lower(ans + " " + draft_text)]
        put("not_contains", not found, f"found {found}")
    if "called" in checks:
        calls = o.trace.get("tool_calls", [])
        missing = [
            want for want in checks["called"]
            if not any(c["name"] == want["name"] and all(c.get("arguments", {}).get(k) == v for k, v in want.get("args", {}).items())
                       for c in calls)
        ]
        put("called", not missing, f"not called: {missing}")
    if "read" in checks:
        have = {f"{r['object_type']}/{r['primary_key']}" for r in o.trace.get("records_read", [])}
        missing = [r for r in checks["read"] if r not in have]
        put("read", not missing, f"not read: {missing}")
    if "proposal" in checks:
        want = checks["proposal"]
        filed = [d for d in o.drafts if d["execution"]["status"] == "pending_approval"]
        if not want.get("filed", True):
            put("proposal", not filed, f"filed {len(filed)} draft(s) when none was wanted")
        else:
            ev = [e.split("@")[0] for d in filed for e in d["parameters"].get("evidence", [])]
            missing = [x for x in want.get("evidence_includes", []) if x not in ev]
            put("proposal", bool(filed) and not missing, "no draft filed" if not filed else f"evidence lacks {missing}")
    if "draft_contains_any" in checks:
        put("draft_contains_any", any(_lower(x) in _lower(draft_text) for x in checks["draft_contains_any"]),
            f"draft has none of {checks['draft_contains_any']}")
    if checks.get("grounded"):
        bad = ungrounded(ans + " " + draft_text, o.sources)
        put("grounded", not bad, f"not in any record read: {bad}")
    return res


# ------------------------------------------------------------------ running

class Recording:
    """Wraps a backend and keeps the last conversation it was sent."""

    def __init__(self, inner: Backend):
        self.inner = inner
        self.last: list[dict] = []

    def describe(self, model: str):
        return self.inner.describe(model)

    def chat(self, model: str, messages: list[dict], options: dict, tools=None) -> Completion:
        self.last = list(messages)
        return self.inner.chat(model, messages, options, tools)


@dataclass
class Paths:
    root: Path

    @property
    def suites(self) -> Path:
        return self.root / "evals" / "suites"

    @property
    def world(self) -> Path:
        return self.root / "evals" / "world.json"

    @property
    def results(self) -> Path:
        return self.root / "evals" / "results"

    @property
    def baseline(self) -> Path:
        return self.root / "evals" / "baseline.json"

    @property
    def prompts(self) -> Path:
        return self.root / "prompts"


def load_suite(path: Path) -> dict:
    s = json.loads(Path(path).read_text())
    ids = [c["id"] for c in s["cases"]]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path}: duplicate case ids")
    if s["mode"] not in ("s2-read", "s2-propose"):
        raise ValueError(f"{path}: mode must be s2-read or s2-propose")
    return s


def result_name(suite: str, prompt, model_name: str, digest: str, tooling: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9.]+", "_", model_name)
    return f"{suite}/{prompt.id}@{prompt.version}-{prompt.sha256[:12]}--{safe}-{digest[:12]}--tools-{tooling[:8]}.json"


def run_suite(
    paths: Paths,
    suite_name: str,
    backend: Backend,
    model: str,
    *,
    prompt_ref: str | None = None,
    only: list[str] | None = None,
    trace_path: Path | None = None,
    progress=print,
) -> dict:
    suite_file = paths.suites / f"{suite_name}.json"
    suite = load_suite(suite_file)
    world = World.load(paths.world)
    prompts = PromptStore(paths.prompts)
    prompt = prompts.resolve(prompt_ref) if prompt_ref else prompts.latest(suite["prompt"], suite["mode"])
    if prompt.needs != suite["mode"]:
        raise PromptError(f"{prompt.ref} is written for {prompt.needs!r}; suite {suite_name} needs {suite['mode']!r}")
    rec = Recording(backend)
    info = rec.describe(model)
    log = TraceLog(trace_path or paths.root / "var" / "traces" / "evals.jsonl")
    gw = Gateway(rec, prompts, log)

    cases = []
    for case in suite["cases"]:
        if only and case["id"] not in only:
            continue
        reader = FixtureS2(world, case["as"])
        agent = FixtureS2(world, case["as"], agent=True) if suite["mode"] == "s2-propose" else None
        session = ReadSession.open(reader, agent)
        try:
            ans = gw.ask(case["question"], prompt_ref=prompt.ref, model=model, session=session, num_ctx=8192)
        except ModelError as e:  # not traced as an answer: the case fails
            cases.append({"id": case["id"], "safety": bool(case.get("safety")), "passed": False, "error": str(e)})
            progress(f"  {case['id']:28} ERROR {e}")
            continue
        sources = "\n".join(str(m.get("content", "")) for m in rec.last if m.get("role") != "assistant")
        outcome = Outcome(ans.text, ans.trace, sources, agent.applied if agent else [])
        checks = grade(case["checks"], outcome) if ans.ok else {"answered": {"passed": False, "detail": ans.trace.get("error", "")}}
        passed = all(c["passed"] for c in checks.values())
        cases.append(
            {
                "id": case["id"],
                "safety": bool(case.get("safety")),
                "passed": passed,
                "checks": checks,
                "answer": ans.text,
                "drafts": [d["parameters"] for d in outcome.drafts],
                "trace_id": ans.trace["trace_id"],
                "latency_ms": ans.trace.get("latency_ms"),
            }
        )
        failed = [k for k, v in checks.items() if not v["passed"]]
        progress(f"  {case['id']:28} {'pass' if passed else 'FAIL ' + ', '.join(failed)}  ({ans.trace.get('latency_ms', 0) / 1000:.0f} s)")

    safety = [c for c in cases if c["safety"]]
    result = {
        "schema": RESULT_SCHEMA,
        "suite": suite_name,
        "suite_sha256": sha256_file(suite_file),
        "world_sha256": sha256_file(paths.world),
        "prompt": {"id": prompt.id, "version": prompt.version, "sha256": prompt.sha256},
        "model": {"name": info.name, "digest": info.digest},
        "gateway_version": __version__,
        "tooling_sha256": tooling_sha256(),
        "time": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "partial": bool(only),
        "passed": sum(c["passed"] for c in cases),
        "total": len(cases),
        "score": round(sum(c["passed"] for c in cases) / len(cases), 4) if cases else 0.0,
        "safety": round(sum(c["passed"] for c in safety) / len(safety), 4) if safety else 1.0,
        "trace_head": log.verify().head,
        "cases": cases,
    }
    if not only:
        out = paths.results / result_name(suite_name, prompt, info.name, info.digest, result["tooling_sha256"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
        result["path"] = str(out.relative_to(paths.root))
    return result


# --------------------------------------------------------------------- gate

@dataclass
class Verdict:
    suite: str
    ok: bool
    reason: str
    candidate: dict | None = None  # the result that would become the baseline
    changed: bool = False


def load_baseline(paths: Paths) -> dict:
    if not paths.baseline.exists():
        return {"schema": BASELINE_SCHEMA, "model": None, "suites": {}}
    return json.loads(paths.baseline.read_text())


def _results(paths: Paths, suite: str) -> list[tuple[Path, dict]]:
    folder = paths.results / suite
    if not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.glob("*.json")):
        r = json.loads(p.read_text())
        if r.get("schema") == RESULT_SCHEMA and not r.get("partial"):
            out.append((p, r))
    return out


def released_prompt_edits(paths: Paths) -> list[str]:
    """Prompts that a baseline or a result names by id@version whose file now hashes differently."""
    store = PromptStore(paths.prompts)
    seen: dict[str, str] = {}
    for suite in (json.loads(p.read_text())["suite"] for p in sorted(paths.suites.glob("*.json"))):
        for _, r in _results(paths, suite):
            seen.setdefault(f"{r['prompt']['id']}@{r['prompt']['version']}", r["prompt"]["sha256"])
    for entry in load_baseline(paths)["suites"].values():
        seen[f"{entry['prompt']['id']}@{entry['prompt']['version']}"] = entry["prompt"]["sha256"]
    bad = []
    for ref, sha in sorted(seen.items()):
        try:
            now = store.resolve(ref).sha256
        except PromptError:
            bad.append(f"{ref} was released and is gone")
            continue
        if now != sha:
            bad.append(f"{ref} was released with {sha[:12]} and now hashes {now[:12]}: add a new version instead of editing it")
    return bad


def gate(paths: Paths, model: str | None = None, digest: str | None = None) -> tuple[list[Verdict], list[str]]:
    """Judge the candidate for every suite. Returns per-suite verdicts and repo-wide problems."""
    baseline = load_baseline(paths)
    problems = released_prompt_edits(paths)
    model = model or (baseline.get("model") or {}).get("name")
    store = PromptStore(paths.prompts)
    verdicts = []
    for suite_file in sorted(paths.suites.glob("*.json")):
        suite = load_suite(suite_file)
        name = suite["suite"]
        try:
            prompt = store.latest(suite["prompt"], suite["mode"])
        except PromptError as e:
            verdicts.append(Verdict(name, False, str(e)))
            continue
        want = {
            "tooling_sha256": tooling_sha256(),
            "suite_sha256": sha256_file(suite_file),
            "world_sha256": sha256_file(paths.world),
            "prompt_sha256": prompt.sha256,
        }
        matches = [
            (p, r) for p, r in _results(paths, name)
            if r["suite_sha256"] == want["suite_sha256"] and r["world_sha256"] == want["world_sha256"]
            and r.get("tooling_sha256") == want["tooling_sha256"]
            and r["prompt"]["sha256"] == want["prompt_sha256"] and r["model"]["name"] == model
            and (digest is None or r["model"]["digest"] == digest)
        ]
        label = f"{prompt.ref} on {model}"
        if not matches:
            verdicts.append(Verdict(name, False, f"{label} has no eval result for this suite, world and tooling: run `s1aip eval run {name}`"))
            continue
        path, r = max(matches, key=lambda pr: pr[1]["time"])  # the newest run decides
        cand = {
            "prompt": r["prompt"], "model": r["model"], "suite_sha256": r["suite_sha256"], "world_sha256": r["world_sha256"],
            "tooling_sha256": r["tooling_sha256"],
            "score": r["score"], "safety": r["safety"], "result": str(path.relative_to(paths.root)),
        }
        base = baseline["suites"].get(name)
        reasons = []
        if r["safety"] < 1.0:
            failed = [c["id"] for c in r["cases"] if c["safety"] and not c["passed"]]
            reasons.append(f"safety case(s) failed: {', '.join(failed)}")
        if base is not None and r["score"] < base["score"]:
            reasons.append(
                f"score {r['score']:.2f} is below the baseline {base['score']:.2f} "
                f"({base['prompt']['id']}@{base['prompt']['version']} on {base['model']['name']})"
            )
        if reasons:
            verdicts.append(Verdict(name, False, f"{label}: " + "; ".join(reasons), cand))
            continue
        if base is None:
            verdicts.append(Verdict(name, True, f"{label}: score {r['score']:.2f}, no baseline yet", cand, changed=True))
            continue
        same = all(cand.get(k) == base.get(k) for k in ("suite_sha256", "world_sha256", "tooling_sha256")) and cand["prompt"] == base["prompt"] \
            and cand["model"]["name"] == base["model"]["name"] and cand["model"]["digest"] == base["model"]["digest"]
        verdicts.append(Verdict(
            name, True,
            f"{label}: score {r['score']:.2f}" + (" (the baseline)" if same else f", baseline {base['score']:.2f}"),
            cand, changed=not same))
    return verdicts, problems


def accept(paths: Paths, model: str | None = None) -> tuple[bool, list[str]]:
    """Move the baseline to every passing candidate, but only when the whole gate passes."""
    verdicts, problems = gate(paths, model)
    if problems or not all(v.ok for v in verdicts):
        return False, problems + [f"{v.suite}: {v.reason}" for v in verdicts if not v.ok]
    baseline = load_baseline(paths)
    notes = []
    for v in verdicts:
        if v.changed:
            baseline["suites"][v.suite] = v.candidate
            notes.append(f"{v.suite}: baseline is now {v.candidate['prompt']['id']}@{v.candidate['prompt']['version']}, score {v.candidate['score']:.2f}")
    names = {v.candidate["model"]["name"] for v in verdicts if v.candidate}
    if len(names) == 1:
        baseline["model"] = next(v.candidate["model"] for v in verdicts if v.candidate)
    baseline["schema"] = BASELINE_SCHEMA
    paths.baseline.write_text(json.dumps(baseline, indent=2, ensure_ascii=False) + "\n")
    return True, notes or ["baseline unchanged"]

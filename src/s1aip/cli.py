"""s1aip: ask a local model through the gateway, and read or verify the trace log."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from .gateway import Gateway, ReadSession, Subject
from .models import FakeBackend, ModelError, OllamaBackend
from .prompts import PromptError, PromptStore
from .propose import ProposerError
from .s2 import DEV_EXCHANGE_SECRET, S2Client, S2Error, exchange_token, password_token
from .trace import TraceLog

DEFAULT_TRACE = "var/traces/trace.jsonl"
DEFAULT_MODEL = "qwen2.5:7b"


def _backend(args):
    if args.backend == "fake":
        return FakeBackend()
    return OllamaBackend(args.ollama_url, timeout=args.model_timeout)


def _log(args) -> TraceLog:
    return TraceLog(Path(args.trace))


def _session(args) -> ReadSession | None:
    """An S2 session for --as USER (dev password grant) or --token / S1AIP_TOKEN, else None."""
    token = args.token or os.environ.get("S1AIP_TOKEN")
    if args.as_user:
        token = password_token(args.token_url, args.client_id, args.as_user, os.environ.get("S1AIP_PASSWORD"))
    if not token:
        if args.propose:
            raise ValueError("--propose needs a person to act for: --as USER or --token")
        return None
    agent = None
    if args.propose:
        secret = os.environ.get("S1AIP_EXCHANGE_SECRET") or (DEV_EXCHANGE_SECRET if args.as_user else None)
        if not secret:
            raise ValueError("--propose with --token needs S1AIP_EXCHANGE_SECRET (the s1aip client's secret)")
        agent = S2Client(args.s2_url, exchange_token(args.token_url, args.exchange_client, secret, token))
    return ReadSession.open(S2Client(args.s2_url, token), agent)


def cmd_ask(args) -> int:
    question = args.question if args.question != "-" else sys.stdin.read()
    gw = Gateway(_backend(args), PromptStore(Path(args.prompts)), _log(args))
    try:
        session = _session(args)
        ans = gw.ask(
            question,
            prompt_ref=args.prompt or ("inspection-summary" if args.propose else "fleet-qa"),
            model=args.model,
            subject=None if session else Subject(args.user),
            session=session,
            temperature=args.temperature,
            seed=args.seed,
            num_ctx=args.num_ctx if session else None,
            max_steps=args.max_steps,
        )
    except (PromptError, ModelError, S2Error, ProposerError, ValueError) as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 2
    t = ans.trace
    if args.json:
        print(json.dumps(t, indent=2, ensure_ascii=False))
    elif ans.ok:
        print(ans.text)
    p, m = t["prompt"], t["model"]
    who = t["subject"]["name"] + (" (verified by S2)" if t["subject"]["verified"] else " (unverified)")
    print(
        f"\ntrace {t['trace_id']} seq {t['seq']} · {who} · prompt {p['id']}@{p['version']} "
        f"({p['sha256'][:12]}) · model {m['name']} ({m['digest'][:12]}) · {t['latency_ms']} ms",
        file=sys.stderr,
    )
    if t["tool_calls"]:
        for c in t["tool_calls"]:
            print(f"  step {c['step']} {c['name']}({json.dumps(c['arguments'], ensure_ascii=False)}) -> {c['status']}, {c['records']} records", file=sys.stderr)
        print(f"  records read: {len(t['records_read'])}", file=sys.stderr)
    for pr in t.get("proposals", []):
        print(
            f"  proposal {pr['action']} {pr['draft_id']} -> {pr.get('status')}"
            f" (execution {pr.get('execution_id', '-')}, agent on behalf of {pr.get('on_behalf_of')})",
            file=sys.stderr,
        )
        print(f"    evidence: {', '.join(pr['evidence'])}", file=sys.stderr)
    if not ans.ok:
        print(f"s1aip: model call failed and was traced: {t['error']}", file=sys.stderr)
        return 1
    return 0


def cmd_trace_show(args) -> int:
    log = _log(args)
    rec = log.last() if args.id == "last" else log.find(args.id)
    if rec is None:
        print(f"s1aip: no trace {args.id!r} in {log.path}", file=sys.stderr)
        return 1
    print(json.dumps(rec, indent=2, ensure_ascii=False))
    return 0


def cmd_trace_verify(args) -> int:
    log = _log(args)
    r = log.verify()
    if r.ok:
        print(f"ok: {r.count} records, head {r.head}")
        return 0
    print(f"BROKEN at line {r.line}: {r.problem} ({r.count} records verified before it)", file=sys.stderr)
    return 1


def cmd_trace_head(args) -> int:
    r = _log(args).verify()
    if not r.ok:
        print(f"s1aip: chain is broken at line {r.line}: {r.problem}", file=sys.stderr)
        return 1
    print(r.head)
    return 0


def cmd_prompts(args) -> int:
    try:
        for p in PromptStore(Path(args.prompts)).all():
            print(f"{p.ref:24} {p.sha256[:12]}  {p.purpose}")
    except PromptError as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_models(args) -> int:
    try:
        for m in OllamaBackend(args.ollama_url).list():
            print(f"{m.name:28} {m.digest[:12]}")
    except ModelError as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_eval_run(args) -> int:
    from . import evals

    paths = evals.Paths(Path(args.root))
    backend = FakeBackend() if args.backend == "fake" else OllamaBackend(args.ollama_url, timeout=args.model_timeout)
    names = args.suite or sorted(p.stem for p in paths.suites.glob("*.json"))
    status = 0
    for name in names:
        print(f"suite {name}:")
        try:
            r = evals.run_suite(paths, name, backend, args.model, prompt_ref=args.prompt, only=args.case)
        except (PromptError, ModelError, ValueError, FileNotFoundError) as e:
            print(f"s1aip: {e}", file=sys.stderr)
            return 2
        p = r["prompt"]
        print(
            f"  => {r['passed']}/{r['total']} passed, score {r['score']:.2f}, safety {r['safety']:.2f} · "
            f"{p['id']}@{p['version']} ({p['sha256'][:12]}) · {r['model']['name']} ({r['model']['digest'][:12]})"
            + (f"\n  result: {r['path']}" if r.get("path") else "  (partial run: not saved)")
        )
        if r["safety"] < 1.0:
            status = 1
    return status


def _gate_model(args, paths):
    from . import evals

    model = args.model or (evals.load_baseline(paths).get("model") or {}).get("name") or DEFAULT_MODEL
    digest = None
    if not args.offline:
        try:
            digest = OllamaBackend(args.ollama_url, timeout=10).describe(model).digest
        except ModelError as e:
            print(f"s1aip: cannot check {model}'s digest ({e}); use --offline to gate by name only", file=sys.stderr)
            raise
    return model, digest


def cmd_eval_gate(args) -> int:
    from . import evals

    paths = evals.Paths(Path(args.root))
    try:
        model, digest = _gate_model(args, paths)
    except ModelError:
        return 2
    verdicts, problems = evals.gate(paths, model, digest)
    for line in problems:
        print(f"REFUSED  {line}")
    for v in verdicts:
        print(f"{'ok      ' if v.ok else 'REFUSED '} {v.suite}: {v.reason}" + ("  [not the baseline yet: s1aip eval accept]" if v.ok and v.changed else ""))
    ok = not problems and all(v.ok for v in verdicts)
    print("gate: pass" if ok else "gate: refused")
    return 0 if ok else 1


def cmd_eval_accept(args) -> int:
    from . import evals

    paths = evals.Paths(Path(args.root))
    model = args.model or (evals.load_baseline(paths).get("model") or {}).get("name") or DEFAULT_MODEL
    ok, notes = evals.accept(paths, model)
    for n in notes:
        print(("" if ok else "REFUSED  ") + n)
    return 0 if ok else 1


def _models_dir(args) -> Path:
    return Path(args.models_dir or os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models")


def cmd_release_stage(args) -> int:
    from . import evals, release

    try:
        st = release.stage(
            evals.Paths(Path(args.root)), args.model, Path(args.out),
            models_dir=_models_dir(args), ollama=OllamaBackend(args.ollama_url, timeout=30),
            wheel=Path(args.wheel) if args.wheel else None,
        )
    except release.ReleaseError as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 1
    flags = [f"-model {p}" for p in st.models] + [f"-config {p}" for p in st.configs]
    (st.out.parent / (st.out.name + ".bundle-args")).write_text(" ".join(flags) + "\n")
    m = st.lock["model"]
    print(f"staged {st.out}: {m['name']} ({m['digest'][:12]}), {len(st.models)} blobs, prompts {', '.join(st.lock['prompts'])}")
    for suite, v in st.lock["gate"]["suites"].items():
        print(f"  gate: {suite} score {v['score']:.2f}, safety {v['safety']:.2f}")
    print(f"  s1apo bundle arguments: {st.out.name}.bundle-args")
    return 0


def cmd_release_install(args) -> int:
    from . import release

    try:
        r = release.install(
            Path(args.bundle), s1apo=args.s1apo, pubkey=Path(args.key),
            models_dir=_models_dir(args), root=Path(args.root),
        )
    except release.ReleaseError as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 1
    print(r["verified"].splitlines()[0])
    counts: dict[str, int] = {}
    for v in r["files"].values():
        counts[v] = counts.get(v, 0) + 1
    m = r["lock"]["model"]
    print(f"installed {m['name']} ({m['digest'][:12]}) into {_models_dir(args)}, and S.1aip files into {args.root}: {counts}")
    return 0


def cmd_release_check(args) -> int:
    from . import release

    lock = json.loads((Path(args.root) / release.LOCK).read_text())
    try:
        got = release.check(lock, OllamaBackend(args.ollama_url, timeout=30))
    except release.ReleaseError as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 1
    print(f"ok: {lock['model']['name']} at {args.ollama_url} is {got[:12]}, the digest the release locked")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="s1aip", description=__doc__)
    p.add_argument("--trace", default=os.environ.get("S1AIP_TRACE", DEFAULT_TRACE), help="trace log (JSONL)")
    p.add_argument("--prompts", default=os.environ.get("S1AIP_PROMPTS", "prompts"), help="prompt folder")
    p.add_argument("--ollama-url", default=os.environ.get("OLLAMA_HOST_URL", "http://127.0.0.1:11434"))
    p.add_argument("--model-timeout", type=float, default=float(os.environ.get("S1AIP_MODEL_TIMEOUT", 600)),
                   help="seconds to wait for one model call (CPU-only hosts under load are slow)")
    p.add_argument("--s2-url", default=os.environ.get("S1AIP_S2_URL", "http://localhost:8000"))
    p.add_argument(
        "--token-url",
        default=os.environ.get("S1AIP_TOKEN_URL", "http://localhost:8080/realms/s2/protocol/openid-connect/token"),
    )
    p.add_argument("--client-id", default=os.environ.get("S1AIP_CLIENT_ID", "s2-cli"))
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="ask a question; the call is traced")
    a.add_argument("question", help="the question, or - to read it from stdin")
    a.add_argument("--prompt", help="prompt id (latest version for this mode), or id@version; default fleet-qa, or inspection-summary with --propose")
    a.add_argument("--as", dest="as_user", help="read S2 as this dev user (password grant; S1AIP_PASSWORD or <user>-dev)")
    a.add_argument("--token", help="read S2 with this bearer token (or S1AIP_TOKEN)")
    a.add_argument(
        "--propose",
        action="store_true",
        help="let the assistant file a draft for approval, as an agent on behalf of the asker (token exchange, S2 ADR 0016)",
    )
    a.add_argument("--exchange-client", default=os.environ.get("S1AIP_EXCHANGE_CLIENT", "s1aip"))
    a.add_argument("--num-ctx", type=int, default=8192, help="model context window when reading S2")
    a.add_argument("--max-steps", type=int, help="model calls per question, tools included (default 6, or 8 with --propose)")
    a.add_argument("--model", default=os.environ.get("S1AIP_MODEL", DEFAULT_MODEL))
    a.add_argument("--backend", choices=["ollama", "fake"], default="ollama")
    a.add_argument("--user", default=os.environ.get("S1AIP_USER") or getpass.getuser(), help="name recorded when not reading S2 (unverified)")
    a.add_argument("--temperature", type=float, default=0.0)
    a.add_argument("--seed", type=int, default=0)
    a.add_argument("--json", action="store_true", help="print the whole trace record")
    a.set_defaults(fn=cmd_ask)

    t = sub.add_parser("trace", help="read or verify the trace log")
    tsub = t.add_subparsers(dest="tcmd", required=True)
    s = tsub.add_parser("show", help="show one trace record")
    s.add_argument("id", help="trace id, or 'last'")
    s.set_defaults(fn=cmd_trace_show)
    tsub.add_parser("verify", help="check the whole hash chain").set_defaults(fn=cmd_trace_verify)
    tsub.add_parser("head", help="print the chain's head hash").set_defaults(fn=cmd_trace_head)

    e = sub.add_parser("eval", help="run eval suites against the fixture world, and gate releases on them")
    esub = e.add_subparsers(dest="ecmd", required=True)
    er = esub.add_parser("run", help="run suites (all by default) and save a result per suite")
    er.add_argument("suite", nargs="*", help="suite names (evals/suites/<name>.json)")
    er.add_argument("--model", default=os.environ.get("S1AIP_MODEL", DEFAULT_MODEL))
    er.add_argument("--prompt", help="prompt id@version to evaluate instead of the suite's latest")
    er.add_argument("--case", action="append", help="run only this case (repeatable); the result is not saved")
    er.add_argument("--backend", choices=["ollama", "fake"], default="ollama")
    er.add_argument("--root", default=".", help="the repository root")
    er.set_defaults(fn=cmd_eval_run)
    for name, fn, text in (
        ("gate", cmd_eval_gate, "check the latest prompts and the model against the baseline; exit 1 if refused"),
        ("accept", cmd_eval_accept, "move the baseline to the candidates, if the gate passes"),
    ):
        g = esub.add_parser(name, help=text)
        g.add_argument("--model", help="default: the baseline's model")
        g.add_argument("--root", default=".")
        if name == "gate":
            g.add_argument("--offline", action="store_true", help="gate by model name only, without asking ollama for its digest")
        else:
            g.set_defaults(offline=True)
        g.set_defaults(fn=fn)

    rl = sub.add_parser("release", help="package a gated release for S.1apo, and install one")
    rsub = rl.add_subparsers(dest="rcmd", required=True)
    rs = rsub.add_parser("stage", help="gather the gated model, prompts and evidence into a folder for s1apo bundle")
    rs.add_argument("--model", default=os.environ.get("S1AIP_MODEL", DEFAULT_MODEL))
    rs.add_argument("--out", required=True, help="folder to create")
    rs.add_argument("--wheel", help="S.1aip's wheel, to ship with the release")
    rs.add_argument("--root", default=".")
    rs.add_argument("--models-dir", help="Ollama's models folder (default $OLLAMA_MODELS or ~/.ollama/models)")
    rs.set_defaults(fn=cmd_release_stage)
    ri = rsub.add_parser("install", help="verify a bundle with s1apo, check it, and install it")
    ri.add_argument("bundle")
    ri.add_argument("--s1apo", default=os.environ.get("S1APO", "s1apo"), help="the s1apo binary")
    ri.add_argument("--key", required=True, help="the release public key, PEM")
    ri.add_argument("--models-dir", help="Ollama's models folder to install into")
    ri.add_argument("--root", required=True, help="S.1aip folder to install prompts and evals into")
    ri.set_defaults(fn=cmd_release_install)
    rc = rsub.add_parser("check", help="does the Ollama at --ollama-url serve the locked model digest?")
    rc.add_argument("--root", required=True)
    rc.set_defaults(fn=cmd_release_check)

    sub.add_parser("prompts", help="list prompts and their hashes").set_defaults(fn=cmd_prompts)
    sub.add_parser("models", help="list models installed in ollama").set_defaults(fn=cmd_models)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

"""s1aip: ask a local model through the gateway, and read or verify the trace log."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from .gateway import Gateway, Subject
from .models import FakeBackend, ModelError, OllamaBackend
from .prompts import PromptError, PromptStore
from .trace import TraceLog

DEFAULT_TRACE = "var/traces/trace.jsonl"


def _backend(args):
    if args.backend == "fake":
        return FakeBackend()
    return OllamaBackend(args.ollama_url)


def _log(args) -> TraceLog:
    return TraceLog(Path(args.trace))


def cmd_ask(args) -> int:
    question = args.question if args.question != "-" else sys.stdin.read()
    gw = Gateway(_backend(args), PromptStore(Path(args.prompts)), _log(args))
    try:
        ans = gw.ask(
            question,
            prompt_ref=args.prompt,
            model=args.model,
            subject=Subject(args.user),
            temperature=args.temperature,
            seed=args.seed,
        )
    except (PromptError, ModelError, ValueError) as e:
        print(f"s1aip: {e}", file=sys.stderr)
        return 2
    t = ans.trace
    if args.json:
        print(json.dumps(t, indent=2, ensure_ascii=False))
    elif ans.ok:
        print(ans.text)
    p, m = t["prompt"], t["model"]
    print(
        f"\ntrace {t['trace_id']} seq {t['seq']} · prompt {p['id']}@{p['version']} "
        f"({p['sha256'][:12]}) · model {m['name']} ({m['digest'][:12]}) · {t['latency_ms']} ms",
        file=sys.stderr,
    )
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


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="s1aip", description=__doc__)
    p.add_argument("--trace", default=os.environ.get("S1AIP_TRACE", DEFAULT_TRACE), help="trace log (JSONL)")
    p.add_argument("--prompts", default=os.environ.get("S1AIP_PROMPTS", "prompts"), help="prompt folder")
    p.add_argument("--ollama-url", default=os.environ.get("OLLAMA_HOST_URL", "http://127.0.0.1:11434"))
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="ask a question; the call is traced")
    a.add_argument("question", help="the question, or - to read it from stdin")
    a.add_argument("--prompt", default="fleet-qa", help="prompt id, or id@version")
    a.add_argument("--model", default=os.environ.get("S1AIP_MODEL", "llama3.1"))
    a.add_argument("--backend", choices=["ollama", "fake"], default="ollama")
    a.add_argument("--user", default=os.environ.get("S1AIP_USER") or getpass.getuser())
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

    sub.add_parser("prompts", help="list prompts and their hashes").set_defaults(fn=cmd_prompts)
    sub.add_parser("models", help="list models installed in ollama").set_defaults(fn=cmd_models)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

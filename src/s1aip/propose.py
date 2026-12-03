"""Proposals: the assistant drafts, a second person decides (A2).

A proposal is filed with an agent token obtained by exchanging the asker's own
token (S2 ADR 0016): the same person and roles, marked s2_actor_type=agent and
s2_on_behalf_of=<asker>. S2 then lets it apply only propose-only actions that
need approval, wants a rationale, and refuses approval by the asker.

The model writes the title, summary and findings, and says which records it
relied on. The gateway decides everything else:

- the mission and every piece of evidence must be records read in this
  conversation; the gateway pins each to the version it read;
- the draft's key, trace id, model and prompt are filled in by the gateway;
- the rationale an approver sees is written by the gateway, not the model;
- one proposal per question, and a retry files nothing new (the trace id is
  the idempotency key).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .ontology import Actions, ContractError, Transport
from .s2 import Identity, S2Client, S2Error
from .tools import ToolResult, _check
from .trace import canonical

ACTION = "fileInspectionSummary"
TOOL = "propose_inspection_summary"
_REF = re.compile(r"^\(?\s*([A-Za-z][A-Za-z0-9]*)\s*[/: ]\s*([^@)\s]+)(?:@v?\d+)?\s*\)?$")


class ProposerError(Exception):
    pass


@dataclass
class DraftContext:
    """What the gateway knows about this question, for the proposal it may file."""

    trace_id: str
    asker: str
    model_label: str
    prompt_label: str
    read: dict[tuple[str, str], int | None] = field(default_factory=dict)
    proposals: list[dict] = field(default_factory=list)

    def note_read(self, record: dict) -> None:
        if "series" in record:
            self.read.setdefault((record["object_type"], record["primary_key"]), None)
        else:
            self.read[(record["object_type"], record["primary_key"])] = record.get("version")


def parse_ref(ref: str) -> tuple[str, str] | None:
    """'InspectionMission/MIS-1', 'InspectionMission MIS-1' or '(WorkOrder WO-1@v2)' -> (type, key)."""
    m = _REF.match(ref.strip())
    return (m.group(1), m.group(2)) if m else None


def pinned(otype: str, key: str, version: int | None) -> str:
    return f"{otype}/{key}" + (f"@v{version}" if version is not None else "")


class Proposer:
    PARAMETERS = {
        "type": "object",
        "properties": {
            "mission_id": {"type": "string", "description": "The InspectionMission key; read it first"},
            "title": {"type": "string", "minLength": 5, "maxLength": 200},
            "summary": {"type": "string", "minLength": 20, "maxLength": 4000,
                        "description": "What was inspected, what was found, what follows. Facts from the records only."},
            "findings": {"type": "array", "maxItems": 20, "items": {"type": "string", "minLength": 3, "maxLength": 500},
                         "description": "One line per finding"},
            "evidence": {"type": "array", "minItems": 1, "maxItems": 50, "items": {"type": "string", "minLength": 3},
                         "description": "Records the summary rests on, as Type/key, e.g. WorkOrder/WO-7. Each must have been read."},
        },
        "required": ["mission_id", "title", "summary", "evidence"],
    }

    def __init__(self, agent: S2Client, identity: Identity):
        self.agent = agent
        self.identity = identity
        # Typed from S2's packs (s2-codegen, `make ontology-client`): a renamed or newly
        # required parameter fails the type check and the tests, not a proposal in the field.
        transport: Transport = agent
        self.actions = Actions(transport)

    @classmethod
    def open(cls, agent: S2Client, asker: Identity) -> Proposer:
        """Check the agent token is what ADR 0016 promises, and that S2 offers the action."""
        me = agent.me()
        if me.actor_type != "agent":
            raise ProposerError(f"the exchanged token is a {me.actor_type!r} token, not an agent's")
        if me.subject != asker.subject or me.on_behalf_of not in (asker.username, asker.subject):
            raise ProposerError("the agent token does not act for the person who asked")
        actions = {a["api_name"]: a for a in agent.action_types()}
        a = actions.get(ACTION)
        if a is None:
            raise ProposerError(f"S2 has no action {ACTION} (apply ontologies/inspection-drafts/pack.json)")
        if a.get("agent_access") != "propose" or not a.get("requires_approval"):
            raise ProposerError(f"{ACTION} must be propose-only and need approval")
        return cls(agent, me)

    def spec(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": TOOL,
                "description": "File a draft inspection summary for a second person to approve. Read the mission and the "
                "records you cite first. It is not accepted until approved.",
                "parameters": self.PARAMETERS,
            },
        }

    def call(self, ctx: DraftContext, args) -> tuple[ToolResult, dict | None]:
        """File the draft. Returns the tool result, and the proposal record for the trace (None if nothing was sent)."""
        if any(p.get("status") == "pending_approval" for p in ctx.proposals):
            return ToolResult("bad_arguments", "A summary was already filed for this question. Tell the asker it awaits approval."), None
        if not isinstance(args, dict):
            return ToolResult("bad_arguments", "Arguments must be an object."), None
        problem = _check(self.PARAMETERS, args)
        if problem:
            return ToolResult("bad_arguments", problem), None

        mission = ("InspectionMission", args["mission_id"])
        if mission not in ctx.read:
            return ToolResult("bad_arguments", f"Read InspectionMission {args['mission_id']} with get_object before filing."), None

        cited: list[tuple[str, str]] = [mission]
        unread, unparsed = [], []
        for ref in args["evidence"]:
            parsed = parse_ref(ref)
            if parsed is None:
                unparsed.append(ref)
            elif parsed not in ctx.read:
                unread.append(f"{parsed[0]}/{parsed[1]}")
            elif parsed not in cited:
                cited.append(parsed)
        if unparsed or unread:
            have = ", ".join(f"{t}/{k}" for t, k in ctx.read) or "none"
            msg = []
            if unparsed:
                msg.append(f"Write evidence as Type/key; could not read {', '.join(map(repr, unparsed))}.")
            if unread:
                msg.append(f"Not read in this conversation: {', '.join(unread)}.")
            return ToolResult("bad_arguments", " ".join(msg) + f" Records read: {have}."), None

        evidence = [pinned(t, k, ctx.read[(t, k)]) for t, k in cited]
        draft_id = f"SUM-{ctx.trace_id}"
        params = {
            "draftId": draft_id,
            "missionId": args["mission_id"],
            "title": args["title"],
            "summary": args["summary"],
            "findings": list(args.get("findings") or []),
            "evidence": evidence,
            "draftTraceId": ctx.trace_id,
            "draftModel": ctx.model_label,
            "draftPrompt": ctx.prompt_label,
        }
        rationale = (
            f"Drafted by S.1aip for {ctx.asker}, from records read under their permissions "
            f"(trace {ctx.trace_id}; model {ctx.model_label}; prompt {ctx.prompt_label}). "
            f"Evidence: {', '.join(evidence)}. "
            "The summary is model-written: check it against the evidence before approving."
        )[:4000]
        record: dict = {
            "action": ACTION,
            "draft_id": draft_id,
            "evidence": evidence,
            "parameters_sha256": hashlib.sha256(canonical(params)).hexdigest(),
            "on_behalf_of": self.identity.on_behalf_of,
        }
        try:
            ex = self.actions.file_inspection_summary(
                draft_id=draft_id,
                mission_id=args["mission_id"],
                title=args["title"],
                summary=args["summary"],
                findings=params["findings"],
                evidence=evidence,
                draft_trace_id=ctx.trace_id,
                draft_model=ctx.model_label,
                draft_prompt=ctx.prompt_label,
                rationale=rationale,
                idempotency_key=ctx.trace_id,
            )
        except S2Error as e:
            record.update(status="refused", http_status=e.status, error=e.message)
            status = "denied" if e.status in (401, 403) else "error"
            return ToolResult(status, f"S2 refused the proposal: {e.message}", http_status=e.status), record
        except ContractError as e:
            # S2 answered, but not as the packs this client was built from say it should.
            record.update(status="error", error=f"contract: {e}")
            return ToolResult("error", "S2's answer did not match the ontology this assistant was built for."), record
        record.update(status=ex.status, execution_id=ex.id, actor_type=ex.actor_type)
        return (
            ToolResult(
                "ok",
                {
                    "filed": True,
                    "status": ex.status,
                    "execution_id": ex.id,
                    "draft_id": draft_id,
                    "evidence": evidence,
                    "note": "Filed for approval. It is not accepted until a second person approves it in S2 Approvals.",
                },
            ),
            record,
        )


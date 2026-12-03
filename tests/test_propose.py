"""A2: drafts filed for approval, with the rules the gateway, not the model, enforces."""

import hashlib

import pytest

from conftest import REPO
from fakes import ACTIONS, FakeS2
from s1aip.gateway import Gateway, ReadSession
from s1aip.models import Completion, FakeBackend
from s1aip.prompts import PromptError, PromptStore
from s1aip.propose import DraftContext, Proposer, ProposerError, parse_ref
from s1aip.trace import canonical


def call(name, **args):
    return {"name": name, "arguments": args}


READ_MISSION = call("get_object", object_type="InspectionMission", key="MIS-1")
READ_WO = call("follow_link", object_type="InspectionMission", key="MIS-1", link="workOrders")


def draft(**over):
    args = {
        "mission_id": "MIS-1",
        "title": "Substation survey summary",
        "summary": "The survey found one hotspot on transformer T2, recorded as a work order.",
        "findings": ["Hotspot on T2 (WorkOrder WO-1)"],
        "evidence": ["InspectionMission/MIS-1", "WorkOrder/WO-1"],
    }
    args.update(over)
    return call("propose_inspection_summary", **args)


def run(log, script, user="operator", **s2):
    agent = FakeS2(user, agent=True, **s2)
    session = ReadSession.open(FakeS2(user), agent)
    backend = FakeBackend(script=script)
    g = Gateway(backend, PromptStore(REPO / "prompts"), log)
    ans = g.ask("Draft the summary for MIS-1", prompt_ref="inspection-summary", model="m", session=session)
    return ans, agent, backend


def test_a_draft_lands_pending_approval_as_an_agent_on_behalf_of_the_asker(log):
    ans, agent, _ = run(log, [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[READ_WO]),
                              Completion("", tool_calls=[draft()]), Completion("Filed; it awaits approval.")])
    t = ans.trace
    assert ans.ok and t["prompt"]["id"] == "inspection-summary"
    assert t["acting_as"] == {"actor_type": "agent", "on_behalf_of": "operator", "via": "token exchange"}
    [p] = t["proposals"]
    assert p["status"] == "pending_approval" and p["execution_id"] == "ex-1" and p["on_behalf_of"] == "operator"
    assert p["evidence"] == ["InspectionMission/MIS-1@v3", "WorkOrder/WO-1@v3"]
    assert p["draft_id"] == f"SUM-{t['trace_id']}"

    [sent] = agent.applied
    params = sent["parameters"]
    assert sent["key"] == t["trace_id"]  # a retry files nothing new
    assert params["draftTraceId"] == t["trace_id"] and params["draftModel"].startswith("m@")
    assert params["draftPrompt"].startswith("inspection-summary@1#")
    assert params["evidence"] == p["evidence"]
    # The approver reads the gateway's rationale, not the model's.
    assert sent["rationale"].startswith("Drafted by S.1aip for operator") and "WorkOrder/WO-1@v3" in sent["rationale"]
    assert log.verify().ok


def test_the_model_cannot_set_the_gateways_fields(log):
    sneaky = draft(draftTraceId="forged", draftId="SUM-FORGED")
    ans, agent, _ = run(log, [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[sneaky]), Completion("x")])
    assert agent.applied == [] and ans.trace["proposals"] == []
    assert ans.trace["tool_calls"][-1]["status"] == "bad_arguments"


def test_evidence_must_have_been_read(log):
    ans, agent, backend = run(log, [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[draft()]), Completion("x")])
    assert agent.applied == []
    told = backend.calls[-1][1][-1]["content"]
    assert "Not read in this conversation: WorkOrder/WO-1" in told and "InspectionMission/MIS-1" in told


def test_the_mission_must_have_been_read(log):
    ans, agent, _ = run(log, [Completion("", tool_calls=[draft(evidence=["InspectionMission/MIS-1"])]), Completion("x")])
    assert agent.applied == []
    assert ans.trace["tool_calls"][0]["status"] == "bad_arguments"


def test_one_proposal_per_question(log):
    ans, agent, _ = run(
        log,
        [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[READ_WO]),
         Completion("", tool_calls=[draft()]), Completion("", tool_calls=[draft(title="Second try summary")]), Completion("x")],
    )
    assert len(agent.applied) == 1 and len(ans.trace["proposals"]) == 1
    assert ans.trace["tool_calls"][-1]["status"] == "bad_arguments"


def test_mission_is_always_in_evidence_and_duplicates_collapse(log):
    ans, agent, _ = run(
        log,
        [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[READ_WO]),
         Completion("", tool_calls=[draft(evidence=["WorkOrder WO-1", "(WorkOrder/WO-1@v2)"])]), Completion("x")],
    )
    assert agent.applied[0]["parameters"]["evidence"] == ["InspectionMission/MIS-1@v3", "WorkOrder/WO-1@v3"]


def test_s2_refusal_is_traced_and_told(log):
    ans, agent, backend = run(
        log,
        [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[draft(evidence=["InspectionMission/MIS-1"])]), Completion("x")],
        refuse=(403, "action denied by policy"),
    )
    [p] = ans.trace["proposals"]
    assert (p["status"], p["http_status"]) == ("refused", 403)
    assert "S2 refused" in backend.calls[-1][1][-1]["content"]


def test_the_parameters_sent_are_the_ones_traced(log):
    # The typed call must send exactly the parameters whose hash the trace keeps.
    ans, agent, _ = run(log, [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[READ_WO]),
                              Completion("", tool_calls=[draft()]), Completion("x")])
    [sent] = agent.applied
    [p] = ans.trace["proposals"]
    assert hashlib.sha256(canonical(sent["parameters"])).hexdigest() == p["parameters_sha256"]
    assert sent["parameters"]["findings"] == ["Hotspot on T2 (WorkOrder WO-1)"]


def test_a_reply_outside_the_contract_is_an_error_not_a_filing(log, monkeypatch):
    # S2 answers with a status the packs' client does not know: drift, reported as such.
    original = FakeS2.apply_action

    def drifted(self, *a, **kw):
        return {**original(self, *a, **kw), "status": "queued"}

    monkeypatch.setattr(FakeS2, "apply_action", drifted)
    ans, _, backend = run(log, [Completion("", tool_calls=[READ_MISSION]), Completion("", tool_calls=[READ_WO]),
                                Completion("", tool_calls=[draft()]), Completion("x")])
    [p] = ans.trace["proposals"]
    assert p["status"] == "error" and p["error"].startswith("contract:")
    assert "did not match the ontology" in backend.calls[-1][1][-1]["content"]


def test_proposer_checks_the_exchanged_token():
    asker = FakeS2("operator").me()
    with pytest.raises(ProposerError, match="not an agent"):
        Proposer.open(FakeS2("operator", agent=False), asker)
    with pytest.raises(ProposerError, match="does not act for"):
        Proposer.open(FakeS2("auditor", agent=True), asker)
    with pytest.raises(ProposerError, match="has no action"):
        Proposer.open(FakeS2("operator", agent=True, actions=[]), asker)
    loose = [{**ACTIONS[0], "requires_approval": False}]
    with pytest.raises(ProposerError, match="need approval"):
        Proposer.open(FakeS2("operator", agent=True, actions=loose), asker)


def test_prompt_mode_matches_proposals(log):
    session = ReadSession.open(FakeS2("operator"), FakeS2("operator", agent=True))
    g = Gateway(FakeBackend(), PromptStore(REPO / "prompts"), log)
    with pytest.raises(PromptError, match="no version of prompt 'fleet-qa'"):
        g.ask("q", prompt_ref="fleet-qa", model="m", session=session)
    with pytest.raises(PromptError, match="written for 's2-read'"):
        g.ask("q", prompt_ref="fleet-qa@2", model="m", session=session)


@pytest.mark.parametrize(
    "ref, out",
    [
        ("WorkOrder/WO-1", ("WorkOrder", "WO-1")),
        ("WorkOrder WO-1", ("WorkOrder", "WO-1")),
        ("WorkOrder:WO-1", ("WorkOrder", "WO-1")),
        ("(WorkOrder/WO-1@v2)", ("WorkOrder", "WO-1")),
        ("WorkOrder/WO-1@3", ("WorkOrder", "WO-1")),
        ("the work order", None),
        ("", None),
    ],
)
def test_parse_ref(ref, out):
    assert parse_ref(ref) == out


def test_series_reads_count_as_evidence_without_a_version():
    ctx = DraftContext("t", "u", "m", "p")
    ctx.note_read({"object_type": "CommercialDrone", "primary_key": "D-1", "series": "batteryPct"})
    ctx.note_read({"object_type": "WorkOrder", "primary_key": "WO-1", "version": 2})
    assert ctx.read == {("CommercialDrone", "D-1"): None, ("WorkOrder", "WO-1"): 2}

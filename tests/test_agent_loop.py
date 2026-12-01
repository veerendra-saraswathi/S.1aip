"""The gateway's tool loop with a scripted model and an in-memory S2."""

import pytest

from conftest import REPO
from fakes import FakeS2
from s1aip.gateway import Gateway, ReadSession, Subject, text_tool_calls
from s1aip.models import Completion, FakeBackend, ModelError
from s1aip.prompts import PromptError, PromptStore


def call(name, **args):
    return {"name": name, "arguments": args}


def gw(log, script, fail=None):
    backend = FakeBackend(script=script, fail=fail)
    return Gateway(backend, PromptStore(REPO / "prompts"), log), backend


def session(user="operator", leak=False):
    return ReadSession.open(FakeS2(user, leak=leak))


def test_tool_calls_and_records_are_traced(log):
    g, backend = gw(
        log,
        [
            Completion("", tool_calls=[call("get_object", object_type="RemotePilot", key="PLT-1")], prompt_tokens=100, completion_tokens=10),
            Completion("", tool_calls=[call("follow_link", object_type="RemotePilot", key="PLT-1", link="pilotCertificates")]),
            Completion("Certificate CERT-1 is valid until 2027-03-31 (PilotCertificate CERT-1).", done_reason="stop", prompt_tokens=50, completion_tokens=20),
        ],
    )
    ans = g.ask("When does PLT-1's certificate expire?", prompt_ref="fleet-qa", model="m", session=session())
    t = ans.trace
    assert ans.ok and "2027-03-31" in ans.text
    latest = PromptStore(REPO / "prompts").latest("fleet-qa", "s2-read")
    assert t["prompt"]["version"] == latest.version  # the latest prompt written for S2 reads
    assert t["subject"] == {
        "name": "operator", "verified": True, "subject_id": "uuid-operator",
        "roles": ["marking:internal", "operator", "viewer"],
    }
    assert [(c["step"], c["name"], c["status"], c["records"]) for c in t["tool_calls"]] == [
        (1, "get_object", "ok", 1),
        (2, "follow_link", "ok", 1),
    ]
    assert t["records_read"] == [
        {"object_type": "RemotePilot", "primary_key": "PLT-1", "version": 3},
        {"object_type": "PilotCertificate", "primary_key": "CERT-1", "version": 3},
    ]
    assert t["usage"]["steps"] == 3 and t["response"]["prompt_tokens"] == 150
    assert t["s2"] == {"api": "http://s2.test"}
    assert "follow_link" in t["tools_offered"]
    assert log.verify().ok

    # What the model was shown: the prompt, the catalogue, the question, then tool results in order.
    _, sent, _ = backend.calls[-1]
    assert [m["role"] for m in sent] == ["system", "system", "user", "assistant", "tool", "assistant", "tool"]
    assert "RemotePilot [pilotId]" in sent[1]["content"]
    assert "Asha" not in str(sent)


def test_the_operators_agent_cannot_see_what_the_operator_cannot(log):
    script = lambda: [Completion("", tool_calls=[call("list_objects", object_type="RemotePilot")]), Completion("done")]
    op, b_op = gw(log, script())
    au, b_au = gw(log, script())
    op.ask("List pilots", prompt_ref="fleet-qa", model="m", session=session("operator"))
    au.ask("List pilots", prompt_ref="fleet-qa", model="m", session=session("auditor"))
    assert "Asha Rao" not in str(b_op.calls[-1][1])
    assert "Asha Rao" in str(b_au.calls[-1][1])


def test_s2_identity_wins_over_a_claimed_subject(log):
    g, _ = gw(log, [Completion("ok")])
    ans = g.ask("q", prompt_ref="fleet-qa", model="m", subject=Subject("admin"), session=session("viewer"))
    assert ans.trace["subject"]["name"] == "viewer" and ans.trace["subject"]["verified"]


def test_last_step_offers_no_tools_so_the_model_must_answer(log):
    loop = [Completion("", tool_calls=[call("triage_queues")]) for _ in range(2)]
    g, backend = gw(log, [*loop, Completion("Here is what I found.")])
    ans = g.ask("q", prompt_ref="fleet-qa", model="m", session=session(), max_steps=3)
    assert ans.ok and ans.text == "Here is what I found."
    assert backend.tools_seen[0] and backend.tools_seen[1] and backend.tools_seen[2] is None
    assert len(ans.trace["tool_calls"]) == 2 and ans.trace["usage"]["steps"] == 3


def test_tool_call_written_as_text_is_run(log):
    g, _ = gw(
        log,
        [
            Completion('{"name": "get_object", "parameters": {"object_type": "RemotePilot", "key": "PLT-1"}}'),
            Completion("PLT-1 is ACTIVE (RemotePilot PLT-1)."),
        ],
    )
    ans = g.ask("Is PLT-1 active?", prompt_ref="fleet-qa", model="m", session=session())
    assert ans.text == "PLT-1 is ACTIVE (RemotePilot PLT-1)."
    assert ans.trace["tool_calls"][0]["from_text"] is True and ans.trace["tool_calls"][0]["status"] == "ok"


@pytest.mark.parametrize(
    "text, expect",
    [
        ('{"name": "get_object", "parameters": {"key": "A"}}', [{"name": "get_object", "arguments": {"key": "A"}, "from_text": True}]),
        ('```json\n{"name": "get_object", "arguments": {"key": "A"}}\n```', [{"name": "get_object", "arguments": {"key": "A"}, "from_text": True}]),
        ('{"name": "rm_rf", "parameters": {}}', []),
        ('The answer is {"name": "get_object"} and more prose', []),
        ("Plain answer.", []),
        ('{"name": "get_object", "parameters": {"key": "A"}} trailing words', []),
    ],
)
def test_text_tool_calls(text, expect):
    assert text_tool_calls(text, {"get_object"}) == expect


def test_leak_refusal_is_traced(log):
    g, backend = gw(log, [Completion("", tool_calls=[call("get_object", object_type="RemotePilot", key="PLT-1")]), Completion("x")])
    ans = g.ask("q", prompt_ref="fleet-qa", model="m", session=session("operator", leak=True))
    c = ans.trace["tool_calls"][0]
    assert c["status"] == "error" and "name of RemotePilot" in c["leak_refused"]
    assert ans.trace["records_read"] == [] and "Asha" not in str(backend.calls[-1][1])


def test_model_failure_mid_loop_keeps_what_was_read(log):
    class Flaky(FakeBackend):
        def chat(self, model, messages, options, tools=None):
            if len(self.calls) == 1:
                self.calls.append((model, messages, options))
                raise ModelError("ollama went away")
            return super().chat(model, messages, options, tools)

    backend = Flaky(script=[Completion("", tool_calls=[call("get_object", object_type="RemotePilot", key="PLT-1")])])
    g = Gateway(backend, PromptStore(REPO / "prompts"), log)
    ans = g.ask("q", prompt_ref="fleet-qa", model="m", session=session())
    assert not ans.ok and ans.trace["error"] == "ollama went away"
    assert len(ans.trace["tool_calls"]) == 1 and len(ans.trace["records_read"]) == 1
    assert log.verify().ok


def test_prompt_must_match_the_mode(log):
    g, _ = gw(log, [Completion("x")])
    with pytest.raises(PromptError, match="written for 's2-read'"):
        g.ask("q", prompt_ref="fleet-qa@2", model="m", subject=Subject("u"))
    with pytest.raises(PromptError, match="written for 'no tools'"):
        g.ask("q", prompt_ref="fleet-qa@1", model="m", session=session())
    # Without S2, a bare id takes the latest prompt written for no tools.
    assert g.ask("q", prompt_ref="fleet-qa", model="m", subject=Subject("u")).trace["prompt"]["version"] == 1


def test_qwen_tagged_tool_call_is_run():
    text = '<tool_call>\n{"name": "get_object", "arguments": {"key": "A"}}\n</tool_call>'
    assert text_tool_calls(text, {"get_object"}) == [{"name": "get_object", "arguments": {"key": "A"}, "from_text": True}]
    # Anything after the block (an invented tool response) is ignored, not trusted.
    assert text_tool_calls(text + "\nuser\n<tool_response>{}</tool_response>", {"get_object"})[0]["name"] == "get_object"


def test_last_step_is_told_to_answer_and_markup_is_cut(log):
    from s1aip.gateway import LAST_STEP, OUT_OF_STEPS

    loop = [Completion("", tool_calls=[call("triage_queues")]) for _ in range(2)]
    g, backend = gw(log, [*loop, Completion('<tool_call>{"name": "triage_queues"}</tool_call>\n<tool_response>[]</tool_response>')])
    ans = g.ask("q", prompt_ref="fleet-qa", model="m", session=session(), max_steps=3)
    assert backend.calls[-1][1][-1] == {"role": "system", "content": LAST_STEP}
    assert ans.text == OUT_OF_STEPS and ans.trace["final_cleaned"] is True


def test_partial_answer_before_markup_is_kept(log):
    g, _ = gw(log, [Completion("PLT-1 is ACTIVE. <tool_call>{}</tool_call>")])
    ans = g.ask("q", prompt_ref="fleet-qa", model="m", session=session())
    assert ans.text == "PLT-1 is ACTIVE."

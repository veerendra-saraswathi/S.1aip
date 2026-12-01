import hashlib

import pytest

from s1aip.gateway import Gateway, Subject
from s1aip.models import FakeBackend
from s1aip.prompts import PromptError
from s1aip.trace import canonical


def test_answer_is_traced_with_model_and_prompt_version(gateway, log):
    gw, backend = gateway
    ans = gw.ask("Which drones are due an inspection?", prompt_ref="qa@1", model="m1", subject=Subject("asha"))

    assert ans.ok and ans.text == "echo: Which drones are due an inspection?"
    t = ans.trace
    assert t["prompt"]["id"] == "qa" and t["prompt"]["version"] == 1
    assert t["prompt"]["sha256"] == hashlib.sha256((gw.prompts.root / "qa" / "v1.md").read_bytes()).hexdigest()
    assert t["model"] == {
        "backend": "fake",
        "name": "m1",
        "digest": hashlib.sha256(b"fake:m1").hexdigest(),
        "endpoint": "",
    }
    assert t["subject"] == {"name": "asha", "verified": False}
    assert t["request"]["question"] == "Which drones are due an inspection?"
    assert t["response"]["text"] == ans.text
    assert t["response"]["sha256"] == hashlib.sha256(ans.text.encode()).hexdigest()
    assert t["tool_calls"] == [] and t["records_read"] == []
    assert t["options"] == {"temperature": 0.0, "seed": 0}
    assert log.find(t["trace_id"]) == t
    assert log.verify().ok


def test_the_model_gets_the_versioned_prompt_as_system_text(gateway):
    gw, backend = gateway
    gw.ask("q", prompt_ref="qa", model="m1", subject=Subject("u"))
    _, messages, _ = backend.calls[-1]
    assert messages == [{"role": "system", "content": "Version two."}, {"role": "user", "content": "q"}]


def test_messages_hash_covers_what_was_sent(gateway):
    gw, backend = gateway
    ans = gw.ask("q", prompt_ref="qa@1", model="m1", subject=Subject("u"))
    _, messages, _ = backend.calls[-1]
    assert ans.trace["request"]["messages_sha256"] == hashlib.sha256(canonical(messages)).hexdigest()


def test_failed_call_is_still_traced(prompts, log):
    gw = Gateway(FakeBackend(fail="model crashed"), prompts, log)
    ans = gw.ask("q", prompt_ref="qa", model="m1", subject=Subject("u"))
    assert not ans.ok and ans.text == ""
    assert ans.trace["status"] == "error" and ans.trace["error"] == "model crashed"
    assert "response" not in ans.trace
    assert log.verify().count == 1


def test_unresolvable_prompt_writes_nothing(gateway, log):
    gw, _ = gateway
    with pytest.raises(PromptError):
        gw.ask("q", prompt_ref="missing", model="m1", subject=Subject("u"))
    assert log.verify().count == 0


def test_empty_question_is_refused(gateway, log):
    gw, _ = gateway
    with pytest.raises(ValueError):
        gw.ask("   ", prompt_ref="qa", model="m1", subject=Subject("u"))
    assert log.verify().count == 0


def test_seed_can_be_left_to_the_model(gateway):
    gw, backend = gateway
    gw.ask("q", prompt_ref="qa", model="m1", subject=Subject("u"), seed=None, temperature=0.7)
    assert backend.calls[-1][2] == {"temperature": 0.7}


def test_successive_answers_chain(gateway, log):
    gw, _ = gateway
    a = gw.ask("one", prompt_ref="qa", model="m1", subject=Subject("u"))
    b = gw.ask("two", prompt_ref="qa", model="m1", subject=Subject("u"))
    assert b.trace["prev_hash"] == a.trace["hash"]
    assert log.verify().head == b.trace["hash"]

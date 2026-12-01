import json

import pytest

from fakes import FakeS2
from s1aip.tools import RESULT_LIMIT, Registry, ToolResult


def registry(user: str, leak: bool = False) -> tuple[Registry, FakeS2]:
    s2 = FakeS2(user, leak=leak)
    return Registry.load(s2, s2.me()), s2


def test_catalogue_names_types_keys_links_and_hidden_types():
    reg, _ = registry("viewer")
    cat = reg.catalogue()
    assert "- RemotePilot [pilotId]. A person who flies for the company. Links: pilotCertificates -> PilotCertificate." in cat
    assert "- PilotCertificate [pilotCertificateId]. Links: heldBy -> RemotePilot." in cat
    assert "- SecretThing: [hidden" in cat and "Internal only" not in cat


def test_describe_marks_hidden_properties_per_asker():
    op, _ = registry("operator")
    au, _ = registry("auditor")
    assert op.describe("RemotePilot")["properties"]["name"].startswith("hidden")
    assert au.describe("RemotePilot")["properties"]["name"] == "string"
    assert op.describe("RemotePilot")["properties"]["status"] == "string, one of ACTIVE/INACTIVE"
    assert registry("viewer")[0].describe("SecretThing") == {"object_type": "SecretThing", "hidden": True}


def test_tools_offered():
    reg, _ = registry("operator")
    assert set(reg.tools) == {
        "describe_type", "list_objects", "get_object", "follow_link", "read_series", "triage_queues", "triage_queue",
    }
    for spec in reg.specs():
        assert spec["type"] == "function" and spec["function"]["parameters"]["type"] == "object"


def test_operator_never_gets_the_pilots_name():
    reg, s2 = registry("operator")
    r = reg.call(s2, "get_object", {"object_type": "RemotePilot", "key": "PLT-1"})
    assert r.status == "ok" and "name" not in r.content["properties"]
    assert "Asha" not in r.for_model()
    assert r.records == [{"object_type": "RemotePilot", "primary_key": "PLT-1", "version": 3}]


def test_auditor_does():
    reg, s2 = registry("auditor")
    r = reg.call(s2, "get_object", {"object_type": "RemotePilot", "key": "PLT-1"})
    assert r.content["properties"]["name"] == "Asha Rao"


def test_hidden_type_is_not_found_not_denied():
    reg, s2 = registry("viewer")
    r = reg.call(s2, "get_object", {"object_type": "SecretThing", "key": "S-1"})
    assert (r.status, r.http_status) == ("not_found", 404)
    assert "not visible" in r.for_model() and "S-1" not in json.dumps(r.content)


def test_guard_refuses_what_a_misbehaving_s2_leaks():
    reg, s2 = registry("operator", leak=True)
    r = reg.call(s2, "get_object", {"object_type": "RemotePilot", "key": "PLT-1"})
    assert r.status == "error" and r.records == []
    assert "Asha" not in r.for_model() and "name of RemotePilot" in r.leak

    viewer, s2v = registry("viewer", leak=True)
    r = viewer.call(s2v, "list_objects", {"object_type": "SecretThing"})
    assert r.status == "error" and "SecretThing" in r.leak


def test_follow_link_and_series_and_triage():
    reg, s2 = registry("operator")
    r = reg.call(s2, "follow_link", {"object_type": "RemotePilot", "key": "PLT-1", "link": "pilotCertificates"})
    assert r.content[0]["properties"]["validUntil"] == "2027-03-31"

    r = reg.call(s2, "read_series", {"object_type": "CommercialDrone", "key": "DRN-1", "property": "batteryPct", "hours": 2})
    assert (r.content["count"], r.content["min"], r.content["max"], r.content["mean"]) == (3, 70, 90, 80)
    assert r.records == [{"object_type": "CommercialDrone", "primary_key": "DRN-1", "series": "batteryPct"}]

    assert reg.call(s2, "triage_queues", {}).content[0]["rule"] == "lowBattery"
    r = reg.call(s2, "triage_queue", {"rule": "lowBattery"})
    assert r.content["items"][0]["evidence"][0]["actual"] == 22 and len(r.records) == 1


@pytest.mark.parametrize(
    "name, args, problem",
    [
        ("nope", {}, "No tool named"),
        ("get_object", {"object_type": "RemotePilot"}, "Missing required argument 'key'"),
        ("get_object", {"object_type": "Pilot", "key": "x"}, "Unknown object_type 'Pilot'"),
        ("get_object", {"object_type": "RemotePilot", "key": "x", "extra": 1}, "Unknown argument 'extra'"),
        ("list_objects", {"object_type": "RemotePilot", "limit": 500}, "between 1 and 50"),
        ("list_objects", {"object_type": "RemotePilot", "limit": "lots"}, "must be a integer"),
        ("follow_link", {"object_type": "RemotePilot", "key": "PLT-1", "link": "friends"}, "Unknown link"),
        ("read_series", {"object_type": "CommercialDrone", "key": "D", "property": "name"}, "Unknown property"),
    ],
)
def test_bad_arguments_are_explained_to_the_model(name, args, problem):
    reg, s2 = registry("operator")
    r = reg.call(s2, name, args)
    assert r.status == "bad_arguments" and problem in r.content
    assert s2.calls == []


def test_numbers_are_normalised():
    reg, s2 = registry("operator")
    r = reg.call(s2, "list_objects", {"object_type": "RemotePilot", "limit": "5"})
    assert r.status == "ok"
    r = reg.call(s2, "get_object", {"object_type": "RemotePilot", "key": 7})
    assert r.status == "not_found" and s2.calls[-1] == ("get", "RemotePilot", "7")


def test_long_results_are_truncated_for_the_model():
    text = ToolResult("ok", "x" * (RESULT_LIMIT * 2)).for_model()
    assert len(text) < RESULT_LIMIT + 100 and "truncated" in text


def test_unknown_triage_queue_names_the_real_ones():
    reg, s2 = registry("operator")
    r = reg.call(s2, "triage_queue", {"rule": "low_battery"})
    assert r.status == "not_found" and "Queues you can read: lowBattery" in r.content

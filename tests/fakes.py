"""An in-memory S2 that applies markings the way S2 does: hidden types 404, hidden properties are left out."""

from __future__ import annotations

from s1aip.s2 import Identity, S2Error, ServesActions, execution

TYPES = [
    {
        "api_name": "RemotePilot",
        "description": "A person who flies for the company.",
        "status": "active",
        "markings": [],
        "properties": [
            {"api_name": "pilotId", "data_type": "STRING", "is_primary_key": True, "markings": []},
            {"api_name": "name", "data_type": "STRING", "is_primary_key": False, "markings": ["pii"]},
            {"api_name": "status", "data_type": "STRING", "is_primary_key": False, "markings": [],
             "constraints": {"enum": ["ACTIVE", "INACTIVE"]}},
        ],
    },
    {
        "api_name": "PilotCertificate",
        "description": None,
        "status": "active",
        "markings": [],
        "properties": [
            {"api_name": "pilotCertificateId", "data_type": "STRING", "is_primary_key": True, "markings": []},
            {"api_name": "validUntil", "data_type": "DATE", "is_primary_key": False, "markings": []},
        ],
    },
    {
        "api_name": "CommercialDrone",
        "description": "An aircraft.",
        "status": "active",
        "markings": [],
        "properties": [
            {"api_name": "droneId", "data_type": "STRING", "is_primary_key": True, "markings": []},
            {"api_name": "batteryPct", "data_type": "TIMESERIES", "is_primary_key": False, "markings": [], "unit": "%"},
        ],
    },
    {
        "api_name": "InspectionMission",
        "description": "An inspection.",
        "status": "active",
        "markings": [],
        "properties": [
            {"api_name": "missionId", "data_type": "STRING", "is_primary_key": True, "markings": []},
            {"api_name": "name", "data_type": "STRING", "is_primary_key": False, "markings": []},
        ],
    },
    {
        "api_name": "WorkOrder",
        "description": "Work to do.",
        "status": "active",
        "markings": [],
        "properties": [
            {"api_name": "workOrderId", "data_type": "STRING", "is_primary_key": True, "markings": []},
            {"api_name": "title", "data_type": "STRING", "is_primary_key": False, "markings": []},
        ],
    },
    {
        "api_name": "SecretThing",
        "description": "Internal only.",
        "status": "active",
        "markings": ["internal"],
        "properties": [{"api_name": "id", "data_type": "STRING", "is_primary_key": True, "markings": []}],
    },
]

LINKS = [
    {"api_name": "heldBy", "reverse_api_name": "pilotCertificates",
     "source_object_type": "PilotCertificate", "target_object_type": "RemotePilot"},
    {"api_name": "raisedFrom", "reverse_api_name": "workOrders",
     "source_object_type": "WorkOrder", "target_object_type": "InspectionMission"},
]

OBJECTS = {
    ("RemotePilot", "PLT-1"): {"pilotId": "PLT-1", "name": "Asha Rao", "status": "ACTIVE"},
    ("PilotCertificate", "CERT-1"): {"pilotCertificateId": "CERT-1", "validUntil": "2027-03-31"},
    ("CommercialDrone", "DRN-1"): {"droneId": "DRN-1"},
    ("SecretThing", "S-1"): {"id": "S-1"},
    ("InspectionMission", "MIS-1"): {"missionId": "MIS-1", "name": "Substation survey"},
    ("WorkOrder", "WO-1"): {"workOrderId": "WO-1", "title": "Hotspot on T2"},
}

ACTIONS = [
    {"api_name": "fileInspectionSummary", "agent_access": "propose", "requires_approval": True},
    {"api_name": "groundDrone", "agent_access": "none", "requires_approval": False},
]

USERS = {
    "operator": ("operator", "viewer", "marking:internal"),
    "auditor": ("auditor", "viewer", "marking:internal", "marking:pii"),
    "viewer": ("viewer",),
}


class FakeS2(ServesActions):
    api_url = "http://s2.test"

    def __init__(self, user: str, leak: bool = False, agent: bool = False, actions=None, refuse: tuple | None = None):
        self.user = user
        self.roles = USERS[user]
        self.leak = leak  # misbehave: ignore markings, to test the gateway's own guard
        self.agent = agent  # an exchanged token: actor agent, on behalf of `user`
        self.actions = ACTIONS if actions is None else actions
        self.refuse = refuse  # (status, message) to answer apply_action with
        self.calls: list[tuple] = []
        self.applied: list[dict] = []

    def _clear(self) -> set[str]:
        return {r.removeprefix("marking:") for r in self.roles if r.startswith("marking:")}

    def _type(self, name: str) -> dict:
        t = next((t for t in TYPES if t["api_name"] == name), None)
        if t is None or (not self.leak and not set(t["markings"]) <= self._clear()):
            raise S2Error(404, f"no object type {name}")
        return t

    def _out(self, name: str, key: str) -> dict:
        t = self._type(name)
        props = dict(OBJECTS[(name, key)])
        if not self.leak:
            for p in t["properties"]:
                if not set(p["markings"]) <= self._clear():
                    props.pop(p["api_name"], None)
        return {"object_type": name, "primary_key": key, "properties": props, "version": 3}

    def me(self) -> Identity:
        return Identity(
            subject=f"uuid-{self.user}",
            username=self.user,
            roles=self.roles,
            actor_type="agent" if self.agent else "user",
            tenant_id="t",
            on_behalf_of=self.user if self.agent else None,
        )

    def action_types(self):
        return self.actions

    def apply_action(self, action, parameters, rationale, idempotency_key):
        self.calls.append(("apply", action))
        if self.refuse:
            raise S2Error(*self.refuse)
        for prior in self.applied:  # idempotent, like the engine
            if prior["key"] == idempotency_key:
                return prior["execution"]
        ex = execution(f"ex-{len(self.applied) + 1}", action, "pending_approval", parameters, rationale, self.me())
        self.applied.append({"key": idempotency_key, "action": action, "parameters": parameters, "rationale": rationale, "execution": ex})
        return ex

    def object_types(self):
        return TYPES

    def link_types(self):
        return LINKS

    def list_objects(self, object_type, limit=20, after=None):
        self.calls.append(("list", object_type))
        self._type(object_type)
        keys = sorted(k for (t, k) in OBJECTS if t == object_type and (after is None or k > after))
        return [self._out(object_type, k) for k in keys[:limit]]

    def get_object(self, object_type, key):
        self.calls.append(("get", object_type, key))
        self._type(object_type)
        if (object_type, key) not in OBJECTS:
            raise S2Error(404, "not found")
        return self._out(object_type, key)

    def linked(self, object_type, key, link):
        self.calls.append(("link", object_type, key, link))
        if (object_type, key, link) == ("RemotePilot", "PLT-1", "pilotCertificates"):
            return [self._out("PilotCertificate", "CERT-1")]
        if (object_type, key, link) == ("InspectionMission", "MIS-1", "workOrders"):
            return [self._out("WorkOrder", "WO-1")]
        raise S2Error(404, f"{object_type} has no link '{link}'")

    def timeseries(self, object_type, key, prop, start=None, limit=1000):
        self.calls.append(("series", object_type, key, prop))
        pts = [{"time": f"2026-12-01T10:0{i}:00Z", "value": v} for i, v in enumerate([90, 80, 70])]
        return {"object_type": object_type, "primary_key": key, "property": prop, "unit": "%", "points": pts}

    def triage_queues(self):
        return [{"rule": {"api_name": "lowBattery", "display_name": "Low battery", "object_type": "CommercialDrone",
                          "severity": "warning"}, "count": 1}]

    def triage_queue(self, rule):
        if rule != "lowBattery":
            raise S2Error(404, "no rule")
        return {"rule": {"api_name": "lowBattery", "description": "Battery under 30%"}, "count": 1,
                "items": [{"object": self._out("CommercialDrone", "DRN-1"),
                           "evidence": [{"property": "batteryPct", "op": "<", "expected": 30, "actual": 22}]}]}

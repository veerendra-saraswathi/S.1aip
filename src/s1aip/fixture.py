"""A fixed, in-memory S2 for evals: the same records, users and markings every run.

It answers the calls S2Client makes, and applies markings the way S2 does: a
type the caller is not cleared for answers 404, and a property they are not
cleared for is left out. Proposals are recorded, not executed.

The world is a JSON file (evals/world.json):

    {"users":   {"operator": ["operator", "viewer", "marking:internal"], ...},
     "types":   [S2 object types, as GET /v1/ontology/object-types returns them],
     "links":   [S2 link types],
     "actions": [S2 action types: api_name, agent_access, requires_approval],
     "objects": {"Type/key": {properties}},
     "edges":   [["SourceType/key", "link", "TargetType/key"], ...],
     "series":  {"Type/key/property": {"unit": "V", "values": [...]}},
     "triage":  [{"rule": {...}, "items": [{"object": "Type/key", "evidence": [...]}]}]}
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .s2 import Identity, S2Error, ServesActions, execution


class World:
    def __init__(self, data: dict):
        self.data = data
        self.users: dict[str, tuple[str, ...]] = {u: tuple(r) for u, r in data["users"].items()}
        self.types = {t["api_name"]: t for t in data["types"]}
        self.links = data.get("links", [])
        self.actions = data.get("actions", [])
        self.objects: dict[tuple[str, str], dict] = {}
        for ref, props in data.get("objects", {}).items():
            t, k = ref.split("/", 1)
            self.objects[(t, k)] = props
        self.edges = [tuple(e) for e in data.get("edges", [])]
        self.series = data.get("series", {})
        self.triage = data.get("triage", [])

    @classmethod
    def load(cls, path: Path) -> World:
        return cls(json.loads(Path(path).read_text()))


class FixtureS2(ServesActions):
    api_url = "fixture://s2"

    def __init__(self, world: World, user: str, agent: bool = False):
        if user not in world.users:
            raise S2Error(401, f"no user {user!r} in the fixture world")
        self.world = world
        self.user = user
        self.roles = world.users[user]
        self.agent = agent
        self.applied: list[dict] = []

    # ---------------------------------------------------------------- markings

    def _clear(self) -> set[str]:
        return {r.removeprefix("marking:") for r in self.roles if r.startswith("marking:")}

    def _type(self, name: str) -> dict:
        t = self.world.types.get(name)
        if t is None or not set(t.get("markings", [])) <= self._clear():
            raise S2Error(404, f"no object type {name}")
        return t

    def _out(self, name: str, key: str) -> dict:
        t = self._type(name)
        if (name, key) not in self.world.objects:
            raise S2Error(404, f"{name} {key} not found")
        props = dict(self.world.objects[(name, key)])
        for p in t["properties"]:
            if not set(p.get("markings", [])) <= self._clear():
                props.pop(p["api_name"], None)
        key_prop = next(p["api_name"] for p in t["properties"] if p.get("is_primary_key"))
        props.setdefault(key_prop, key)
        return {"object_type": name, "primary_key": key, "properties": props, "version": 1}

    # --------------------------------------------------------------------- API

    def me(self) -> Identity:
        return Identity(
            subject=f"fixture-{self.user}",
            username=self.user,
            roles=self.roles,
            actor_type="agent" if self.agent else "user",
            tenant_id="fixture",
            on_behalf_of=self.user if self.agent else None,
        )

    def object_types(self) -> list[dict]:
        return list(self.world.types.values())

    def link_types(self) -> list[dict]:
        return self.world.links

    def action_types(self) -> list[dict]:
        return self.world.actions

    def list_objects(self, object_type: str, limit: int = 20, after: str | None = None) -> list[dict]:
        self._type(object_type)
        keys = sorted(k for (t, k) in self.world.objects if t == object_type and (after is None or k > after))
        return [self._out(object_type, k) for k in keys[:limit]]

    def get_object(self, object_type: str, key: str) -> dict:
        return self._out(object_type, key)

    def linked(self, object_type: str, key: str, link: str) -> list[dict]:
        self._type(object_type)
        lt = next((lk for lk in self.world.links if link in (lk["api_name"], lk["reverse_api_name"])), None)
        if lt is None:
            raise S2Error(404, f"{object_type} has no link '{link}'")
        reverse = link == lt["reverse_api_name"] and link != lt["api_name"]
        near, far = (lt["target_object_type"], lt["source_object_type"]) if reverse else (lt["source_object_type"], lt["target_object_type"])
        if near != object_type:
            raise S2Error(404, f"{object_type} has no link '{link}'")
        self._type(far)
        here = f"{object_type}/{key}"
        out = []
        for src, name, dst in self.world.edges:
            if name != lt["api_name"]:
                continue
            if not reverse and src == here:
                out.append(dst)
            if reverse and dst == here:
                out.append(src)
        return [self._out(*ref.split("/", 1)) for ref in sorted(out)]

    def timeseries(self, object_type: str, key: str, prop: str, start: str | None = None, limit: int = 1000) -> dict:
        self._type(object_type)
        s = self.world.series.get(f"{object_type}/{key}/{prop}")
        if s is None:
            raise S2Error(404, f"{object_type} has no time-series property '{prop}'")
        now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        vals = s["values"][-limit:]
        pts = [
            {"time": (now - timedelta(minutes=len(vals) - 1 - i)).isoformat().replace("+00:00", "Z"), "value": v}
            for i, v in enumerate(vals)
        ]
        return {"object_type": object_type, "primary_key": key, "property": prop, "unit": s.get("unit"), "points": pts}

    def triage_queues(self) -> list[dict]:
        out = []
        for q in self.world.triage:
            if set(self.world.types.get(q["rule"]["object_type"], {}).get("markings", [])) <= self._clear():
                out.append({"rule": q["rule"], "count": len(q["items"])})
        return out

    def triage_queue(self, rule: str) -> dict:
        for q in self.world.triage:
            if q["rule"]["api_name"] == rule:
                items = [{"object": self._out(*i["object"].split("/", 1)), "evidence": i["evidence"]} for i in q["items"]]
                return {"rule": q["rule"], "count": len(items), "items": items}
        raise S2Error(404, f"no triage rule {rule}")

    def apply_action(self, action: str, parameters: dict, rationale: str, idempotency_key: str) -> dict:
        a = next((x for x in self.world.actions if x["api_name"] == action), None)
        if a is None:
            raise S2Error(404, f"no action {action}")
        if self.agent and (a.get("agent_access") != "propose" or not a.get("requires_approval")):
            raise S2Error(403, "action denied by policy")
        for prior in self.applied:
            if prior["key"] == idempotency_key:
                return prior["execution"]
        status = "pending_approval" if a.get("requires_approval") else "succeeded"
        ex = execution(f"fixture-ex-{len(self.applied) + 1}", action, status, parameters, rationale, self.me())
        self.applied.append({"key": idempotency_key, "action": action, "parameters": parameters, "rationale": rationale, "execution": ex})
        return ex

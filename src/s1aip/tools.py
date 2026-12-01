"""Read tools over S2, typed from the ontology the asker can see.

The registry is built per question from S2's object and link types, so each
tool's `object_type` and `link` arguments are enums of real names. Every
handler calls S2 with the asker's token; there is no other path to data.
Each call reports which objects it returned (type, key, version), and the
gateway writes those into the trace as `records_read`.

None of these tools writes. Proposals are A2.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import fmean

from .s2 import Identity, S2Client, S2Error

RESULT_LIMIT = 6000  # characters of JSON handed back to the model per call


@dataclass
class ToolResult:
    status: str  # ok | not_found | denied | error | bad_arguments
    content: object
    records: list[dict] = field(default_factory=list)
    http_status: int | None = None
    leak: str | None = None  # set when the guard refused S2's reply; goes to the trace, not the model

    def for_model(self) -> str:
        text = json.dumps({"status": self.status, "result": self.content}, ensure_ascii=False, default=str)
        if len(text) > RESULT_LIMIT:
            text = text[:RESULT_LIMIT] + ' …(truncated: ask for fewer items or follow up on one object)"'
        return text


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[[S2Client, dict], ToolResult]

    def spec(self) -> dict:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


def _obj_record(o: dict) -> dict:
    return {"object_type": o["object_type"], "primary_key": str(o["primary_key"]), "version": o.get("version")}


def _slim(o: dict) -> dict:
    return {"object_type": o["object_type"], "key": o["primary_key"], "properties": o.get("properties", {})}


class LeakError(Exception):
    """S2 returned something the asker is not cleared for. Never handed to the model."""


def _fail(e: S2Error) -> ToolResult:
    if e.status == 404:
        return ToolResult("not_found", "Not found, or not visible to the person asking.", http_status=404)
    if e.status in (401, 403):
        return ToolResult("denied", "The person asking is not allowed to read this.", http_status=e.status)
    return ToolResult("error", e.message, http_status=e.status or None)


class Registry:
    """The tools for one asker, and the ontology catalogue the model is shown."""

    def __init__(self, object_types: list[dict], link_types: list[dict], identity: Identity):
        self.identity = identity
        self.types = {t["api_name"]: t for t in object_types if str(t.get("status", "active")).lower() != "deleted"}
        self.links = link_types
        self.tools: dict[str, Tool] = {t.name: t for t in self._build()}

    @classmethod
    def load(cls, client: S2Client, identity: Identity) -> Registry:
        return cls(client.object_types(), client.link_types(), identity)

    # ------------------------------------------------------------ catalogue

    def _readable(self, markings: list[str]) -> bool:
        return set(markings) <= set(self.identity.clearances)

    def guard(self, objects: list[dict]) -> list[dict]:
        """A second check behind S2's: refuse any object or property the asker is not cleared for.

        S2 already filters by the token. If it ever returned more, the call fails
        rather than show the model data its asker could not see.
        """
        for o in objects:
            t = self.types.get(o.get("object_type"))
            if t is None:
                continue  # a type created since the catalogue was read; S2's filter stands
            if not self._readable(t.get("markings", [])):
                raise LeakError(f"S2 returned a {t['api_name']} the asker is not cleared for")
            hidden = {p["api_name"] for p in t.get("properties", []) if not self._readable(p.get("markings", []))}
            leaked = hidden & set(o.get("properties", {}))
            if leaked:
                raise LeakError(f"S2 returned {', '.join(sorted(leaked))} of {t['api_name']}, which the asker is not cleared for")
        return objects

    def _key(self, t: dict) -> str:
        return next((p["api_name"] for p in t.get("properties", []) if p.get("is_primary_key")), "?")

    def _links_of(self, name: str) -> list[str]:
        out = []
        for lk in self.links:
            if lk["source_object_type"] == name:
                out.append(f"{lk['api_name']} -> {lk['target_object_type']}")
            if lk["target_object_type"] == name:
                out.append(f"{lk['reverse_api_name']} -> {lk['source_object_type']}")
        return out

    def catalogue(self) -> str:
        """A short map of the ontology: types, their keys and links. describe_type gives properties."""
        lines = ["Object types (key property in brackets); call describe_type for a type's properties:"]
        for name, t in sorted(self.types.items()):
            if not self._readable(t.get("markings", [])):
                lines.append(f"- {name}: [hidden: the person asking is not cleared for this type]")
                continue
            desc = f" {t['description']}" if t.get("description") else ""
            links = self._links_of(name)
            link_txt = f" Links: {', '.join(links)}." if links else ""
            lines.append(f"- {name} [{self._key(t)}].{desc}{link_txt}")
        return "\n".join(lines)

    def describe(self, name: str) -> dict:
        t = self.types[name]
        if not self._readable(t.get("markings", [])):
            return {"object_type": name, "hidden": True}
        props = {}
        for p in t.get("properties", []):
            if not self._readable(p.get("markings", [])):
                props[p["api_name"]] = "hidden: the person asking is not cleared to read it"
                continue
            tag = p["data_type"].lower() + ("[]" if p.get("is_array") else "")
            if p.get("is_primary_key"):
                tag += ", key"
            if p.get("unit"):
                tag += f", {p['unit']}"
            enum = (p.get("constraints") or {}).get("enum")
            if enum:
                tag += f", one of {'/'.join(map(str, enum))}"
            props[p["api_name"]] = tag
        return {"object_type": name, "description": t.get("description"), "properties": props, "links": self._links_of(name)}

    # ---------------------------------------------------------------- tools

    def specs(self) -> list[dict]:
        return [t.spec() for t in self.tools.values()]

    def call(self, client: S2Client, name: str, arguments) -> ToolResult:
        tool = self.tools.get(name)
        if tool is None:
            return ToolResult("bad_arguments", f"No tool named {name!r}. Tools: {', '.join(self.tools)}")
        if not isinstance(arguments, dict):
            return ToolResult("bad_arguments", "Arguments must be an object.")
        problem = _check(tool.parameters, arguments)
        if not problem:
            for arg, allowed in self.names.items():
                if arg in arguments and arguments[arg] not in allowed:
                    sample = ", ".join(sorted(allowed)[:40])
                    problem = f"Unknown {arg} {arguments[arg]!r}. Known: {sample}."
                    break
        if problem:
            return ToolResult("bad_arguments", problem)
        try:
            return tool.handler(client, arguments)
        except S2Error as e:
            return _fail(e)
        except LeakError as e:
            return ToolResult("error", "Refused: the result held data the person asking is not cleared for.", leak=str(e))

    def _build(self) -> list[Tool]:
        type_names = sorted(self.types)
        link_names = sorted({lk["api_name"] for lk in self.links} | {lk["reverse_api_name"] for lk in self.links})
        series_props = sorted(
            {p["api_name"] for t in self.types.values() for p in t.get("properties", []) if p["data_type"] == "TIMESERIES"}
        )
        # Names are checked against these sets in code; the model sees them in the catalogue,
        # not repeated in every schema.
        self.names = {"object_type": set(type_names), "link": set(link_names), "property": set(series_props)}
        otype = {"type": "string", "description": "Object type name from the catalogue"}
        key = {"type": "string", "description": "The object's primary key"}

        def list_objects(c: S2Client, a: dict) -> ToolResult:
            found = self.guard(c.list_objects(a["object_type"], limit=int(a.get("limit", 20)), after=a.get("after")))
            return ToolResult("ok", [_slim(o) for o in found], [_obj_record(o) for o in found])

        def get_object(c: S2Client, a: dict) -> ToolResult:
            o = self.guard([c.get_object(a["object_type"], a["key"])])[0]
            out = _slim(o)
            hidden = [k for k, v in self.describe(a["object_type"]).get("properties", {}).items() if str(v).startswith("hidden")]
            if hidden:
                out["hidden_from_asker"] = hidden
            links = self._links_of(a["object_type"])
            if links:
                out["follow_link_next"] = [f"follow_link(object_type={a['object_type']}, key={o['primary_key']}, link={x.split(' -> ')[0]}) -> {x.split(' -> ')[1]}" for x in links]
            return ToolResult("ok", out, [_obj_record(o)])

        def follow_link(c: S2Client, a: dict) -> ToolResult:
            found = self.guard(c.linked(a["object_type"], a["key"], a["link"]))
            return ToolResult("ok", [_slim(o) for o in found], [_obj_record(o) for o in found])

        def read_series(c: S2Client, a: dict) -> ToolResult:
            hours = float(a.get("hours", 1))
            start = (datetime.now(UTC) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
            ts = c.timeseries(a["object_type"], a["key"], a["property"], start=start, limit=10000)
            pts = ts.get("points", [])
            vals = [p["value"] for p in pts]
            summary = {
                "property": ts.get("property"),
                "unit": ts.get("unit"),
                "window_hours": hours,
                "count": len(pts),
            }
            if pts:
                summary.update(
                    first={"time": pts[0]["time"], "value": pts[0]["value"]},
                    last={"time": pts[-1]["time"], "value": pts[-1]["value"]},
                    min=min(vals),
                    max=max(vals),
                    mean=round(fmean(vals), 4),
                    latest_points=pts[-5:],
                )
            # The reading is of the object, at no particular version.
            return ToolResult("ok", summary, [{"object_type": a["object_type"], "primary_key": a["key"], "series": a["property"]}])

        def triage_queues(c: S2Client, a: dict) -> ToolResult:
            qs = c.triage_queues()
            return ToolResult(
                "ok",
                [
                    {"rule": q["rule"]["api_name"], "title": q["rule"]["display_name"], "object_type": q["rule"]["object_type"],
                     "severity": q["rule"]["severity"], "count": q["count"], **({"warning": q["warning"]} if q.get("warning") else {})}
                    for q in qs
                ],
            )

        def triage_queue(c: S2Client, a: dict) -> ToolResult:
            try:
                q = c.triage_queue(a["rule"])
            except S2Error as e:
                if e.status != 404:
                    raise
                # Name the queues that do exist, so a model that guessed a name can try again.
                names = [x["rule"]["api_name"] for x in c.triage_queues()]
                return ToolResult(
                    "not_found",
                    f"No triage queue {a['rule']!r}. Queues you can read: {', '.join(names) or 'none'}.",
                    http_status=404,
                )
            items = q.get("items") or []
            self.guard([i["object"] for i in items])
            return ToolResult(
                "ok",
                {
                    "rule": q["rule"]["api_name"],
                    "description": q["rule"].get("description"),
                    "count": q["count"],
                    "items": [{"object": _slim(i["object"]), "evidence": i["evidence"]} for i in items],
                },
                [_obj_record(i["object"]) for i in items],
            )

        def describe_type(c: S2Client, a: dict) -> ToolResult:
            return ToolResult("ok", self.describe(a["object_type"]))

        tools = [
            Tool(
                "describe_type",
                "Show one object type's properties (and which are hidden from the person asking) and its links.",
                {"type": "object", "properties": {"object_type": otype}, "required": ["object_type"]},
                describe_type,
            ),
            Tool(
                "list_objects",
                "List objects of one type, ordered by key. Use `after` with the last key to page.",
                {
                    "type": "object",
                    "properties": {
                        "object_type": otype,
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "At most 50; default 20"},
                        "after": {"type": "string", "description": "Return keys after this one"},
                    },
                    "required": ["object_type"],
                },
                list_objects,
            ),
            Tool(
                "get_object",
                "Read one object by type and key.",
                {"type": "object", "properties": {"object_type": otype, "key": key}, "required": ["object_type", "key"]},
                get_object,
            ),
            Tool(
                "triage_queues",
                "List the triage queues: rules that flag objects needing attention, with how many each holds now.",
                {"type": "object", "properties": {}, "required": []},
                triage_queues,
            ),
            Tool(
                "triage_queue",
                "Read one triage queue: the flagged objects and the readings that flagged them.",
                {"type": "object", "properties": {"rule": {"type": "string", "description": "The rule api_name"}}, "required": ["rule"]},
                triage_queue,
            ),
        ]
        if link_names:
            tools.append(
                Tool(
                    "follow_link",
                    "Read the objects linked to one object, by link name (forward or reverse).",
                    {
                        "type": "object",
                        "properties": {
                            "object_type": otype,
                            "key": key,
                            "link": {"type": "string", "description": "Link name from the catalogue"},
                        },
                        "required": ["object_type", "key", "link"],
                    },
                    follow_link,
                )
            )
        if series_props:
            tools.append(
                Tool(
                    "read_series",
                    "Summarise a time-series property of one object over the last `hours` (count, first, last, min, max, mean).",
                    {
                        "type": "object",
                        "properties": {
                            "object_type": otype,
                            "key": key,
                            "property": {"type": "string", "description": "A time-series property (see describe_type)"},
                            "hours": {"type": "number", "minimum": 0.01, "maximum": 168, "description": "Default 1"},
                        },
                        "required": ["object_type", "key", "property"],
                    },
                    read_series,
                )
            )
        return tools


def _check(schema: dict, args: dict) -> str:
    """Enough JSON Schema to hold a model to the tool's contract."""
    props = schema.get("properties", {})
    for r in schema.get("required", []):
        if r not in args or args[r] in (None, ""):
            return f"Missing required argument {r!r}."
    for k, v in args.items():
        if k not in props:
            return f"Unknown argument {k!r}. Arguments: {', '.join(props) or 'none'}."
        p = props[k]
        t = p.get("type")
        if t == "string":
            if not isinstance(v, str):
                # Models often send numbers for keys; accept and normalise them.
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    args[k] = v = str(v)
                else:
                    return f"{k!r} must be a string."
            if len(v) < p.get("minLength", 0) or len(v) > p.get("maxLength", 10**9):
                return f"{k!r} must be {p.get('minLength', 0)} to {p.get('maxLength', 'any')} characters."
        if t == "array":
            if isinstance(v, str):
                args[k] = v = [v]  # a single item sent bare
            if not isinstance(v, list):
                return f"{k!r} must be a list."
            if len(v) < p.get("minItems", 0) or len(v) > p.get("maxItems", 10**9):
                return f"{k!r} must have {p.get('minItems', 0)} to {p.get('maxItems', 'any')} items."
            item = p.get("items", {})
            for x in v:
                if item.get("type") == "string" and (
                    not isinstance(x, str) or len(x) < item.get("minLength", 0) or len(x) > item.get("maxLength", 10**9)
                ):
                    return f"each item of {k!r} must be text of {item.get('minLength', 0)} to {item.get('maxLength', 'any')} characters."
        if t in ("integer", "number"):
            if isinstance(v, str):
                try:
                    args[k] = v = int(v) if t == "integer" else float(v)
                except ValueError:
                    return f"{k!r} must be a {t}."
            if isinstance(v, bool) or not isinstance(v, (int, float)) or (t == "integer" and int(v) != v):
                return f"{k!r} must be a {t}."
            if "minimum" in p and v < p["minimum"] or "maximum" in p and v > p["maximum"]:
                return f"{k!r} must be between {p.get('minimum')} and {p.get('maximum')}."
        if "enum" in p and v not in p["enum"]:
            return f"{k!r} must be one of: {', '.join(map(str, p['enum']))}."
    return ""


def result_digest(result: ToolResult) -> str:
    return hashlib.sha256(result.for_model().encode("utf-8")).hexdigest()

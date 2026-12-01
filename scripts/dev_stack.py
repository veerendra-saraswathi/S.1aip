"""Set up a local S2 dev stack for S.1aip's demos, as the dev realm's `admin`.

    uv run python scripts/dev_stack.py apply   # apply ontologies/inspection-drafts/pack.json
    uv run python scripts/dev_stack.py seed    # a completed substation inspection to summarise

Both are idempotent. They need S2 running (cd ~/S2 && make up && make seed) and,
for proposals, `make dev-s1aip-client` there once.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from pathlib import Path

from s1aip.s2 import S2Error, _http, password_token

API = os.environ.get("S1AIP_S2_URL", "http://localhost:8000")
TOKEN_URL = os.environ.get("S1AIP_TOKEN_URL", "http://localhost:8080/realms/s2/protocol/openid-connect/token")
PACK = Path(__file__).resolve().parent.parent / "ontologies" / "inspection-drafts" / "pack.json"

# A civilian substation inspection: one drone flew a thermal survey, and the survey raised a work order.
MISSION = (
    "MIS-DEMO-1",
    {
        "name": "Gachibowli 220 kV substation thermal survey",
        "status": "COMPLETED",
        "plannedStart": "2026-11-28T04:30:00Z",
    },
)
WORK_ORDER = (
    "WO-DEMO-1",
    {
        "title": "Hotspot on transformer T2, B-phase bushing",
        "status": "OPEN",
        "priority": "HIGH",
        "description": "Thermal survey found the T2 B-phase bushing 18 °C above the A and C phases at 62% load. Inspect and re-torque the connection at the next outage.",
    },
)


def _call(token: str, method: str, path: str, body: dict | None = None):
    return _http(
        method,
        API + path,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None,
        timeout=60,
    )


def apply(token: str) -> None:
    pack = json.loads(PACK.read_text())
    result = _call(token, "POST", "/v1/ontology/packs:apply", pack)
    counts = {k: len(result.get(k) or []) for k in ("created", "updated", "unchanged")}
    print(f"{pack['name']} {pack['version']}: {counts}")


def seed(token: str) -> None:
    q = urllib.parse.quote
    for otype, (key, props) in (("InspectionMission", MISSION), ("WorkOrder", WORK_ORDER)):
        _call(token, "PUT", f"/v1/objects/{otype}/{q(key)}", {"properties": props})
    _call(token, "POST", "/v1/objects/CommercialDrone/DRN-0001/links/assignedTo", {"target_primary_key": MISSION[0]})
    _call(token, "POST", f"/v1/objects/WorkOrder/{WORK_ORDER[0]}/links/raisedFrom", {"target_primary_key": MISSION[0]})
    print(f"seeded {MISSION[0]} (DRN-0001 assigned, {WORK_ORDER[0]} raised from it)")


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("apply", "seed"):
        print(__doc__)
        return 2
    try:
        token = password_token(TOKEN_URL, "s2-cli", "admin")
        {"apply": apply, "seed": seed}[sys.argv[1]](token)
    except S2Error as e:
        print(f"dev_stack: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""A1's done-when, against a live S2 and without a model:
an agent reading as a user sees exactly what that user sees.

For each dev user it runs the read tools the model would run, with that user's
token, and checks the results against what S2's REST API gives the same user.
Personal data (marked pii) must reach the auditor's tools and never the
operator's or the viewer's.

    uv run python scripts/a1_check.py            # S2 on localhost
"""

import json
import os
import sys

from s1aip.gateway import ReadSession
from s1aip.s2 import S2Client, password_token

API = os.environ.get("S1AIP_S2_URL", "http://localhost:8000")
TOKEN_URL = os.environ.get("S1AIP_TOKEN_URL", "http://localhost:8080/realms/s2/protocol/openid-connect/token")
USERS = ["viewer", "operator", "auditor"]


def main() -> int:
    seen: dict[str, str] = {}
    failures = []
    for user in USERS:
        client = S2Client(API, password_token(TOKEN_URL, "s2-cli", user))
        s = ReadSession.open(client)
        cleared = "pii" in s.identity.clearances
        r = s.registry.call(client, "list_objects", {"object_type": "RemotePilot", "limit": 50})
        if r.status != "ok":
            failures.append(f"{user}: list_objects RemotePilot -> {r.status}: {r.content}")
            continue
        direct = client.list_objects("RemotePilot", limit=50)
        names = sorted(o["properties"].get("name") for o in direct if o["properties"].get("name"))
        tool_text = r.for_model()
        seen[user] = tool_text
        if not r.content:
            failures.append(f"{user}: no RemotePilot objects to check (run S1.a's compliance seed)")
            continue
        has_names = any("name" in o["properties"] for o in r.content)
        hidden_in_catalogue = s.registry.describe("RemotePilot")["properties"]["name"].startswith("hidden")
        print(
            f"{user:9} clearances={','.join(s.identity.clearances) or '-':13} pilots={len(r.content)} "
            f"names_in_tool_result={has_names} name_marked_hidden={hidden_in_catalogue}"
        )
        if has_names != cleared or hidden_in_catalogue == cleared:
            failures.append(f"{user}: pii cleared={cleared} but names in tool result={has_names}")
        if [o["properties"] for o in r.content] != [o["properties"] for o in direct]:
            failures.append(f"{user}: the tool's view differs from S2's REST view for the same user")
        if cleared:
            seen["_names"] = json.dumps(names)
    for name in json.loads(seen.get("_names", "[]")):
        for user in ("viewer", "operator"):
            if name in seen.get(user, ""):
                failures.append(f"{user}: pilot name {name!r} reached the tool output")
    if failures:
        print("FAIL\n  " + "\n  ".join(failures))
        return 1
    print("ok: each agent saw exactly what its user may see; pii reached only the auditor's")
    return 0


if __name__ == "__main__":
    sys.exit(main())

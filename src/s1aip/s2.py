"""S2's ontology API, called with the asking person's own token.

S.1aip holds no account of its own for reading. Every read goes to S2 with the
token of the person who asked, so S2's roles and markings decide what comes
back, exactly as they do in the Workshop. A hidden type or link answers 404; a
hidden property is simply missing from the object.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime

DEV_PASSWORD_SUFFIX = "-dev"  # S2's dev realm: <user>-dev. Never valid outside a dev stack.


class S2Error(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"S2 HTTP {status}: {message}" if status else f"S2: {message}")
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Identity:
    """Who S2 says the token belongs to (GET /v1/me), not what the caller claims."""

    subject: str
    username: str | None
    roles: tuple[str, ...]
    actor_type: str
    tenant_id: str
    on_behalf_of: str | None = None

    @property
    def clearances(self) -> list[str]:
        return sorted(r.removeprefix("marking:") for r in self.roles if r.startswith("marking:"))


def _http(method: str, url: str, *, headers: dict | None = None, data: bytes | None = None, timeout: float = 30):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            detail = json.loads(raw).get("detail", raw)
        except (json.JSONDecodeError, AttributeError):
            detail = raw
        if isinstance(detail, dict):
            detail = detail.get("message") or json.dumps(detail)
        raise S2Error(e.code, str(detail)[:300]) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise S2Error(0, f"cannot reach {url}: {e}") from e


def password_token(token_url: str, client_id: str, user: str, password: str | None = None) -> str:
    """A dev user's token by password grant on S2's public CLI client."""
    form = urllib.parse.urlencode(
        {
            "grant_type": "password",
            "client_id": client_id,
            "username": user,
            "password": password or f"{user}{DEV_PASSWORD_SUFFIX}",
        }
    ).encode()
    reply = _http(
        "POST", token_url, data=form, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10
    )
    return reply["access_token"]


EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
DEV_EXCHANGE_SECRET = "s1aip-dev-secret"  # S2's dev realm only (ADR 0016)


def exchange_token(token_url: str, client_id: str, client_secret: str, subject_token: str, audience: str = "s2-api") -> str:
    """Trade a person's token for an agent token on their behalf (RFC 8693, S2 ADR 0016).

    The new token keeps the person's subject and roles, and says
    s2_actor_type=agent, s2_on_behalf_of=<that person>. S2 then lets it only propose.
    """
    form = urllib.parse.urlencode(
        {
            "grant_type": EXCHANGE_GRANT,
            "client_id": client_id,
            "client_secret": client_secret,
            "subject_token": subject_token,
            "subject_token_type": ACCESS_TOKEN_TYPE,
            "requested_token_type": ACCESS_TOKEN_TYPE,
            "audience": audience,
        }
    ).encode()
    reply = _http(
        "POST", token_url, data=form, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10
    )
    return reply["access_token"]


class S2Client:
    def __init__(self, api_url: str, token: str, timeout: float = 30):
        self.api_url = api_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def _get(self, path: str, params: dict | None = None):
        q = {k: v for k, v in (params or {}).items() if v is not None}
        url = self.api_url + path + ("?" + urllib.parse.urlencode(q) if q else "")
        return _http("GET", url, headers={"Authorization": f"Bearer {self._token}"}, timeout=self.timeout)

    @staticmethod
    def _seg(s: str) -> str:
        return urllib.parse.quote(str(s), safe="")

    def me(self) -> Identity:
        m = self._get("/v1/me")
        return Identity(
            subject=m["subject"],
            username=m.get("username"),
            roles=tuple(m.get("roles", [])),
            actor_type=m.get("actor_type", ""),
            tenant_id=str(m.get("tenant_id", "")),
            on_behalf_of=m.get("on_behalf_of"),
        )

    def object_types(self) -> list[dict]:
        return self._get("/v1/ontology/object-types")

    def link_types(self) -> list[dict]:
        return self._get("/v1/ontology/link-types")

    def list_objects(self, object_type: str, limit: int = 20, after: str | None = None) -> list[dict]:
        return self._get(f"/v1/objects/{self._seg(object_type)}", {"limit": limit, "after": after})

    def get_object(self, object_type: str, key: str) -> dict:
        return self._get(f"/v1/objects/{self._seg(object_type)}/{self._seg(key)}")

    def linked(self, object_type: str, key: str, link: str) -> list[dict]:
        return self._get(f"/v1/objects/{self._seg(object_type)}/{self._seg(key)}/links/{self._seg(link)}")

    def timeseries(self, object_type: str, key: str, prop: str, start: str | None = None, limit: int = 1000) -> dict:
        return self._get(
            f"/v1/objects/{self._seg(object_type)}/{self._seg(key)}/timeseries/{self._seg(prop)}",
            {"start": start, "limit": limit},
        )

    def action_types(self) -> list[dict]:
        return self._get("/v1/ontology/action-types")

    def request(self, method: str, path: str, *, query: dict | None = None, body=None, headers: dict | None = None):
        """One call to S2 with the token this client holds: the transport of the generated
        ontology client (s1aip.ontology), so typed calls go through the same token."""
        q = {k: v for k, v in (query or {}).items() if v is not None}
        url = self.api_url + path + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
        sent = {"Authorization": f"Bearer {self._token}", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        return _http(method, url, headers=sent, data=data, timeout=self.timeout)

    def triage_queues(self) -> list[dict]:
        return self._get("/v1/triage/queues")

    def triage_queue(self, rule: str) -> dict:
        return self._get(f"/v1/triage/queues/{self._seg(rule)}")


# --------------------------------------------------------------------------- #
# Stand-ins for S2 (the eval fixture, the tests' fake)
# --------------------------------------------------------------------------- #

_APPLY = re.compile(r"^/v1/actions/([^/]+)/apply$")


class ServesActions:
    """Serves the generated client's action call from a stand-in's apply_action.

    A stand-in implements apply_action(action, parameters, rationale, idempotency_key)
    and answers with execution(); this turns the client's POST into that call.
    """

    def apply_action(self, action: str, parameters: dict, rationale: str | None, idempotency_key: str | None) -> dict:
        raise NotImplementedError

    def request(self, method: str, path: str, *, query: dict | None = None, body=None, headers: dict | None = None):
        m = _APPLY.match(path)
        if method != "POST" or m is None:
            raise S2Error(404, f"{method} {path}: a stand-in serves only action requests")
        body = body or {}
        return self.apply_action(
            urllib.parse.unquote(m.group(1)),
            body.get("parameters", {}),
            body.get("rationale"),
            (headers or {}).get("Idempotency-Key"),
        )


def execution(
    id: str, action: str, status: str, parameters: dict, rationale: str | None, identity: Identity
) -> dict:
    """An action execution as S2 sends it (ActionExecutionOut), for stand-ins."""
    return {
        "id": id,
        "action": action,
        "action_type_version": 1,
        "status": status,
        "parameters": parameters,
        "actor_type": identity.actor_type,
        "actor_id": identity.subject,
        "on_behalf_of": identity.on_behalf_of,
        "rationale": rationale,
        "approved_by": None,
        "policy_decision_id": None,
        "error": None,
        "created_at": datetime.now(UTC).isoformat(),
        "completed_at": None if status == "pending_approval" else datetime.now(UTC).isoformat(),
        "writebacks": [],
    }

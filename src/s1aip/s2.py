"""S2's ontology API, called with the asking person's own token.

S.1aip holds no account of its own for reading. Every read goes to S2 with the
token of the person who asked, so S2's roles and markings decide what comes
back, exactly as they do in the Workshop. A hidden type or link answers 404; a
hidden property is simply missing from the object.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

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

    def triage_queues(self) -> list[dict]:
        return self._get("/v1/triage/queues")

    def triage_queue(self, rule: str) -> dict:
        return self._get(f"/v1/triage/queues/{self._seg(rule)}")

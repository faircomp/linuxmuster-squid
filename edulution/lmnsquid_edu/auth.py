# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Who is calling, and may this request change something (ADR-024).

Identity: edulution's Traefik runs the forwardAuth middleware ``edulution-keycloak-auth``
before a request reaches the plugin and sets ``X-Auth-User`` (overwriting any the browser
sent). The plugin's container publishes no port, so only Traefik reaches it. Containers on the
same Docker network could, though; so the plugin does not trust the header alone: the request
must also carry the user's edulution token (cookie ``authToken`` or ``Authorization: Bearer``),
which the plugin checks itself with edulution's own probe ``GET /edu-api/auth/verify`` (the
endpoint behind the middleware), and the user that probe names must be the header's. The
probe's groups are the session's LDAP groups (role groups such as ``role-globaladministrator``).

CSRF: edulution's ``authToken`` cookie is ``SameSite=None``, so a page of another site can make
the browser send it. Every state-changing request needs ``Content-Type: application/json`` (a
cross-site page cannot send that without a CORS preflight, which the plugin never answers) and
an ``Origin`` (else ``Referer``) equal to the edulution origin the request came in on; one with
neither is refused (as the WebUI plugin, m4).
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import threading
import time
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from typing import Callable, Mapping
from urllib.parse import unquote, urlsplit

EDU_API = os.environ.get("LMNSQUID_EDU_API", "http://edu-api:3000/edu-api")
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VERIFY_TTL = 30.0
VERIFY_TIMEOUT = 5.0
STATE_CHANGING = ("POST", "PUT", "PATCH", "DELETE")
_DEFAULT_PORTS = {"http": 80, "https": 443}


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def answer(self) -> tuple[int, dict[str, str]]:
        return self.status, {"error": self.code, "message": self.message}


@dataclass
class Caller:
    user: str
    groups: set[str] = field(default_factory=set)
    # set by the server when this request passed by the break-glass (AD unreadable)
    breakglass: bool = False

    @property
    def global_admin(self) -> bool:
        return "role-globaladministrator" in self.groups


def _token(headers: Mapping[str, str]) -> str:
    auth = headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    try:
        jar = SimpleCookie(headers.get("Cookie") or "")
    except CookieError:
        return ""
    morsel = jar.get("authToken")
    return morsel.value if morsel else ""


def verify_with_edu_api(token: str) -> tuple[str, set[str]] | None:
    """(user, groups) for a valid token from ``GET /edu-api/auth/verify``; None if invalid."""
    parts = urlsplit(EDU_API)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname or "", parts.port, timeout=VERIFY_TIMEOUT)
    try:
        conn.request(
            "GET",
            parts.path.rstrip("/") + "/auth/verify",
            headers={"Authorization": f"Bearer {token}"},
        )
        res = conn.getresponse()
        res.read()
        if res.status not in (200, 204):
            return None
        user = unquote(res.getheader("x-auth-user") or "").strip().lower()
        groups = {unquote(g).strip() for g in (res.getheader("x-auth-groups") or "").split(",")}
        return (user, {g for g in groups if g}) if user else None
    finally:
        conn.close()


class Verifier:
    """Token checks, cached briefly by the token's hash (never the token itself)."""

    def __init__(self, probe: Callable[[str], tuple[str, set[str]] | None] = verify_with_edu_api):
        self.probe = probe
        self.lock = threading.Lock()
        self.cache: dict[str, tuple[float, tuple[str, set[str]] | None]] = {}

    def __call__(self, token: str) -> tuple[str, set[str]] | None:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        with self.lock:
            hit = self.cache.get(key)
            if hit and now - hit[0] < VERIFY_TTL:
                return hit[1]
        try:
            found = self.probe(token)
        except OSError as exc:
            raise AuthError(
                503, "edu_api", f"edulution-API nicht erreichbar ({type(exc).__name__})"
            ) from None
        with self.lock:
            if len(self.cache) > 1000:
                self.cache.clear()
            self.cache[key] = (now, found)
        return found


def identify(
    headers: Mapping[str, str], verify: Callable[[str], tuple[str, set[str]] | None]
) -> Caller:
    """The checked caller of a request, or :class:`AuthError` (401)."""
    user = unquote(headers.get("X-Auth-User") or "").strip().lower()
    if not user:
        raise AuthError(401, "auth", "nicht angemeldet (kein X-Auth-User: nicht über Traefik)")
    if not USER_RE.match(user) or user == "root":
        raise AuthError(401, "auth", "ungültiger Benutzername")
    token = _token(headers)
    if not token:
        raise AuthError(401, "auth", "kein edulution-Token in der Anfrage")
    found = verify(token)
    if found is None:
        raise AuthError(401, "auth", "edulution-Token ungültig oder abgelaufen")
    if found[0] != user:
        raise AuthError(401, "auth", "Token und Anmeldung gehören nicht zur selben Person")
    return Caller(user=user, groups=found[1])


def _origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return parts.scheme, parts.hostname.lower(), port or _DEFAULT_PORTS[parts.scheme]


def check_same_origin(method: str, headers: Mapping[str, str]) -> None:
    """Refuse a state-changing request that a page of another site could have sent."""
    if method.upper() not in STATE_CHANGING:
        return
    ctype = str(headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise AuthError(415, "content_type", "Content-Type application/json required")
    proto = (headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
    host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip()
    own = _origin_of(f"{proto}://{host}")
    for name in ("Origin", "Referer"):
        value = headers.get(name)
        if not value:
            continue
        if own is None or _origin_of(str(value)) != own:
            raise AuthError(403, "origin", f"request from another site refused ({name})")
        return
    raise AuthError(403, "origin", "request without Origin and Referer refused")

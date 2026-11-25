# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP client of one linuxmuster-squid control plane, standard library only.

With a fingerprint the server certificate is pinned: the TLS handshake skips CA and hostname
checks, and the SHA-256 of the certificate the server presented must equal the pin BEFORE
the request (and with it the bearer token) is sent. Without a fingerprint the certificate
must verify against the system CAs and the host name. Plain http is only accepted for a
loopback URL (connections.normalize_url).
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import socket
import ssl
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from .connections import Connection

# Same rule as the control plane's {name} path parameter (api._NAME_PARAM_RE).
INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,62}$")
# A list entry as the API stores it (".example.org") or as an admin types it; the API
# normalizes and validates it again.
DOMAIN_RE = re.compile(r"^\.?[A-Za-z0-9_-]{1,63}(\.[A-Za-z0-9_-]{1,63})*\.?$")
MAX_BODY = 16 * 1024 * 1024
# The answer of the control plane's ClientAllowlist (controlplane/lmnsquid/tls.py).
ALLOWLIST_DETAIL = "client address not allowed"

# What a control plane without the requested endpoint answers (FastAPI's default 404 body); an
# unknown instance answers with its own sentence instead.
NO_ROUTE = "Not Found"
TOO_OLD = (
    "Control Plane zu alt: der Proxy kennt diese Funktion noch nicht. Erst linuxmuster-squid "
    "auf dem Proxy aktualisieren."
)

SHORT = (3.0, 10.0)  # connect, read: overview, status, lists -- never block the page long
LONG = (5.0, 900.0)  # create/patch/update/rollback/reconcile: health-gated, may take minutes


NOT_MODIFIED = object()  # 304: the caller's copy is current


class ControlPlaneError(Exception):
    """A request that did not succeed, in words an admin can act on.

    ``kind``: ``too_old`` (the control plane lacks the endpoint, 404 without a sentence),
    ``unreachable``, ``timeout``, ``fingerprint``, ``tls``, ``auth`` (the control
    plane refused the token), ``allowlist`` (its TLS listener refused this client's address,
    ``tls_allowed_clients``), ``too_large`` (an answer over 16 MiB), ``http`` (any other error
    status) or ``invalid`` (bad input caught before sending).
    """

    def __init__(
        self, kind: str, message: str, status: int | None = None, detail: Any = None
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.detail = detail

    def http_status(self) -> int:
        """The status the plugin answers the browser with.

        401/403 of the control plane never reach the browser as such: the WebUI would read a
        401 as an expired session of its own and log the admin out.
        """
        if self.kind == "invalid":
            return 422
        if self.kind == "too_old":
            return 409
        if self.kind == "timeout":
            return 504
        if self.kind == "http" and self.status in (400, 404, 409, 422):
            return self.status
        return 502

    def as_dict(self) -> dict[str, Any]:
        return {
            "error": self.kind,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
        }


def instance_path(name: str, *rest: str) -> str:
    if not INSTANCE_RE.match(name or ""):
        raise ControlPlaneError("invalid", f"invalid instance name {name!r}")
    return "/".join(["/v1/instances", quote(name, safe="")] + list(rest))


def domain_segment(domain: str) -> str:
    if len(domain or "") > 254 or not DOMAIN_RE.match(domain or ""):
        raise ControlPlaneError("invalid", f"invalid domain {domain!r}")
    return quote(domain, safe="")


def _sha256_hex(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


class ControlPlaneClient:
    """Requests against one :class:`Connection`."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        parts = urlsplit(conn.url)
        self.scheme = parts.scheme
        self.host = parts.hostname or ""
        self.port = parts.port or (443 if parts.scheme == "https" else 80)

    def _ssl_context(self) -> ssl.SSLContext:
        if self.conn.fingerprint:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            # No CA trust: the pin below is the trust anchor, checked before anything is sent.
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def _connect(self, timeouts: tuple[float, float]) -> http.client.HTTPConnection:
        connect_timeout, read_timeout = timeouts
        conn: http.client.HTTPConnection
        if self.scheme == "https":
            conn = http.client.HTTPSConnection(
                self.host, self.port, timeout=connect_timeout, context=self._ssl_context()
            )
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=connect_timeout)
        try:
            conn.connect()
        except socket.timeout:
            conn.close()
            raise ControlPlaneError("timeout", f"{self.conn.url}: connection timed out") from None
        except ssl.SSLCertVerificationError as exc:
            conn.close()
            raise ControlPlaneError(
                "tls", f"{self.conn.url}: certificate not trusted ({exc.verify_message})"
            ) from None
        except ssl.SSLError as exc:
            conn.close()
            raise ControlPlaneError("tls", f"{self.conn.url}: TLS failed ({exc.reason})") from None
        except OSError as exc:
            conn.close()
            raise ControlPlaneError(
                "unreachable", f"{self.conn.url}: not reachable ({exc.strerror or exc})"
            ) from None
        if self.conn.fingerprint:
            # Duck-typed: inside the WebUI gevent's monkey patch replaces the ssl socket class.
            # Without a certificate to hash the comparison below fails, nothing is sent.
            getpeercert = getattr(conn.sock, "getpeercert", None)
            der = getpeercert(binary_form=True) if getpeercert else None
            seen = _sha256_hex(der) if der else ""
            if not hmac.compare_digest(seen, self.conn.fingerprint):
                conn.close()
                raise ControlPlaneError(
                    "fingerprint",
                    f"{self.conn.url}: the server certificate does not match the pinned "
                    "fingerprint; nothing was sent (a new certificate, or someone in between)",
                    detail={"expected": self.conn.fingerprint, "seen": seen},
                )
        if conn.sock is not None:
            conn.sock.settimeout(read_timeout)
        return conn

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: dict[str, Any] | None = None,
        timeouts: tuple[float, float] = SHORT,
        auth: bool = True,
        raw: bytes | None = None,
        text: bool = False,
        etag: str | None = None,
    ) -> Any:
        """Send one request; return the decoded JSON body (``None`` for an empty one).

        ``raw`` is sent as ``application/octet-stream`` (a keytab for ``PUT /v1/secrets``).
        ``text``: a successful answer is returned as text (the activity log's CSV export).
        ``etag``: sent as ``If-None-Match``; an unchanged answer (304) returns
        :data:`NOT_MODIFIED`, a JSON object answer carries the server's ETag as ``_etag``.
        """
        if query:
            path = f"{path}?{urlencode({k: v for k, v in query.items() if v is not None})}"
        headers = {"Accept": "application/json"}
        if etag:
            headers["If-None-Match"] = etag
        if auth:
            headers["Authorization"] = f"Bearer {self.conn.token}"
        payload = None
        if raw is not None:
            payload = raw
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = self._connect(timeouts)
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(MAX_BODY + 1)
        except socket.timeout:
            raise ControlPlaneError(
                "timeout", f"{self.conn.url}: no answer within {timeouts[1]:.0f}s"
            ) from None
        except (OSError, http.client.HTTPException) as exc:
            raise ControlPlaneError("unreachable", f"{self.conn.url}: {exc}") from None
        finally:
            conn.close()
        if len(raw) > MAX_BODY:
            raise ControlPlaneError("too_large", f"{self.conn.url}: answer too large", resp.status)
        data: Any = None
        if resp.status == 304:
            return NOT_MODIFIED
        if text and resp.status < 400:
            return raw.decode("utf-8", "replace")
        if raw:
            try:
                data = json.loads(raw)
            except ValueError:
                data = raw.decode("utf-8", "replace")[:2000]
        if resp.status >= 400:
            detail = data.get("detail") if isinstance(data, dict) else data
            if resp.status == 403 and detail == ALLOWLIST_DETAIL:
                raise ControlPlaneError(
                    "allowlist",
                    f"{self.conn.url}: the proxy host refuses this server's address "
                    "(tls_allowed_clients); allow the address the school server uses there: "
                    "lmnsquid tls enable --bind-host <proxy address> --allow <address>",
                    resp.status,
                    detail,
                )
            if resp.status in (401, 403):
                raise ControlPlaneError(
                    "auth",
                    f"{self.conn.url}: the control plane refused the token ({resp.status})",
                    resp.status,
                    detail,
                )
            if resp.status == 404 and detail == NO_ROUTE:
                raise ControlPlaneError("too_old", TOO_OLD, resp.status)
            raise ControlPlaneError(
                "http", f"{self.conn.url}: {resp.status} {resp.reason}", resp.status, detail
            )
        if isinstance(data, dict) and resp.getheader("ETag"):
            data["_etag"] = resp.getheader("ETag")
        return data

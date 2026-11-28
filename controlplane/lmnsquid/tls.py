# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Optional TLS listener of the control plane (ADR-018).

Off unless ``tls_bind_host`` is set. Then a second uvicorn server serves the same app over
TLS on that management address, next to the unchanged plain listener on ``bind_host``
(127.0.0.1, which the CLI and the maintainer scripts use). The certificate is the self-signed
one the postinst made; clients pin its SHA-256 fingerprint (``lmnsquid tls fingerprint``).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import ssl
from pathlib import Path
from typing import Any, Awaitable, Callable, MutableMapping

from .config import Settings

log = logging.getLogger("lmnsquid")

_PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class TLSConfigError(ValueError):
    """The TLS settings cannot be used; the service refuses to start (no silent fallback)."""


def fingerprint_sha256(cert_file: str) -> str:
    """SHA-256 over the DER form of the first certificate in ``cert_file``, as ``AA:BB:...``.

    The same value ``openssl x509 -noout -fingerprint -sha256`` prints.
    """
    match = _PEM_CERT.search(Path(cert_file).read_text(encoding="ascii"))
    if match is None:
        raise ValueError(f"{cert_file}: no PEM certificate found")
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(match.group(0))).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def check_tls_settings(settings: Settings) -> list[Network]:
    """Validate the TLS listener settings; return the client allowlist (empty = everyone).

    Raises :class:`TLSConfigError` with a sentence for the journal. Only called when
    ``tls_bind_host`` is set.
    """
    host = settings.tls_bind_host or ""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        raise TLSConfigError(
            f"tls_bind_host {host!r} is not an IP address: name the management address"
        ) from None
    if addr.is_unspecified:
        # Every interface would expose a root-equivalent API (Docker socket); the listener
        # must be pinned to the management network on purpose.
        raise TLSConfigError(
            f"tls_bind_host {host} binds every interface: refused, name the management address"
        )
    if not 1 <= settings.tls_bind_port <= 65535:
        raise TLSConfigError(f"tls_bind_port {settings.tls_bind_port} out of range")
    if host == settings.bind_host and settings.tls_bind_port == settings.bind_port:
        raise TLSConfigError("tls_bind_host:tls_bind_port is the same as bind_host:bind_port")
    for label, path in (
        ("tls_cert_file", settings.tls_cert_file),
        ("tls_key_file", settings.tls_key_file),
    ):
        if not os.access(path, os.R_OK):
            raise TLSConfigError(f"{label} {path} is missing or not readable")
    key_mode = os.stat(settings.tls_key_file).st_mode
    if key_mode & 0o077:
        log.warning(
            "TLS key %s is group/world accessible (mode %o): chmod 600",
            settings.tls_key_file,
            key_mode & 0o777,
        )
    try:
        fingerprint_sha256(settings.tls_cert_file)
    except (OSError, ValueError) as exc:
        raise TLSConfigError(f"tls_cert_file: {exc}") from exc
    networks: list[Network] = []
    for entry in settings.tls_allowed_clients:
        try:
            networks.append(ipaddress.ip_network(str(entry), strict=False))
        except ValueError:
            raise TLSConfigError(
                f"tls_allowed_clients: {entry!r} is not an address or CIDR"
            ) from None
    return networks


class ClientAllowlist:
    """ASGI middleware for the TLS listener: answer 403 unless the peer is in ``networks``.

    Wraps only the TLS server's app; the loopback listener is not affected.
    """

    def __init__(self, app: ASGIApp, networks: list[Network]) -> None:
        self.app = app
        self.networks = networks

    def allowed(self, host: str | None) -> bool:
        if host is None:
            return False
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in self.networks)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            host = client[0] if client else None
            if not self.allowed(host):
                log.warning("TLS listener: refused client %s (not in tls_allowed_clients)", host)
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = json.dumps({"detail": "client address not allowed"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)

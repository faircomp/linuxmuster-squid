# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The list of control-plane connections the plugin manages (one per proxy server).

Stored in one YAML file, ``0600`` root (the WebUI worker of a global administrator runs as
root), written atomically under a lock. Tokens never leave this module towards the browser:
:meth:`Connection.public` reports only whether one is set.
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import yaml

CONFIG_PATH = "/etc/linuxmuster-squid-webui/config.yml"

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# Route words of the plugin that a connection name must not shadow.
RESERVED_NAMES = frozenset({"connections", "setup", "jobs", "site"})
# School names as the control plane accepts them for `school` (models._NAME_RE).
SCHOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,30}$")
TOKEN_RE = re.compile(r"^[\x21-\x7e]{16,512}$")
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
FQDN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
DISPLAY_MAX = 64


class ConnectionConfigError(ValueError):
    """Invalid connection data; ``field`` names the form field."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message


def normalize_fingerprint(value: str) -> str:
    """``AA:BB:..`` (openssl, ``lmnsquid tls fingerprint``) or plain hex -> 64 lower-case hex."""
    raw = re.sub(r"[\s:]", "", value or "").lower()
    if raw.startswith("sha256="):
        raw = raw[len("sha256=") :]
    if raw and not FINGERPRINT_RE.match(raw):
        raise ConnectionConfigError(
            "fingerprint", "fingerprint must be a SHA-256 fingerprint (64 hex digits)"
        )
    return raw


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_url(value: str) -> str:
    """``https://host[:port]`` (or ``http://`` for a loopback host only), nothing else."""
    try:
        parts = urlsplit((value or "").strip())
        port = parts.port
    except ValueError:
        raise ConnectionConfigError("url", "invalid URL") from None
    host = parts.hostname or ""
    if parts.scheme not in ("https", "http") or not host:
        raise ConnectionConfigError("url", "URL must be https://<host>[:<port>]")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ConnectionConfigError("url", "URL must not carry credentials, query or fragment")
    if parts.path not in ("", "/"):
        raise ConnectionConfigError("url", "URL must not carry a path")
    if parts.scheme == "http" and not _is_loopback(host):
        # The bearer token is root-equivalent on the proxy host: never in clear over a network.
        raise ConnectionConfigError("url", "plain http is allowed for a loopback address only")
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{shown}" + (f":{port}" if port else "")


@dataclass
class Connection:
    """One control plane: where it is, how to authenticate, which certificate to expect."""

    name: str
    url: str
    token: str
    display_name: str = ""
    fingerprint: str = ""
    schools: list[str] = field(default_factory=list)
    fqdn: str = ""  # the proxy host's name (SPN host), set by the setup or by hand

    def public(self) -> dict[str, Any]:
        """What the browser may see: everything but the token."""
        return {
            "name": self.name,
            "display_name": self.display_name or self.name,
            "url": self.url,
            "fingerprint": self.fingerprint,
            "schools": list(self.schools),
            "fqdn": self.fqdn,
            "token_set": bool(self.token),
        }

    def stored(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "url": self.url,
            "token": self.token,
            "fingerprint": self.fingerprint,
            "schools": list(self.schools),
            "fqdn": self.fqdn,
        }


def validate(data: dict[str, Any], existing: Connection | None = None) -> Connection:
    """Build a :class:`Connection` from form/file data; raise :class:`ConnectionConfigError`.

    With ``existing`` (an update) the name stays and an empty or missing token keeps the
    stored one, so the browser never needs to know it.
    """
    if not isinstance(data, dict):
        raise ConnectionConfigError("", "connection must be an object")
    name = existing.name if existing else str(data.get("name") or "")
    if not NAME_RE.match(name) or name in RESERVED_NAMES:
        raise ConnectionConfigError(
            "name",
            "name: lower-case letters, digits and hyphens, at most 32 characters, "
            "not connections/setup/jobs/site",
        )
    display = str(data.get("display_name") or "").strip()
    if len(display) > DISPLAY_MAX or any(ord(c) < 32 for c in display):
        raise ConnectionConfigError(
            "display_name", f"display name: at most {DISPLAY_MAX} characters"
        )
    url = normalize_url(str(data.get("url") or ""))
    token = str(data.get("token") or "")
    if not token and existing is not None:
        token = existing.token
    if not TOKEN_RE.match(token):
        raise ConnectionConfigError(
            "token", "token must be 16-512 printable characters without spaces"
        )
    fingerprint = normalize_fingerprint(str(data.get("fingerprint") or ""))
    schools_raw = data.get("schools") or []
    if isinstance(schools_raw, str):
        schools_raw = [s for s in re.split(r"[,\s]+", schools_raw) if s]
    if not isinstance(schools_raw, list):
        raise ConnectionConfigError("schools", "schools must be a list")
    schools: list[str] = []
    for school in schools_raw:
        school = str(school)
        if not SCHOOL_RE.match(school):
            raise ConnectionConfigError("schools", f"invalid school name {school!r}")
        if school not in schools:
            schools.append(school)
    fqdn = str(data.get("fqdn") or "").strip().lower().rstrip(".")
    if fqdn and not FQDN_RE.match(fqdn):
        raise ConnectionConfigError("fqdn", "fqdn must be a fully qualified host name")
    return Connection(name, url, token, display, fingerprint, schools, fqdn)


class ConnectionStore:
    """Read and change the connection file."""

    def __init__(self, path: str = CONFIG_PATH) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Connection]:
        if not self.path.exists():
            return {}
        data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        entries = data.get("connections") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ConnectionConfigError("", f"{self.path}: 'connections' must be a list")
        result: dict[str, Connection] = {}
        for entry in entries:
            conn = validate(entry)
            if conn.name in result:
                raise ConnectionConfigError("name", f"{self.path}: duplicate name {conn.name!r}")
            result[conn.name] = conn
        return result

    def get(self, name: str) -> Connection | None:
        # An unknown or malformed name is simply not found: never a fallback to another one.
        if not NAME_RE.match(name or ""):
            return None
        return self.load().get(name)

    def add(self, data: dict[str, Any]) -> Connection:
        with self._locked():
            conns = self.load()
            conn = validate(data)
            if conn.name in conns:
                raise ConnectionConfigError("name", f"connection {conn.name!r} exists already")
            conns[conn.name] = conn
            self._save(conns)
            return conn

    def update(self, name: str, data: dict[str, Any]) -> Connection | None:
        with self._locked():
            conns = self.load()
            if name not in conns:
                return None
            conn = validate(data, existing=conns[name])
            conns[name] = conn
            self._save(conns)
            return conn

    def remove(self, name: str) -> bool:
        with self._locked():
            conns = self.load()
            if conns.pop(name, None) is None:
                return False
            self._save(conns)
            return True

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            self.path.parent / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _save(self, conns: dict[str, Connection]) -> None:
        text = yaml.safe_dump(
            {"connections": [c.stored() for c in conns.values()]},
            sort_keys=False,
            allow_unicode=True,
        )
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".config.", suffix=".tmp")
        try:
            # mkstemp creates the file 0600: the tokens are never readable by anyone else.
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

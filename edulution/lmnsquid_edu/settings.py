# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The plugin's own settings: the school server (DC) and the read-only directory account.

Stored in one JSON file in the plugin's volume (``0600``, the container's user), written
atomically under a lock, like the connection file. The bind password is write-only: it never
leaves this module towards the browser (:meth:`Settings.public` says only whether one is set).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

DATA_DIR = os.environ.get("LMNSQUID_EDU_DATA", "/var/lib/lmn-squid-edu")
DN_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9-]*=[^,=\x00-\x1f]+,)*[A-Za-z][A-Za-z0-9-]*=[^,=\x00-\x1f]+$"
)
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
TZ_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}$")
PASSWORD_MAX = 256


class SettingsError(ValueError):
    """Invalid settings; ``field`` names the form field."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message


def normalize_fingerprint(value: str) -> str:
    """SHA-256 of a certificate: 64 hex digits, with or without colons, any case."""
    text = re.sub(r"[\s:]", "", str(value or "")).lower()
    if text.startswith("sha256="):
        text = text[7:]
    if not FINGERPRINT_RE.match(text):
        raise SettingsError("ldap_fingerprint", "SHA-256-Fingerabdruck (64 Hexziffern) erwartet")
    return text


def cert_fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def colon(fp: str) -> str:
    return ":".join(fp[i : i + 2] for i in range(0, len(fp), 2)).upper()


@dataclass
class Settings:
    dc_host: str = ""
    ldap_url: str = ""
    base_dn: str = ""
    bind_dn: str = ""
    bind_password: str = ""
    ldap_fingerprint: str = ""
    timezone: str = "Europe/Berlin"

    @property
    def configured(self) -> bool:
        return bool(
            self.dc_host
            and self.ldap_url
            and self.base_dn
            and self.bind_dn
            and self.bind_password
            and self.ldap_fingerprint
        )

    @property
    def domain(self) -> str:
        """dc=dev,dc=lmschule,dc=de -> dev.lmschule.de"""
        parts = [p.split("=", 1)[1] for p in self.base_dn.split(",") if p.lower().startswith("dc=")]
        return ".".join(parts).lower()

    def public(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "dc_host": self.dc_host,
            "ldap_url": self.ldap_url,
            "base_dn": self.base_dn,
            "bind_dn": self.bind_dn,
            "password_set": bool(self.bind_password),
            "ldap_fingerprint": colon(self.ldap_fingerprint) if self.ldap_fingerprint else "",
            "timezone": self.timezone,
        }


def ldap_url(value: str) -> str:
    """ldaps://host[:port] only: the bind password never travels in clear."""
    text = str(value or "").strip()
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme != "ldaps" or not parts.hostname or port == -1 or parts.path not in ("", "/"):
        raise SettingsError("ldap_url", "ldaps://<Schulserver>[:636] erwartet")
    return f"ldaps://{parts.hostname}" + (f":{port}" if port else "")


def validate(data: dict[str, Any], old: Settings) -> Settings:
    new = Settings(**asdict(old))
    if "dc_host" in data:
        try:
            new.dc_host = str(ipaddress.IPv4Address(str(data["dc_host"]).strip()))
        except ValueError:
            raise SettingsError("dc_host", "IPv4-Adresse des Schulservers erwartet") from None
    if "ldap_url" in data:
        new.ldap_url = ldap_url(data["ldap_url"])
    for key in ("base_dn", "bind_dn"):
        if key in data:
            value = str(data[key] or "").strip()
            if not DN_RE.match(value) or len(value) > 512:
                raise SettingsError(key, "DN der Form CN=…,OU=…,DC=… erwartet")
            setattr(new, key, value)
    if data.get("password"):
        password = str(data["password"])
        if len(password) > PASSWORD_MAX or any(c in password for c in "\x00\r\n"):
            raise SettingsError("password", "ungültiges Passwort")
        new.bind_password = password
    if "ldap_fingerprint" in data:
        new.ldap_fingerprint = (
            normalize_fingerprint(data["ldap_fingerprint"]) if data["ldap_fingerprint"] else ""
        )
    if "timezone" in data:
        zone = str(data["timezone"] or "").strip()
        if not TZ_RE.match(zone):
            raise SettingsError("timezone", "Zeitzone wie Europe/Berlin erwartet")
        new.timezone = zone
    if new.base_dn and new.bind_dn and not new.bind_dn.lower().endswith(new.base_dn.lower()):
        raise SettingsError("bind_dn", "Das Konto liegt nicht unter der Basis-DN")
    if new.ldap_url != old.ldap_url and "ldap_fingerprint" not in data:
        new.ldap_fingerprint = ""  # another server: its certificate must be confirmed again
    return new


class SettingsStore:
    def __init__(self, path: str | None = None) -> None:
        self.path = Path(path or os.path.join(DATA_DIR, "settings.json"))

    def load(self) -> Settings:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return Settings()
        except (OSError, ValueError) as exc:
            raise SettingsError("file", f"{self.path} nicht lesbar: {exc}") from None
        known = {k: str(v) for k, v in raw.items() if k in Settings.__dataclass_fields__}
        return Settings(**known)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            self.path.parent / ".settings.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def update(self, data: dict[str, Any]) -> Settings:
        with self._locked():
            new = validate(data, self.load())
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".settings-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    os.fchmod(fh.fileno(), 0o600)
                    json.dump(asdict(new), fh)
                os.replace(tmp, self.path)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
                raise
            return new

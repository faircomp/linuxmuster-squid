# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The list of control-plane connections the plugin manages (one per proxy server).

Stored in one YAML file, ``0600`` root (the WebUI worker of a global administrator runs as
root), written atomically under a lock. Tokens never leave this module towards the browser:
:meth:`Connection.public` reports only whether one is set.

The file carries a format ``version`` (:data:`FORMAT_VERSION`; a file without one is version 1)
and goes through :func:`migrate` when it is read, so a later release can change the format
without breaking an existing file. An entry that does not validate (a hand edit, or a rule a
later release tightened) is kept in the file unchanged and reported as broken, with its reason;
it never blocks the other connections and can be removed from the WebUI. Only a file that is not
YAML at all, or of a newer format, stops every change, with a message naming file and line.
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
FORMAT_VERSION = 1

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
    """Invalid connection data; ``field`` names the form field, ``code`` a specific rule."""

    def __init__(self, field_name: str, message: str, code: str = "") -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message
        self.code = code


class ConnectionFileError(ConnectionConfigError):
    """The connection file as a whole cannot be used (not YAML, newer format): fix it by hand."""

    def __init__(self, message: str) -> None:
        super().__init__("", message, code="file")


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
    stored one, so the browser never needs to know it, but only while address and pinned
    certificate stay the same: the token is root-equivalent on the proxy host, so a request
    that points the connection elsewhere must carry it again (otherwise the WebUI would send
    the stored token to whatever host the request names).
    """
    if not isinstance(data, dict):
        raise ConnectionConfigError("", "connection must be an object")
    if existing is not None:
        # An update changes only the fields it names: one the form does not send (fqdn, set
        # by the setup) keeps its stored value instead of being cleared. The token has its
        # own rule below (empty = keep, only for the same address and pin).
        stored = existing.stored()
        data = {**{k: v for k, v in stored.items() if k != "token"}, **data}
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
    fingerprint = normalize_fingerprint(str(data.get("fingerprint") or ""))
    token = str(data.get("token") or "")
    if not token and existing is not None:
        if url != existing.url or fingerprint != existing.fingerprint:
            raise ConnectionConfigError(
                "token",
                "Adresse oder Zertifikat geändert: bitte das Token erneut eingeben.",
                code="token_reentry",
            )
        token = existing.token
    if not TOKEN_RE.match(token):
        raise ConnectionConfigError(
            "token", "token must be 16-512 printable characters without spaces"
        )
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


@dataclass
class BrokenEntry:
    """An entry of the file that does not validate; kept as it is until it is removed."""

    index: int
    raw: Any
    reason: str

    @property
    def key(self) -> str:
        # Not a valid connection name (no "_" allowed there): never shadows a connection.
        return f"_{self.index}"

    def public(self) -> dict[str, Any]:
        found = self.raw.get("name") if isinstance(self.raw, dict) else None
        shown = str(found)[:DISPLAY_MAX] if found else f"Eintrag {self.index + 1}"
        return {
            "name": self.key,
            "display_name": shown,
            "url": "",
            "fingerprint": "",
            "schools": [],
            "fqdn": "",
            "token_set": False,
            "broken": True,
            "problem": self.reason,
        }


Item = Connection | BrokenEntry


def migrate(data: dict[str, Any], version: int) -> dict[str, Any]:
    """Bring the file content of format ``version`` to :data:`FORMAT_VERSION`.

    Version 1 is the first format (7.3.11); a later format adds its step here.
    """
    return data


class ConnectionStore:
    """Read and change the connection file."""

    def __init__(self, path: str = CONFIG_PATH) -> None:
        self.path = Path(path)

    def _file_error(self, what: str) -> ConnectionFileError:
        return ConnectionFileError(
            f"{self.path}: {what}. Bitte die Datei von Hand korrigieren; "
            "bis dahin lassen sich keine Verbindungen ändern."
        )

    def items(self) -> list[Item]:
        """Every entry of the file in its order: a Connection or a BrokenEntry."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as exc:
            raise self._file_error(f"nicht lesbar ({exc})") from None
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f" in Zeile {mark.line + 1}" if mark is not None else ""
            problem = getattr(exc, "problem", None) or type(exc).__name__
            raise self._file_error(f"kein gültiges YAML{where} ({problem})") from None
        if data is None:
            return []
        if not isinstance(data, dict):
            raise self._file_error("erwartet wird 'version: 1' und eine Liste 'connections:'")
        version = data.get("version", 1)
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise self._file_error(f"ungültige Format-Version {version!r}")
        if version > FORMAT_VERSION:
            raise self._file_error(
                f"Format-Version {version} stammt von einem neueren Plugin "
                f"(dieses kennt bis {FORMAT_VERSION})"
            )
        data = migrate(data, version)
        entries = data.get("connections")
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise self._file_error("'connections' muss eine Liste sein")
        result: list[Item] = []
        seen: set[str] = set()
        for index, entry in enumerate(entries):
            try:
                conn = validate(entry)
            except ConnectionConfigError as exc:
                result.append(BrokenEntry(index, entry, exc.message))
                continue
            if conn.name in seen:
                result.append(BrokenEntry(index, entry, f"doppelter Name {conn.name!r}"))
                continue
            seen.add(conn.name)
            result.append(conn)
        return result

    def load(self) -> dict[str, Connection]:
        """The valid connections by name (broken entries are left out, see :meth:`broken`)."""
        return {i.name: i for i in self.items() if isinstance(i, Connection)}

    def broken(self) -> list[BrokenEntry]:
        return [i for i in self.items() if isinstance(i, BrokenEntry)]

    def get(self, name: str) -> Connection | None:
        # An unknown or malformed name is simply not found: never a fallback to another one.
        if not NAME_RE.match(name or ""):
            return None
        return self.load().get(name)

    def add(self, data: dict[str, Any]) -> Connection:
        with self._locked():
            items = self.items()
            conn = validate(data)
            if any(isinstance(i, Connection) and i.name == conn.name for i in items):
                raise ConnectionConfigError("name", f"connection {conn.name!r} exists already")
            items.append(conn)
            self._save(items)
            return conn

    def update(self, name: str, data: dict[str, Any]) -> Connection | None:
        with self._locked():
            items = self.items()
            for pos, item in enumerate(items):
                if isinstance(item, Connection) and item.name == name:
                    conn = validate(data, existing=item)
                    items[pos] = conn
                    self._save(items)
                    return conn
            return None

    def set_fields(self, name: str, **fields: Any) -> Connection | None:
        """Change only ``fields`` of the stored connection, re-read under the lock.

        For background jobs: they must not write back a copy read minutes earlier, which
        would undo an edit the admin made meanwhile.
        """
        with self._locked():
            items = self.items()
            for pos, item in enumerate(items):
                if isinstance(item, Connection) and item.name == name:
                    data = {**item.stored(), **fields}
                    data["token"] = item.token
                    conn = validate(data, existing=item)
                    items[pos] = conn
                    self._save(items)
                    return conn
            return None

    def remove(self, name: str) -> Connection | BrokenEntry | None:
        """Remove the connection ``name`` or the broken entry ``_<index>``; return it."""
        with self._locked():
            items = self.items()
            for pos, item in enumerate(items):
                key = item.name if isinstance(item, Connection) else item.key
                if key == name:
                    del items[pos]
                    self._save(items)
                    return item
            return None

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

    def _save(self, items: list[Item]) -> None:
        entries = [i.stored() if isinstance(i, Connection) else i.raw for i in items]
        text = yaml.safe_dump(
            {"version": FORMAT_VERSION, "connections": entries},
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

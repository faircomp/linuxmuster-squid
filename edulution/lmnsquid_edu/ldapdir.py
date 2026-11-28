# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The AD as the scope of the activity view needs it, read over LDAPS (ADR-024).

The edulution plugin does not run on the DC, so it cannot use linuxmusterTools as the WebUI's
bridge does. It reads the same attributes with a read-only bind account over LDAPS, and hands
:func:`lmn_squid.activity_scope.scope_for` the same shapes linuxmusterTools' models produce:
``schoolclasses`` and ``projects`` are taken from ``memberOf`` by the rules of
``LMNUserMixin.extract_schoolclasses``/``extract_projects`` (a group below ``OU=Students`` that
is no ``-teachers``/``-parents``/``-students`` group is a class; one below ``OU=Projects`` a
project), the users of a school are those below ``OU=<school>,OU=SCHOOLS`` (``/rawusers`` with
``school``), a project's groups its ``sophomorixMemberGroups`` and ``sophomorixAdminGroups``.

The server certificate is pinned (SHA-256 of the certificate, confirmed by the administrator in
the settings): the TLS handshake trusts no CA, and the bind (with the password) happens only
after the presented certificate matched the pin.
"""

from __future__ import annotations

import logging
import socket
import ssl
from typing import Any
from urllib.parse import urlsplit

from lmn_squid.activity_scope import DirectoryError

from .settings import Settings, cert_fingerprint

logger = logging.getLogger("lmnsquid_edu.ldap")

TIMEOUT = 10
ROLES = (
    "globaladministrator",
    "schooladministrator",
    "teacher",
    "student",
    "parent",
    "staff",
)
ATTRS = [
    "sAMAccountName",
    "sophomorixRole",
    "sophomorixSchoolname",
    "displayName",
    "givenName",
    "sn",
    "memberOf",
]
MESSAGE = (
    "Das Benutzerverzeichnis (AD) konnte nicht gelesen werden (Einzelheiten: docker logs "
    "edulution-plugin-lmn-squid). Beheben können es Global-Administratoren in der App "
    "Squid-Proxy unter „Schulserver und Verzeichnis“."
)


def _common_name(dn: str) -> str:
    first = dn.split(",", 1)[0]
    return first.split("=", 1)[1] if first.upper().startswith("CN=") else ""


def schoolclasses(member_of: list[str]) -> list[str]:
    """linuxmusterTools' LMNUserMixin.extract_schoolclasses (lmn73)."""
    found = []
    for dn in member_of:
        if (
            "OU=Students" in dn
            and "-teachers," not in dn
            and "-parents," not in dn
            and "-students," not in dn
        ):
            name = _common_name(dn)
            if name:
                found.append(name)
    return sorted(found)


def projects(member_of: list[str]) -> list[str]:
    """linuxmusterTools' LMNUserMixin.extract_projects (lmn73)."""
    return sorted(n for n in (_common_name(dn) for dn in member_of if "OU=Projects" in dn) if n)


def host_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    return parts.hostname or "", parts.port or 636


def fetch_certificate(url: str, timeout: float = TIMEOUT) -> dict[str, str]:
    """The certificate the LDAPS server presents (nothing is sent but the TLS handshake)."""
    from cryptography import x509

    host, port = host_port(url)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True) or b""
    cert = x509.load_der_x509_certificate(der)
    from .settings import colon

    return {
        "fingerprint": colon(cert_fingerprint(der)),
        "subject": cert.subject.rfc4514_string(),
        "not_after": cert.not_valid_after_utc.strftime("%Y-%m-%d"),
    }


class LdapsDirectory:
    """:class:`lmn_squid.activity_scope.Directory` over LDAPS with a pinned certificate."""

    def __init__(self, settings: Settings) -> None:
        if not settings.configured:
            raise DirectoryError(
                "Schulserver und Verzeichnis sind im Plugin noch nicht eingerichtet "
                "(Squid-Proxy → Schulserver und Verzeichnis)."
            )
        self.settings = settings

    # ------------------------------------------------------------------ plumbing
    def _connection(self) -> Any:
        import ldap3

        host, port = host_port(self.settings.ldap_url)
        tls = ldap3.Tls(validate=ssl.CERT_NONE, version=ssl.PROTOCOL_TLS_CLIENT)
        server = ldap3.Server(
            host,
            port=port,
            use_ssl=True,
            tls=tls,
            connect_timeout=TIMEOUT,
            get_info=ldap3.NONE,
        )
        conn = ldap3.Connection(
            server,
            user=self.settings.bind_dn,
            password=self.settings.bind_password,
            auto_bind=ldap3.AUTO_BIND_NONE,
            receive_timeout=TIMEOUT,
            raise_exceptions=True,
            read_only=True,
        )
        conn.open()
        der = conn.socket.getpeercert(binary_form=True) or b""
        if cert_fingerprint(der) != self.settings.ldap_fingerprint:
            conn.unbind()
            logger.error("LDAPS certificate of %s does not match the pin: not bound", host)
            raise DirectoryError(
                "Das Zertifikat des LDAP-Servers passt nicht zum bestätigten Fingerabdruck; "
                "nichts gesendet. In den Einstellungen neu holen und vergleichen."
            )
        conn.bind()
        return conn

    def _search(
        self, base: str, flt: str, attrs: list[str], scope: str = "SUBTREE"
    ) -> list[dict[str, list[Any]]]:
        import ldap3

        try:
            conn = self._connection()
            try:
                entries = conn.extend.standard.paged_search(
                    base,
                    flt,
                    search_scope=getattr(ldap3, scope),
                    attributes=attrs,
                    paged_size=500,
                    generator=False,
                )
                return [
                    {k: list(v) if isinstance(v, list) else [v] for k, v in e["attributes"].items()}
                    | {"dn": [e.get("dn", "")]}
                    for e in entries
                    if e.get("type") == "searchResEntry"
                ]
            finally:
                conn.unbind()
        except DirectoryError:
            raise
        except Exception as exc:  # noqa: BLE001 - socket, TLS and LDAP errors: one message
            logger.error("LDAP %s (%s): %s: %s", base, flt[:80], type(exc).__name__, exc)
            raise DirectoryError(MESSAGE) from None

    def _school_base(self, school: str) -> str:
        from ldap3.utils.dn import escape_rdn

        return f"OU={escape_rdn(school)},OU=SCHOOLS,{self.settings.base_dn}"

    @staticmethod
    def _user(entry: dict[str, list[Any]]) -> dict[str, Any]:
        member_of = [str(v) for v in entry.get("memberOf", [])]
        user = {k: entry.get(k, []) for k in ATTRS if k != "memberOf"}
        user["schoolclasses"] = schoolclasses(member_of)
        user["projects"] = projects(member_of)
        return user

    # ------------------------------------------------------------------ Directory
    def person(self, name: str) -> dict[str, Any] | None:
        from ldap3.utils.conv import escape_filter_chars

        found = self._search(
            self.settings.base_dn,
            f"(&(objectClass=user)(sAMAccountName={escape_filter_chars(name)}))",
            ATTRS,
        )
        if len(found) != 1:
            return None
        return self._user(found[0])

    def school_users(self, school: str) -> list[dict[str, Any]]:
        roles = "".join(f"(sophomorixRole={r})" for r in ROLES)
        found = self._search(self._school_base(school), f"(&(objectClass=user)(|{roles}))", ATTRS)
        return [self._user(e) for e in found]

    def project_groups(self, school: str, project: str) -> list[str]:
        from ldap3.utils.conv import escape_filter_chars

        found = self._search(
            self._school_base(school),
            f"(&(cn={escape_filter_chars(project)})(sophomorixType=project))",
            ["sophomorixMemberGroups", "sophomorixAdminGroups"],
        )
        if not found:
            return []
        return [str(v) for v in found[0].get("sophomorixMemberGroups", [])] + [
            str(v) for v in found[0].get("sophomorixAdminGroups", [])
        ]

    # ------------------------------------------------------------------ site facts
    def schools(self) -> list[str]:
        found = self._search(
            f"OU=SCHOOLS,{self.settings.base_dn}",
            "(objectClass=organizationalUnit)",
            ["ou"],
            scope="LEVEL",
        )
        names = sorted(str((e.get("ou") or [""])[0]) for e in found)
        return sorted((n for n in names if n), key=lambda s: (s != "default-school", s))

    def server_fqdn(self) -> str:
        """The DC's own name (rootDSE dnsHostName), '' if the server does not say."""
        found = self._search("", "(objectClass=*)", ["dnsHostName"], scope="BASE")
        value = (found[0].get("dnsHostName") or [""])[0] if found else ""
        return str(value).lower()

    def count_users(self, school: str) -> int:
        return len(self.school_users(school))

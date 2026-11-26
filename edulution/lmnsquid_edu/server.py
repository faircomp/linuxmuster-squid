# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP server of the edulution plugin (behind Traefik, ``/plugin/lmn-squid`` stripped).

- ``/manage/`` and ``/activity/``: the two pages (one app tile each), ``/static/...`` their
  files, ``/healthz`` for Docker's health check (no data).
- ``/api/lmn/squid/...``: the management routes of the WebUI plugin (``manage_core``), plus
  the routes that differ on this host (settings, DC actions, setup, jobs, keytab) — global
  administrators only.
- ``/api/lmn/squid-activity/...``: the activity view (``activity_core``), scope from the AD.

Every API request is identified first (:mod:`auth`); state-changing ones are checked for
their origin. Answers are JSON; tokens, pins of the proxies' tokens and passwords never are in
one. Standard library HTTP server with one thread per request: the users are a school's
administrators and teachers, and the slow parts (proxies, SSH) wait on the network.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, unquote, urlsplit

from lmn_squid import activity_core, jobs, manage_core, sshsetup
from lmn_squid import keytab as keytab_mod
from lmn_squid.activity_core import ActivityService, ServiceError
from lmn_squid.activity_scope import CACHE, PERSON_CACHE_SECONDS, ROLES, DirectoryError
from lmn_squid.connections import NAME_RE, RESERVED_NAMES, ConnectionStore

from . import auth, dc, settings as settings_mod
from .ldapdir import LdapsDirectory, fetch_certificate

logger = logging.getLogger("lmnsquid_edu")

DATA_DIR = settings_mod.DATA_DIR
STATIC_DIR = Path(os.environ.get("LMNSQUID_EDU_STATIC", "/opt/lmn-squid-edu/static"))
PACKAGE_DIR = os.environ.get("LMNSQUID_EDU_PACKAGES", "/opt/lmn-squid-edu/packages")
JOB_DIR = os.environ.get("LMNSQUID_EDU_JOBS", "/run/lmn_squid/jobs")
RUNNER = str(Path(__file__).resolve().parent / "runner.py")
# the edulution host's own address as the proxies see it (their TLS allowlist)
EDU_HOST_IP = os.environ.get("LMNSQUID_EDU_HOST_IP", "")
MANAGE = "/api/lmn/squid"
ACTIVITY = "/api/lmn/squid-activity"
MAX_BODY = 1024 * 1024
DC_LOGIN_WAIT = 30.0  # the keytab route waits this long for the job's DC login
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; "
    "form-action 'none'"
)
# A page answer: the same, plus one nonce for the <style> elements the UI libraries insert
# (Radix' scroll lock; the page hands the nonce to them from <meta property="csp-nonce">).
# No inline script is allowed, the nonce is for styles only.
PAGE_CSP = CSP.replace("style-src 'self'", "style-src 'self' 'nonce-{nonce}'")
NONCE_MARK = b"__CSP_NONCE__"
PAGES = {"manage": "manage.html", "activity": "activity.html"}
# the routes that repair the directory settings: reachable while the AD cannot be read
SETTINGS_ROUTES = frozenset({"settings_get", "settings_put", "settings_cert", "settings_test"})
DIRECTORY_REPAIR = (
    "Das Benutzerverzeichnis (AD) ist nicht lesbar: Zertifikat des Schulservers erneuert, "
    "Passwort des Lesekontos geändert oder Schulserver nicht erreichbar. Bis das behoben ist, "
    "geht nur der Bereich „Schulserver und Verzeichnis“: dort das LDAPS-Zertifikat neu holen "
    "und vergleichen, das Passwort neu eintragen und „Verbindung testen“."
)
BREAKGLASS_LIMIT = (
    "Solange das Benutzerverzeichnis (AD) nicht lesbar ist, lassen sich nur Zertifikat, "
    "Passwort und Port des eingetragenen Schulservers ändern. Einen anderen Server, eine andere "
    "Basis- oder Bind-DN erst, wenn das AD wieder antwortet."
)
DIRECTORY_DOWN = (
    "Das Benutzerverzeichnis (AD) ist nicht lesbar. Ein Global-Administrator kann das in der "
    "App Squid-Proxy unter „Schulserver und Verzeichnis“ beheben."
)
EDU_ROUTES = [
    ("GET", r"/whoami", "whoami"),
    ("GET", r"/settings", "settings_get"),
    ("PUT", r"/settings", "settings_put"),
    ("POST", r"/settings/ldap-cert", "settings_cert"),
    ("POST", r"/settings/test", "settings_test"),
    ("POST", r"/dc/hostkey", "dc_hostkey"),
    ("GET", r"/site", "site"),
    ("POST", r"/setup/precheck", "setup_precheck"),
    ("POST", r"/setup/hostkey", "setup_hostkey"),
    ("POST", r"/setup/start", "setup_start"),
    ("GET", r"/jobs", "jobs_list"),
    ("GET", r"/jobs/(?P<job>[0-9a-f]{16})", "job"),
    ("POST", r"/(?P<conn>[^/]+)/keytab", "keytab"),
    ("DELETE", r"/connections/(?P<conn>[^/]+)", "connection_remove"),
]


def _deny(status: int, code: str, message: str) -> ServiceError:
    return ServiceError(status, {"error": code, "message": message})


class App:
    """The routes; one instance per server, shared by the request threads."""

    def __init__(
        self,
        store: ConnectionStore | None = None,
        settings_store: settings_mod.SettingsStore | None = None,
        verify: Callable[[str], tuple[str, set[str]] | None] | None = None,
        directory_factory: Callable[[], Any] | None = None,
        job_dir: str = JOB_DIR,
        spawn: Callable[..., str] = jobs.spawn,
    ) -> None:
        self.store = store or ConnectionStore(os.path.join(DATA_DIR, "connections.yml"))
        self.settings = settings_store or settings_mod.SettingsStore()
        self.verify = verify or auth.Verifier()
        self.directory_factory = directory_factory or (lambda: LdapsDirectory(self.settings.load()))
        self.job_dir = job_dir
        self.spawn = spawn
        self.manage = manage_core.ManageService(self.store, forget=activity_core.forget_instances)
        self.activity = ActivityService(
            self.store,
            directory_factory=self.directory_factory,
            audit=self._activity_line,
        )
        self.edu_routes = [(m, re.compile(f"^{p}$"), n) for m, p, n in EDU_ROUTES]

    @staticmethod
    def _activity_line(text: str) -> None:
        logging.getLogger("lmnsquid_edu.activity").info("%s", text)

    # ------------------------------------------------------------------ entry
    def handle(
        self, method: str, path: str, query: dict[str, str], headers: Any, raw: bytes
    ) -> tuple[int, Any]:
        """One API request: (status, JSON data)."""
        try:
            caller = auth.identify(headers, self.verify)
            auth.check_same_origin(method, headers)
            body = self._body(method, raw)
            if path.startswith(ACTIVITY + "/"):
                return self._activity(caller, method, path[len(ACTIVITY) + 1 :], query, body)
            if path.startswith(MANAGE + "/"):
                return 200, self._manage(caller, method, path[len(MANAGE) :], query, body)
            return 404, {"error": "not_found", "message": path[:100]}
        except auth.AuthError as exc:
            return exc.answer()
        except dc.DcError as exc:
            status = 409 if exc.code == "dc_hostkey" else 502
            return status, {"error": exc.code, "message": exc.message}
        except settings_mod.SettingsError as exc:
            return 422, {"error": "invalid", "field": exc.field, "message": exc.message}
        except DirectoryError as exc:
            return 503, {"error": "directory", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001
            answer = manage_core.error_answer(exc)
            if answer is not None:
                return answer
            logger.exception("request failed: %s %s", method, path[:100])
            return 502, {
                "error": "plugin",
                "message": "Interner Fehler des Plugins (docker logs)",
            }

    @staticmethod
    def _body(method: str, raw: bytes) -> dict[str, Any]:
        if method not in auth.STATE_CHANGING or not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise _deny(400, "invalid", "body is not JSON") from None
        if not isinstance(data, dict):
            raise _deny(400, "invalid", "body must be an object")
        return data

    def _activity(
        self,
        caller: auth.Caller,
        method: str,
        path: str,
        query: dict[str, str],
        body: Any,
    ) -> tuple[int, Any]:
        # the role gate the WebUI's permission lm:squid:activity is (students, parents, staff:
        # 403); the role comes from the AD, never from the session's groups
        if self._ldap_role(caller.user) not in ROLES:
            raise _deny(403, "role", "Kein Zugriff auf die Internetnutzung")
        status, data = self.activity.dispatch(caller.user, method, path, query, body)
        if status == 403 and isinstance(data, dict) and data.get("error") == "scope":
            # outside the caller's classes: 404, the same answer as for a person that does
            # not exist for them (as the WebUI plugin, cold check m1)
            status = 404
        if status >= 500 and status not in (502, 503, 504):
            status = 502
        return status, data

    def _manage(
        self,
        caller: auth.Caller,
        method: str,
        path: str,
        query: dict[str, str],
        body: Any,
    ) -> Any:
        if method == "GET" and path == "/whoami":
            return self.whoami(caller)
        for m, pattern, name in self.edu_routes:
            match = pattern.match(path)
            if match and m == method:
                self._require_global_admin(caller, name)
                return getattr(self, name)(caller, query, body, **match.groupdict())
        self._require_global_admin(caller)
        found = self.manage.route(method, path)
        if found is None:
            raise _deny(404, "not_found", path[:100])
        name, _change, params = found
        return getattr(self.manage, name)(caller.user, query, body, **params)

    # ------------------------------------------------------------------ roles
    def _person(self, user: str) -> dict[str, Any]:
        """The person from the AD, from the scope's own cache (10 s)."""
        found = CACHE.get(
            ("person", user),
            PERSON_CACHE_SECONDS,
            lambda: self.directory_factory().person(user),
        )
        return found or {}

    def _ldap_role(self, user: str) -> str | None:
        """The role from the AD (None while the directory is not set up)."""
        if not self.settings.load().configured:
            return None
        return _first(self._person(user).get("sophomorixRole"))

    def _require_global_admin(self, caller: auth.Caller, route: str = "") -> None:
        """Global administrators only: the session's role group, and the AD's role as well
        once the directory is set up (a role changed in the AD applies at once).

        Break-glass (cold check M1): while the AD cannot be read (a renewed DC certificate, a
        changed bind password, the DC down), the settings routes alone accept the role group
        of the session, which edu-api's ``auth/verify`` confirmed for this token (never a
        header): otherwise the settings that repair the directory would be locked out too.
        Every other route stays refused (503) until the directory answers again.
        """
        if not caller.global_admin:
            raise _deny(403, "role", "Nur für Global-Administratoren")
        try:
            role = self._ldap_role(caller.user)
        except DirectoryError:
            if route in SETTINGS_ROUTES:
                caller.breakglass = True
                logger.warning(
                    "user=%s break-glass: directory unreadable, %s allowed by the session's "
                    "role group",
                    caller.user,
                    route,
                )
                return
            raise
        if role is not None and role != "globaladministrator":
            raise _deny(403, "role", "Nur für Global-Administratoren (laut AD)")

    def whoami(self, caller: auth.Caller) -> dict[str, Any]:
        manage = caller.global_admin
        role, school, activity = None, None, False
        directory_error = ""
        try:
            if self.settings.load().configured:
                person = self._person(caller.user)
                role = _first(person.get("sophomorixRole"))
                school = _first(person.get("sophomorixSchoolname")) or None
                manage = manage and role == "globaladministrator"
                activity = role in (
                    "globaladministrator",
                    "schooladministrator",
                    "teacher",
                )
        except DirectoryError:
            directory_error = DIRECTORY_REPAIR if caller.global_admin else DIRECTORY_DOWN
        return {
            "user": caller.user,
            "role": role or ("globaladministrator" if caller.global_admin else ""),
            "school": school,
            "manage": manage,
            "activity": activity,
            "directory_error": directory_error,
        }

    # ------------------------------------------------------------------ settings
    def settings_get(self, caller: auth.Caller, query: Any, body: Any) -> Any:
        return self.settings.load().public()

    def _breakglass_limits(self, caller: auth.Caller, body: dict[str, Any]) -> None:
        """In break-glass (recheck finding 1) only the existing directory host can be
        repaired: its certificate pin, the bind password, and its port. Moving the directory
        to another host, another base or bind DN, or another DC needs the AD to answer (the
        AD role check), because whoever chooses the directory chooses the roles."""
        if not caller.breakglass:
            return
        current = self.settings.load()
        for key in ("dc_host", "base_dn", "bind_dn"):
            if key in body and str(body[key] or "").strip() != getattr(current, key):
                raise _deny(403, "breakglass", BREAKGLASS_LIMIT)
        if body.get("ldap_url"):
            new_host = urlsplit(settings_mod.ldap_url(body["ldap_url"])).hostname
            if new_host != urlsplit(current.ldap_url).hostname:
                raise _deny(403, "breakglass", BREAKGLASS_LIMIT)

    def settings_put(self, caller: auth.Caller, query: Any, body: dict[str, Any]) -> Any:
        self._breakglass_limits(caller, body)
        new = self.settings.update(body)
        CACHE.clear()  # another directory: no stale scope or person
        logger.info(
            "user=%s settings changed dc=%s ldap=%s",
            caller.user,
            new.dc_host,
            new.ldap_url,
        )
        return new.public()

    def settings_cert(self, caller: auth.Caller, query: Any, body: dict[str, Any]) -> Any:
        self._breakglass_limits(caller, {"ldap_url": body.get("ldap_url")})
        url = settings_mod.ldap_url(body.get("ldap_url") or self.settings.load().ldap_url)
        try:
            return fetch_certificate(url)
        except OSError as exc:
            raise _deny(502, "ldap", f"{url}: {type(exc).__name__}: {exc}") from None

    def settings_test(self, caller: auth.Caller, query: Any, body: Any) -> Any:
        try:
            directory = self.directory_factory()
            schools = directory.schools()
            users = sum(directory.count_users(s) for s in schools)
            me = directory.person(caller.user)
        except DirectoryError as exc:
            return {"ok": False, "message": str(exc), "schools": [], "users": 0}
        role = _first((me or {}).get("sophomorixRole"))
        return {
            "ok": bool(schools) and role == "globaladministrator",
            "message": (
                f"{len(schools)} Schule(n), {users} Benutzer; Ihre Rolle laut AD: {role or '–'}"
            ),
            "schools": schools,
            "users": users,
        }

    def _settings(self) -> settings_mod.Settings:
        found = self.settings.load()
        if not found.configured:
            raise _deny(
                409,
                "settings",
                "Erst Schulserver und Verzeichnis einrichten (Einstellungen)",
            )
        return found

    # ------------------------------------------------------------------ DC and setup
    def dc_hostkey(self, caller: auth.Caller, query: Any, body: Any) -> Any:
        host = self._settings().dc_host
        try:
            scanned = dc.scan(host)
        except Exception as exc:  # noqa: BLE001 - socket and paramiko errors alike
            raise _deny(502, "dc_unreachable", f"{host}:22 – {type(exc).__name__}: {exc}") from None
        logger.info(
            "user=%s dc hostkey host=%s fp=%s",
            caller.user,
            host,
            scanned["fingerprint"],
        )
        return scanned

    def site(self, caller: auth.Caller, query: Any, body: Any) -> Any:
        cfg = self._settings()
        directory = self.directory_factory()
        try:
            version: str | None = sshsetup.packaged_deb(PACKAGE_DIR)[1]
        except Exception:  # noqa: BLE001 - only reported as "not available"
            version = None
        return {
            "realm": cfg.domain.upper(),
            "domain": cfg.domain,
            "serverip": cfg.dc_host,
            "server_fqdn": directory.server_fqdn(),
            "schools": directory.schools(),
            "package_version": version,
            "timezone": cfg.timezone,
        }

    def _precheck_args(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "")
        all_conns = self.store.load()
        conns = [c for c in all_conns.values() if c.name != name]
        hosts = [urlsplit(c.url).hostname or "" for c in conns] + [c.fqdn for c in conns if c.fqdn]
        same = all_conns.get(name)
        return {
            "school": str(body.get("school") or ""),
            "fqdn": str(body.get("fqdn") or "").strip().lower(),
            "ip": str(body.get("ip") or ""),
            "known_hosts": hosts,
            "same_name": [name, urlsplit(same.url).hostname or "", same.fqdn] if same else None,
        }

    def _dc_precheck(self, login: dc.DcLogin, body: dict[str, Any]) -> dict[str, Any]:
        answer = dc.run_agent(login, "precheck", self._precheck_args(body))
        if answer.get("error"):
            raise dc.DcError("dc", f"Schulserver: {answer['error']}")
        return answer

    def setup_precheck(self, caller: auth.Caller, query: Any, body: dict[str, Any]) -> Any:
        """D0 on the DC (devices.csv, role, DNS, computer account, SPNs), read-only."""
        login = dc.login_from_body(self._settings().dc_host, body.get("dc"), consume=False)
        try:
            answer = self._dc_precheck(login, body)
        finally:
            login.password = login.sudo_password = ""
            _scrub(body)
        return answer["precheck"]

    def setup_hostkey(self, caller: auth.Caller, query: Any, body: dict[str, Any]) -> Any:
        ip = _ipv4(body.get("ip"))
        try:
            scanned = sshsetup.scan_host_key(ip)
        except Exception as exc:  # noqa: BLE001
            raise _deny(502, "unreachable", f"{ip}:22 – {type(exc).__name__}: {exc}") from None
        _VM_HOSTKEYS[ip] = (_now(), scanned)
        logger.info("user=%s setup hostkey ip=%s fp=%s", caller.user, ip, scanned["fingerprint"])
        return {
            "ip": ip,
            "keytype": scanned["keytype"],
            "fingerprint": scanned["fingerprint"],
        }

    def setup_start(self, caller: auth.Caller, query: Any, body: dict[str, Any]) -> Any:
        """The setup job against the confirmed VM key, with the DC login for precheck and
        keytab; every password goes to the job on stdin only."""
        cfg = self._settings()
        try:
            ip = _ipv4(body.get("ip"))
            name = str(body.get("name") or "")
            if not NAME_RE.match(name) or name in RESERVED_NAMES:
                raise ServiceError(422, {"error": "invalid", "field": "name", "message": "name"})
            login = dc.login_from_body(cfg.dc_host, body.get("dc"), consume=True)
            answer = self._dc_precheck(login, body)
            result = answer["precheck"]
            if not result.get("ok"):
                raise ServiceError(409, {"error": "precheck", "precheck": result})
            site = answer.get("site") or {}
            scanned_at, scanned = _VM_HOSTKEYS.get(ip, (0.0, {}))
            if (
                not scanned
                or _now() - scanned_at > sshsetup_hostkey_ttl()
                or str(body.get("fingerprint") or "") != scanned["fingerprint"]
            ):
                raise ServiceError(
                    409,
                    {
                        "error": "hostkey",
                        "message": "Host-Key nicht (mehr) bestätigt: erneut holen und bestätigen.",
                    },
                )
            allow = [cfg.dc_host] + ([EDU_HOST_IP] if EDU_HOST_IP else [])
            payload: dict[str, Any] = {
                "ip": ip,
                "fqdn": str(body.get("fqdn") or "").strip().lower(),
                "user": str(body.get("user") or ""),
                "password": str(body.get("password") or ""),
                "sudo_password": str(body.get("sudo_password") or ""),
                "keytype": scanned["keytype"],
                "key": scanned["key"],
                "serverip": str(site.get("serverip") or cfg.dc_host),
                "domain": str(site.get("domain") or cfg.domain),
                "server_fqdn": str(site.get("server_fqdn") or ""),
                "name": name,
                "display_name": str(body.get("display_name") or ""),
                "schools": [str(body.get("school"))],
                "keytab": bool(body.get("keytab", True)),
                "timezone": str(site.get("timezone") or cfg.timezone),
                "tls_allow": sorted(set(allow)),
                "dc": login.payload(),
            }
            if not sshsetup.USER_RE.match(str(payload["user"])) or not payload["password"]:
                raise ServiceError(
                    422,
                    {
                        "error": "invalid",
                        "field": "user",
                        "message": "SSH user and password needed",
                    },
                )
            try:
                job = self.spawn(
                    "setup",
                    ip,
                    sshsetup.STEPS,
                    payload,
                    job_dir=self.job_dir,
                    runner=RUNNER,
                    systemd_run=None,
                    locks=[ip, str(payload["fqdn"])],
                )
            finally:
                payload.clear()
                login.password = login.sudo_password = ""
            _VM_HOSTKEYS.pop(ip, None)
            logger.info(
                "user=%s setup start ip=%s fqdn=%s ssh_user=%s dc_user=%s job=%s",
                caller.user, ip, body.get("fqdn"), body.get("user"), login.user, job,
            )  # fmt: skip
            return {"job": job}
        finally:
            _scrub(body)

    def jobs_list(self, caller: auth.Caller, query: Any, body: Any) -> Any:
        return jobs.list_jobs(self.job_dir)

    def job(self, caller: auth.Caller, query: Any, body: Any, job: str = "") -> Any:
        state = jobs.status(job, self.job_dir)
        if state is None:
            raise _deny(404, "unknown_job", job)
        return state

    def keytab(self, caller: auth.Caller, query: Any, body: dict[str, Any], conn: str = "") -> Any:
        """D2 with the keytab made on the DC over SSH: one job, one SSH session, which checks the
        target there first (precheck.keytab_target) and only then changes the key."""
        cfg = self._settings()
        try:
            found = self.manage.connection(conn)
            fqdn = str(body.get("fqdn") or found.fqdn).strip().lower()
            if not sshsetup.FQDN_RE.match(fqdn):
                raise ServiceError(422, {"error": "invalid", "field": "fqdn", "message": "FQDN"})
            drop_old = bool(body.get("drop_old_key", False))
            host = urlsplit(found.url).hostname or conn
            login = dc.login_from_body(cfg.dc_host, body.get("dc"), consume=True)
            # the target is checked on the DC by the job, in the same SSH session as the key
            # (one session per action, G5); a refusal ends the job before AD changes
            payload = {
                "connection": conn,
                "fqdn": fqdn,
                "drop_old_key": drop_old,
                "dc": login.payload(),
            }
            try:
                job = self.spawn(
                    "keytab",
                    conn,
                    sshsetup.KEYTAB_STEPS,
                    payload,
                    job_dir=self.job_dir,
                    runner=RUNNER,
                    systemd_run=None,
                    locks=[host, fqdn],
                )
            finally:
                payload.clear()
                login.password = login.sudo_password = ""
            logger.info(
                "user=%s keytab conn=%s fqdn=%s drop_old_key=%s dc_user=%s job=%s",
                caller.user, conn, fqdn, drop_old, login.user, job,
            )  # fmt: skip
            # the job logs in to the DC first; a wrong login is answered here at once (409),
            # in the job's own session, so no second login for the check (finding 3)
            login_state = self._wait_dc_login(job)
            if login_state.get("dc_login") == "failed":
                raise ServiceError(
                    409,
                    {
                        "error": "dc_auth",
                        "message": str(login_state.get("dc_message") or "Anmeldung fehlgeschlagen"),
                        "job": job,
                    },
                )
            return {"job": job}
        finally:
            _scrub(body)

    def _wait_dc_login(self, job: str) -> dict[str, Any]:
        """The job's result once its DC login was tried (or {} after DC_LOGIN_WAIT)."""
        deadline = _now() + DC_LOGIN_WAIT
        while _now() < deadline:
            state = jobs.load(job, self.job_dir) or {}
            result = state.get("result") or {}
            if result.get("dc_login") or state.get("status") not in (None, "running"):
                return dict(result)
            time.sleep(0.2)
        return {}

    def connection_remove(
        self, caller: auth.Caller, query: Any, body: dict[str, Any], conn: str = ""
    ) -> Any:
        """Forget the connection; with ``disable_account`` also disable the host's service
        account on the DC (only one this plugin created), with the DC login of this action."""
        try:
            disable = body.get("disable_account") is True
            login = None
            if disable:
                login = dc.login_from_body(self._settings().dc_host, body.get("dc"), consume=True)
            removed = self.manage.connection_remove(caller.user, conn)
            logger.info(
                "user=%s connection remove conn=%s disable_account=%s",
                caller.user,
                conn,
                disable,
            )
            answer: dict[str, Any] = {"removed": conn}
            if login is not None:
                fqdn = getattr(removed, "fqdn", "")
                if not fqdn:
                    answer["account"] = {
                        "ok": False,
                        "message": "FQDN des Proxys unbekannt: Dienstkonto nicht deaktiviert "
                        "(von Hand: samba-tool user disable squid-<host>)",
                    }
                else:
                    account = keytab_mod.account_name(fqdn)
                    try:
                        result = dc.run_agent(login, "disable", {"account": account})
                    except dc.DcError as exc:
                        result = {"ok": False, "message": exc.message}
                    finally:
                        login.password = login.sudo_password = ""
                    answer["account"] = {"account": account, **result}
            return answer
        finally:
            _scrub(body)


_VM_HOSTKEYS: dict[str, tuple[float, dict[str, str]]] = {}


def sshsetup_hostkey_ttl() -> float:
    return dc.HOSTKEY_TTL


def _now() -> float:
    import time

    return time.monotonic()


def _first(value: Any) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "")


def _ipv4(value: Any) -> str:
    try:
        return str(ipaddress.IPv4Address(str(value).strip()))
    except ValueError:
        raise _deny(422, "invalid", "IPv4 address expected") from None


def _scrub(body: Any) -> None:
    """Passwords out of the request body as soon as they are used."""
    if isinstance(body, dict):
        body.pop("password", None)
        body.pop("sudo_password", None)
        if isinstance(body.get("dc"), dict):
            body["dc"].pop("password", None)
            body["dc"].pop("sudo_password", None)


# ---------------------------------------------------------------------- HTTP plumbing
class Handler(BaseHTTPRequestHandler):
    server_version = "lmn-squid-edu"
    sys_version = ""
    app: App
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib's name
        # method, path, status only: never a query string or a body
        logger.info("%s %s", self.command, self.path.split("?", 1)[0][:120])

    def _send(
        self,
        status: int,
        body: bytes,
        ctype: str,
        extra: dict[str, str] | None = None,
        csp: str = CSP,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def _dispatch(self) -> None:
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        if path == "/healthz":
            self._send(200, b"ok", "text/plain")
            return
        if path.startswith("/api/"):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._json(413, {"error": "invalid", "message": "body too large"})
                return
            raw = self.rfile.read(length) if length else b""
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            status, data = self.app.handle(self.command, path, query, self.headers, raw)
            self._json(status, data)
            return
        if self.command not in ("GET", "HEAD"):
            self._json(405, {"error": "method", "message": "method not allowed"})
            return
        page = re.match(r"^/(manage|activity)/?(index\.html)?$", path)
        if page:
            if not path.endswith("/") and not path.endswith(".html"):
                self._send(302, b"", "text/plain", {"Location": f"{path}/"})
                return
            self._page(STATIC_DIR / PAGES[page.group(1)])
            return
        # the pages' assets, relative to the page (vite base './'); /static/ for the rest
        asset = re.match(r"^/(?:manage|activity)/(assets/.+)$", path)
        if asset or path.startswith("/static/"):
            rel = asset.group(1) if asset else path[len("/static/") :]
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() not in target.parents or not target.is_file():
                self._json(404, {"error": "not_found", "message": "no such file"})
                return
            self._file(target)
            return
        self._json(404, {"error": "not_found", "message": "no such page"})

    def _page(self, target: Path) -> None:
        """A page with a fresh CSP nonce in its <meta> and in the header."""
        try:
            data = target.read_bytes()
        except OSError:
            self._json(404, {"error": "not_found", "message": "no such page"})
            return
        nonce = secrets.token_urlsafe(18)
        body = data.replace(NONCE_MARK, nonce.encode("ascii"))
        self._send(200, body, "text/html; charset=utf-8", csp=PAGE_CSP.format(nonce=nonce))

    def _file(self, target: Path) -> None:
        try:
            data = target.read_bytes()
        except OSError:
            self._json(404, {"error": "not_found", "message": "no such file"})
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, data, ctype)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _dispatch


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    mimetypes.add_type("text/javascript", ".js")
    port = int(os.environ.get("LMNSQUID_EDU_PORT", "8080"))
    Handler.app = App()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)  # noqa: S104 - the container's net only
    server.daemon_threads = True
    logger.info("listening on :%d (behind edulution's Traefik)", port)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

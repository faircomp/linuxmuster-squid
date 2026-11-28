# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP endpoints of the plugin under ``/api/lmn/squid/``.

Every endpoint carries ``@authorize`` (the WebUI permission) AND ``@global_admin_only``
(the session's ``sophomorixRole``, checked on the server on every call), so a school
administrator or teacher gets 403 even if a permission was granted to their role by hand.
Every endpoint of a proxy server names its connection in the path; an unknown connection is
404, never another server.

aj (the WebUI core) has no CSRF token and its session cookie has no SameSite attribute, and it
parses a body as JSON whatever its Content-Type. A cross-site form or ``fetch`` with
``Content-Type: text/plain`` is a "simple request" that carries the cookie (browsers without
Lax-by-default). Every state-changing endpoint therefore requires ``Content-Type:
application/json`` (which a cross-site page can only send after a CORS preflight, which aj
never answers) and, if the browser names an Origin (or else a Referer), that it is this
WebUI's own address (:func:`check_same_origin`).
"""

from __future__ import annotations

import ipaddress
import logging
import time
from functools import wraps
from typing import Any, Callable
from urllib.parse import urlsplit

from aj.api.endpoint import EndpointReturn, endpoint
from aj.api.http import HttpPlugin, delete, get, patch, post, put
from aj.auth import SecurityError, authorize
from jadi import component

from . import jobs, manage_core, precheck, sshsetup
from . import keytab as keytab_mod
from . import sitefacts as site_mod
from .connections import (
    CONFIG_PATH,
    NAME_RE,
    RESERVED_NAMES,
    BrokenEntry,
    Connection,
    ConnectionStore,
)

audit = logging.getLogger("lmn_squid.audit")

PERM_LIST = "lm:squid:list"
PERM_CHANGE = "lm:squid:change"
PREFIX = r"/api/lmn/squid"
CONN = r"(?P<conn>[^/]+)"
NAME = r"(?P<name>[^/]+)"
HOSTKEY_TTL = 900.0

# Host keys fetched in step 1 of the setup, per target IP, kept in this worker only: the
# browser confirms a fingerprint, the key itself never comes back from the browser.
_HOSTKEYS: dict[str, tuple[float, dict[str, str]]] = {}


def require_global_admin(context: Any) -> None:
    """Raise :class:`SecurityError` unless the session is a global administrator (or root).

    ``root`` is the WebUI's local superuser and can read the token file anyway.
    """
    if getattr(context, "identity", None) == "root":
        return
    profile = getattr(context, "profile", None) or {}
    if not isinstance(profile, dict) or profile.get("sophomorixRole") != "globaladministrator":
        raise SecurityError("lm:squid (globaladministrator only)")


STATE_CHANGING = ("POST", "PUT", "PATCH", "DELETE")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an Origin or Referer value; None if it is not an http(s) URL."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return parts.scheme, parts.hostname.lower(), port or _DEFAULT_PORTS[parts.scheme]


def _trusted_origins() -> list[str]:
    """aj's own ``trusted_domains`` (full origins, configured by the admin), if any."""
    try:
        import aj

        found = aj.config.data.get("trusted_domains") or []
    except Exception:  # noqa: BLE001 - tests and older aj have no config: none trusted
        return []
    return [str(d) for d in found if isinstance(d, str)]


def check_same_origin(http_context: Any) -> None:
    """Refuse a state-changing request that a page of another site could have sent.

    1. ``Content-Type`` must be ``application/json``: a cross-site page cannot send that
       without a CORS preflight, which aj does not answer.
    2. If the browser sends ``Origin`` (every current browser does for POST/PUT/PATCH/DELETE),
       it must be this WebUI (scheme, host and port of the request's ``Host``) or one of aj's
       ``trusted_domains``; without ``Origin`` the ``Referer`` must match the same way.
       ``Origin: null`` (sandboxed frame, privacy redirect) is refused, and so is a request
       with neither header (cold check m4: the WebUI's own pages always send one).
    """
    env = getattr(http_context, "env", None) or {}
    ctype = str(env.get("CONTENT_TYPE") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise EndpointReturn(
            415,
            {
                "error": "content_type",
                "message": "Content-Type application/json required for this request",
            },
        )
    scheme = "https" if env.get("SSL") or env.get("wsgi.url_scheme") == "https" else "http"
    own = _origin_of(f"{scheme}://{env.get('HTTP_HOST') or ''}")
    allowed = {own} | {_origin_of(t) for t in _trusted_origins()}
    allowed.discard(None)
    for header in ("HTTP_ORIGIN", "HTTP_REFERER"):
        value = env.get(header)
        if value is None or value == "":
            continue
        if _origin_of(str(value)) not in allowed:
            raise EndpointReturn(
                403,
                {"error": "origin", "message": f"request from another site refused ({header[5:]})"},
            )
        return
    raise EndpointReturn(
        403, {"error": "origin", "message": "request without Origin and Referer refused"}
    )


def global_admin_only(fx: Callable[..., Any]) -> Callable[..., Any]:
    """Server-side role check, same-origin check of state-changing requests, and translation
    of plugin errors into HTTP answers."""

    @wraps(fx)
    def wrapper(self: Any, http_context: Any, **kwargs: Any) -> Any:
        require_global_admin(self.context)
        if str(getattr(http_context, "method", "")).upper() in STATE_CHANGING:
            check_same_origin(http_context)
        try:
            return fx(self, http_context, **kwargs)
        except EndpointReturn:
            raise
        except Exception as exc:
            answer = manage_core.error_answer(exc)
            if answer is None:
                raise
            raise EndpointReturn(*answer) from None

    wrapper.global_admin_only = True  # type: ignore[attr-defined]
    return wrapper


def _body(http_context: Any) -> dict[str, Any]:
    try:
        data = http_context.json_body() if http_context.body else {}
    except ValueError:
        raise EndpointReturn(400, {"error": "invalid", "message": "body is not JSON"}) from None
    if not isinstance(data, dict):
        raise EndpointReturn(400, {"error": "invalid", "message": "body must be an object"})
    return data


@component(HttpPlugin)
class Handler(HttpPlugin):
    def __init__(self, context: Any) -> None:
        self.context = context
        self.store = ConnectionStore(CONFIG_PATH)

    # ------------------------------------------------------------------ helpers
    @property
    def svc(self) -> manage_core.ManageService:
        # built per use: tests replace ``store`` after construction
        from . import activity_views

        return manage_core.ManageService(self.store, forget=activity_views.forget_instances)

    def _identity(self) -> str:
        return str(getattr(self.context, "identity", None) or "")

    def _svc(self, route: str, http_context: Any, /, **params: str) -> Any:
        """One route of manage_core with the checked identity, the query and the JSON body."""
        body = _body(http_context) if http_context.method.upper() in STATE_CHANGING else {}
        return getattr(self.svc, route)(self._identity(), http_context.query or {}, body, **params)

    def _connection(self, conn: str) -> Connection:
        found = self.store.get(conn)
        if found is None:
            raise EndpointReturn(
                404, {"error": "unknown_connection", "message": f"no connection {conn!r}"}
            )
        return found

    def _audit(self, what: str, **fields: Any) -> None:
        # Never the token: fields are connection/instance names, domains and flags only.
        details = " ".join(f"{k}={v}" for k, v in fields.items())
        audit.info("user=%s %s %s", getattr(self.context, "identity", None), what, details)

    def _ipv4(self, value: Any) -> str:
        try:
            return str(ipaddress.IPv4Address(str(value).strip()))
        except ValueError:
            raise EndpointReturn(
                422, {"error": "invalid", "field": "ip", "message": "IPv4 address expected"}
            ) from None

    def _precheck(self, body: dict[str, Any]) -> precheck.Result:
        fqdn = str(body.get("fqdn") or "").strip().lower()
        name = str(body.get("name") or "")
        # a setup started again for the same connection may find it already created
        all_conns = self.store.load()
        conns = [c for c in all_conns.values() if c.name != name]
        hosts = [urlsplit(c.url).hostname or "" for c in conns] + [c.fqdn for c in conns if c.fqdn]
        same = all_conns.get(name)
        return precheck.run(
            str(body.get("school") or ""),
            fqdn,
            str(body.get("ip") or ""),
            keytab_mod.account_name(fqdn or "x"),
            known_hosts=hosts,
            same_name=(name, urlsplit(same.url).hostname or "", same.fqdn) if same else None,
        )

    # ------------------------------------------------- setup of a new host (D0-D2)
    @get(PREFIX + r"/site")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_site(self, http_context: Any) -> Any:
        """Facts for forms: realm, domain, server, schools, the bundled package version."""
        try:
            site = site_mod.read_site()
        except site_mod.SiteError as exc:
            raise EndpointReturn(500, {"error": "site", "message": str(exc)}) from None
        try:
            version: str | None = sshsetup.packaged_deb()[1]
        except Exception:  # noqa: BLE001 - only reported as "not available"
            version = None
        return {
            "realm": site.realm,
            "domain": site.domain,
            "serverip": site.serverip,
            "server_fqdn": site.server_fqdn,
            "schools": site_mod.schools(),
            "package_version": version,
        }

    @post(PREFIX + r"/setup/precheck")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_setup_precheck(self, http_context: Any) -> Any:
        """D0, read-only: devices.csv, role, DNS, computer account, SPN conflicts."""
        return self._precheck(_body(http_context)).as_dict()

    @post(PREFIX + r"/setup/hostkey")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_setup_hostkey(self, http_context: Any) -> Any:
        """Step 1 of the setup: fetch and show the host key; nothing authenticated yet."""
        ip = self._ipv4(_body(http_context).get("ip"))
        try:
            scanned = jobs.scan_host_key(ip)
        except Exception as exc:  # noqa: BLE001 - socket and paramiko errors alike
            raise EndpointReturn(
                502, {"error": "unreachable", "message": f"{ip}:22 – {type(exc).__name__}: {exc}"}
            ) from None
        _HOSTKEYS[ip] = (time.monotonic(), scanned)
        self._audit("setup hostkey", ip=ip, fingerprint=scanned["fingerprint"])
        return {"ip": ip, "keytype": scanned["keytype"], "fingerprint": scanned["fingerprint"]}

    @post(PREFIX + r"/setup/start")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_setup_start(self, http_context: Any) -> Any:
        """Step 2: the setup job, against exactly the host key the admin confirmed."""
        body = _body(http_context)
        try:
            ip = self._ipv4(body.get("ip"))
            name = str(body.get("name") or "")
            if not NAME_RE.match(name) or name in RESERVED_NAMES:
                raise EndpointReturn(
                    422, {"error": "invalid", "field": "name", "message": "invalid name"}
                )
            result = self._precheck(body)
            if not result.ok:
                raise EndpointReturn(409, {"error": "precheck", "precheck": result.as_dict()})
            scanned_at, scanned = _HOSTKEYS.get(ip, (0.0, {}))
            if (
                not scanned
                or time.monotonic() - scanned_at > HOSTKEY_TTL
                or str(body.get("fingerprint") or "") != scanned["fingerprint"]
            ):
                raise EndpointReturn(
                    409,
                    {
                        "error": "hostkey",
                        "message": "Host-Key nicht (mehr) bestätigt: erneut holen und bestätigen.",
                    },
                )
            site = site_mod.read_site()
            payload: dict[str, Any] = {
                "ip": ip,
                "fqdn": str(body.get("fqdn") or "").strip().lower(),
                "user": str(body.get("user") or ""),
                "password": str(body.get("password") or ""),
                "sudo_password": str(body.get("sudo_password") or ""),
                "keytype": scanned["keytype"],
                "key": scanned["key"],
                "serverip": site.serverip,
                "domain": site.domain,
                "server_fqdn": site.server_fqdn,
                "name": name,
                "display_name": str(body.get("display_name") or ""),
                "schools": [str(body.get("school"))],
                "keytab": bool(body.get("keytab", True)),
                "timezone": site_mod.local_timezone(),
            }
            if not sshsetup.USER_RE.match(str(payload["user"])) or not payload["password"]:
                raise EndpointReturn(
                    422,
                    {
                        "error": "invalid",
                        "field": "user",
                        "message": "SSH user and password needed",
                    },
                )
            try:
                job = jobs.spawn(
                    "setup", ip, sshsetup.STEPS, payload, locks=[ip, str(payload["fqdn"])]
                )
            finally:
                payload.clear()
            _HOSTKEYS.pop(ip, None)
            self._audit(
                "setup start", ip=ip, fqdn=body.get("fqdn"), ssh_user=body.get("user"), job=job
            )
            return {"job": job}
        finally:
            body.pop("password", None)
            body.pop("sudo_password", None)

    @get(PREFIX + r"/jobs")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_jobs(self, http_context: Any) -> Any:
        """The jobs of the last day, running ones first: a reloaded page finds them again."""
        return jobs.list_jobs()

    @get(PREFIX + r"/jobs/(?P<job>[0-9a-f]{16})")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_job(self, http_context: Any, job: str = "") -> Any:
        state = jobs.status(job)
        if state is None:
            raise EndpointReturn(404, {"error": "unknown_job", "message": job})
        return state

    @post(PREFIX + "/" + CONN + r"/keytab")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_keytab(self, http_context: Any, conn: str = "") -> Any:
        """D2: a new key for the host's service account on this DC, sent to the host; restarts
        the instances one by one (health-gated)."""
        found = self._connection(conn)
        body = _body(http_context)
        fqdn = str(body.get("fqdn") or found.fqdn).strip().lower()
        if not precheck.FQDN_RE.match(fqdn):
            raise EndpointReturn(422, {"error": "invalid", "field": "fqdn", "message": "FQDN"})
        drop_old = bool(body.get("drop_old_key", False))
        host = urlsplit(found.url).hostname or conn
        # before anything in AD changes: the FQDN is this connection's proxy (A record on its
        # address, the stored fqdn) and may get an account (domain, PTR, no computer account,
        # no SPN conflict); the job checks it once more
        checked = precheck.keytab_target(fqdn, host, found.fqdn, keytab_mod.account_name(fqdn))
        if not checked.ok:
            raise EndpointReturn(409, {"error": "precheck", "precheck": checked.as_dict()})
        job = jobs.spawn(
            "keytab",
            conn,
            sshsetup.KEYTAB_STEPS,
            {"connection": conn, "fqdn": fqdn, "drop_old_key": drop_old},
            locks=[host, fqdn],
        )
        self._audit("keytab", conn=conn, fqdn=fqdn, drop_old_key=drop_old, job=job)
        return {"job": job}

    # -------------------------------------------------------------- connections
    # The routes below are thin: the logic is shared with the edulution plugin in
    # manage_core.ManageService (one method per route, same name without "handle_").
    @get(PREFIX + r"/connections")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_connections(self, http_context: Any) -> Any:
        return self._svc("connections", http_context)

    @post(PREFIX + r"/connections")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_connection_add(self, http_context: Any) -> Any:
        return self._svc("connection_add", http_context)

    @put(PREFIX + r"/connections/" + CONN)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_connection_update(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("connection_update", http_context, conn=conn)

    @delete(PREFIX + r"/connections/" + CONN)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_connection_remove(self, http_context: Any, conn: str = "") -> Any:
        """Forget the connection; with ``disable_account=1`` also disable the host's service
        account in AD (only one this plugin created). The proxy host is not changed."""
        disable = str((http_context.query or {}).get("disable_account", "")).lower() in (
            "1",
            "true",
        )
        removed = self.svc.connection_remove(self._identity(), conn)
        self._audit("connection remove", conn=conn, disable_account=disable)
        answer: dict[str, Any] = {"removed": conn}
        if disable:
            answer["account"] = self._disable_account(removed)
        return answer

    def _disable_account(self, removed: Connection | BrokenEntry) -> dict[str, Any]:
        if not isinstance(removed, Connection) or not removed.fqdn:
            return {
                "ok": False,
                "message": "FQDN des Proxys unbekannt: Dienstkonto nicht deaktiviert "
                "(von Hand: samba-tool user disable squid-<host>)",
            }
        account = keytab_mod.account_name(removed.fqdn)
        try:
            text = keytab_mod.disable_account(account)
        except keytab_mod.KeytabError as exc:
            return {"ok": False, "account": account, "message": str(exc)}
        self._audit("service account disabled", account=account, fqdn=removed.fqdn)
        return {"ok": True, "account": account, "message": text}

    @get(PREFIX + "/" + CONN + r"/test")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_test(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("test", http_context, conn=conn)

    @get(PREFIX + "/" + CONN + r"/overview")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_overview(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("overview", http_context, conn=conn)

    @get(PREFIX + "/" + CONN + r"/schema")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_schema(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("schema", http_context, conn=conn)

    @post(PREFIX + "/" + CONN + r"/(?P<op>update-all|reconcile)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_server_op(self, http_context: Any, conn: str = "", op: str = "") -> Any:
        return self._svc("server_op", http_context, conn=conn, op=op)

    @get(PREFIX + "/" + CONN + r"/instances")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instances(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("instances", http_context, conn=conn)

    @post(PREFIX + "/" + CONN + r"/instances")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_create(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("instance_create", http_context, conn=conn)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME)
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_get(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("instance_get", http_context, conn=conn, name=name)

    @patch(PREFIX + "/" + CONN + r"/instances/" + NAME)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_patch(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("instance_patch", http_context, conn=conn, name=name)

    @delete(PREFIX + "/" + CONN + r"/instances/" + NAME)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_delete(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("instance_delete", http_context, conn=conn, name=name)

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<action>start|stop|restart|rollback)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_action(
        self, http_context: Any, conn: str = "", name: str = "", action: str = ""
    ) -> Any:
        return self._svc("instance_action", http_context, conn=conn, name=name, action=action)

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/update")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_update(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("instance_update", http_context, conn=conn, name=name)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/status")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_status(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("instance_status", http_context, conn=conn, name=name)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>logs|logs/access)")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_logs(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        return self._svc("instance_logs", http_context, conn=conn, name=name, kind=kind)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>blocklist|noauth|allowlist)")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_get(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        return self._svc("list_get", http_context, conn=conn, name=name, kind=kind)

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>blocklist|noauth|allowlist)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_add(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        return self._svc("list_add", http_context, conn=conn, name=name, kind=kind)

    @delete(
        PREFIX
        + "/"
        + CONN
        + r"/instances/"
        + NAME
        + r"/(?P<kind>blocklist|noauth|allowlist)/(?P<domain>[^/]+)"
    )
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_remove(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = "", domain: str = ""
    ) -> Any:
        return self._svc(
            "list_remove", http_context, conn=conn, name=name, kind=kind, domain=domain
        )

    @post(
        PREFIX
        + "/"
        + CONN
        + r"/instances/"
        + NAME
        + r"/(?P<kind>blocklist|noauth|allowlist)/reload"
    )
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_reload(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        return self._svc("list_reload", http_context, conn=conn, name=name, kind=kind)

    @get(PREFIX + "/" + CONN + r"/catalog")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_catalog(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("catalog", http_context, conn=conn)

    @post(PREFIX + "/" + CONN + r"/catalog/update")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_catalog_update(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("catalog_update", http_context, conn=conn)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/filter")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_filter_get(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("filter_get", http_context, conn=conn, name=name)

    @put(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/filter")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_filter_put(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("filter_put", http_context, conn=conn, name=name)

    @post(PREFIX + r"/filter/bulk")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_filter_bulk(self, http_context: Any) -> Any:
        return self._svc("filter_bulk", http_context)

    @get(PREFIX + "/" + CONN + r"/catalog/custom")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_custom_get(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("custom_get", http_context, conn=conn)

    @post(PREFIX + "/" + CONN + r"/catalog/custom/(?P<kind>categories|sources)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_custom_add(self, http_context: Any, conn: str = "", kind: str = "") -> Any:
        return self._svc("custom_add", http_context, conn=conn, kind=kind)

    @delete(PREFIX + "/" + CONN + r"/catalog/custom/(?P<kind>categories|sources)/(?P<item>[^/]+)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_custom_remove(
        self, http_context: Any, conn: str = "", kind: str = "", item: str = ""
    ) -> Any:
        return self._svc("custom_remove", http_context, conn=conn, kind=kind, item=item)

    @get(PREFIX + "/" + CONN + r"/catalog/custom/categories/(?P<item>[^/]+)/domains")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_custom_domains_get(self, http_context: Any, conn: str = "", item: str = "") -> Any:
        return self._svc("custom_domains_get", http_context, conn=conn, item=item)

    @put(PREFIX + "/" + CONN + r"/catalog/custom/categories/(?P<item>[^/]+)/domains")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_custom_domains_put(self, http_context: Any, conn: str = "", item: str = "") -> Any:
        return self._svc("custom_domains_put", http_context, conn=conn, item=item)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/filter/lookup")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_filter_lookup(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("filter_lookup", http_context, conn=conn, name=name)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/filter/stats")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_filter_stats(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("filter_stats", http_context, conn=conn, name=name)

    @get(PREFIX + "/" + CONN + r"/activity")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_activity(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("activity", http_context, conn=conn)

    @put(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/activity")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_activity_settings(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        return self._svc("activity_settings", http_context, conn=conn, name=name)

    @get(PREFIX + "/" + CONN + r"/activity/audit")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_activity_audit(self, http_context: Any, conn: str = "") -> Any:
        return self._svc("activity_audit", http_context, conn=conn)

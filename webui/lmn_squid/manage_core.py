# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The management logic of the plugin (page "Squid-Proxy"), free of the WebUI core.

Shared by the WebUI plugin (``views.py``: aj endpoints, one thin method per route) and the
edulution plugin (``edulution/``: its own HTTP server). Everything here talks to the control
planes over the pinned connections of :class:`ConnectionStore`; nothing here touches the AD or
the school server. Those parts differ between the two hosts (the WebUI runs as root on the DC,
the edulution plugin reaches the DC over SSH) and stay with each front end.

Who may call: global administrators only. Each front end checks the role and the origin of a
state-changing request *before* it calls in here (``views.global_admin_only``, the edulution
server's guard); ``identity`` is that checked person and only goes into the audit lines and the
activity log settings (who confirmed the privacy notice).

Errors: :class:`ServiceError` (status + JSON body) for the plugin's own refusals; the errors of
the client, the connection file and the jobs are turned into answers by :func:`error_answer`.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

from .activity_core import ServiceError, forget_instances
from .client import LONG, SHORT, ControlPlaneClient, ControlPlaneError, domain_segment
from .client import instance_path
from .connections import (
    BrokenEntry,
    Connection,
    ConnectionConfigError,
    ConnectionFileError,
    ConnectionStore,
)
from . import jobs

audit = logging.getLogger("lmn_squid.audit")

LIST_KINDS = ("blocklist", "noauth", "allowlist")
# own category (own_x) or own source (own-x) id as the control plane accepts it
CUSTOM_ID_RE = re.compile(r"^own[_-][a-z0-9_-]{1,30}$")
FILTER_KEYS = ("categories", "variants", "schedules", "safesearch")
BULK_MAX = 200

CONN = r"(?P<conn>[^/]+)"
NAME = r"(?P<name>[^/]+)"
INST = "/" + CONN + r"/instances/" + NAME

# (method, path below the plugin's API prefix, method of ManageService, needs PERM_CHANGE)
ROUTES: list[tuple[str, str, str, bool]] = [
    ("GET", r"/connections", "connections", False),
    ("POST", r"/connections", "connection_add", True),
    ("PUT", r"/connections/" + CONN, "connection_update", True),
    ("GET", "/" + CONN + r"/test", "test", False),
    ("GET", "/" + CONN + r"/overview", "overview", False),
    ("GET", "/" + CONN + r"/schema", "schema", False),
    ("POST", "/" + CONN + r"/(?P<op>update-all|reconcile)", "server_op", True),
    ("GET", "/" + CONN + r"/instances", "instances", False),
    ("POST", "/" + CONN + r"/instances", "instance_create", True),
    ("GET", INST, "instance_get", False),
    ("PATCH", INST, "instance_patch", True),
    ("DELETE", INST, "instance_delete", True),
    ("POST", INST + r"/(?P<action>start|stop|restart|rollback)", "instance_action", True),
    ("POST", INST + r"/update", "instance_update", True),
    ("GET", INST + r"/status", "instance_status", False),
    ("GET", INST + r"/(?P<kind>logs|logs/access)", "instance_logs", False),
    ("GET", INST + r"/(?P<kind>blocklist|noauth|allowlist)", "list_get", False),
    ("POST", INST + r"/(?P<kind>blocklist|noauth|allowlist)", "list_add", True),
    (
        "DELETE",
        INST + r"/(?P<kind>blocklist|noauth|allowlist)/(?P<domain>[^/]+)",
        "list_remove",
        True,
    ),
    ("POST", INST + r"/(?P<kind>blocklist|noauth|allowlist)/reload", "list_reload", True),
    ("GET", "/" + CONN + r"/catalog", "catalog", False),
    ("POST", "/" + CONN + r"/catalog/update", "catalog_update", True),
    ("GET", INST + r"/filter", "filter_get", False),
    ("PUT", INST + r"/filter", "filter_put", True),
    ("POST", r"/filter/bulk", "filter_bulk", True),
    ("GET", "/" + CONN + r"/catalog/custom", "custom_get", False),
    ("POST", "/" + CONN + r"/catalog/custom/(?P<kind>categories|sources)", "custom_add", True),
    (
        "DELETE",
        "/" + CONN + r"/catalog/custom/(?P<kind>categories|sources)/(?P<item>[^/]+)",
        "custom_remove",
        True,
    ),
    (
        "GET",
        "/" + CONN + r"/catalog/custom/categories/(?P<item>[^/]+)/domains",
        "custom_domains_get",
        False,
    ),
    (
        "PUT",
        "/" + CONN + r"/catalog/custom/categories/(?P<item>[^/]+)/domains",
        "custom_domains_put",
        True,
    ),
    ("GET", INST + r"/filter/lookup", "filter_lookup", False),
    ("GET", INST + r"/filter/stats", "filter_stats", False),
    ("GET", "/" + CONN + r"/activity", "activity", False),
    ("PUT", INST + r"/activity", "activity_settings", True),
    ("GET", "/" + CONN + r"/activity/audit", "activity_audit", False),
]


def error_answer(exc: BaseException) -> tuple[int, dict[str, Any]] | None:
    """The HTTP answer for an error of this module or the modules it uses; None if unknown."""
    if isinstance(exc, ServiceError):
        return exc.status, exc.data
    if isinstance(exc, ControlPlaneError):
        return exc.http_status(), exc.as_dict()
    if isinstance(exc, ConnectionFileError):
        # 409, not 500: the WebUI answers every 500 with its own "this is likely a bug" dialog
        return 409, {"error": "config", "message": exc.message}
    if isinstance(exc, ConnectionConfigError):
        return 422, {
            "error": "invalid",
            "field": exc.field,
            "code": exc.code,
            "message": exc.message,
        }
    if isinstance(exc, jobs.JobBusy):
        return 409, {"error": "busy", "message": str(exc), "job": exc.job}
    if isinstance(exc, jobs.JobError):
        return 500, {"error": "job", "message": str(exc)}
    return None


def int_param(query: dict[str, Any], key: str, default: int | None = None) -> int | None:
    value = (query or {}).get(key)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ServiceError(
            422, {"error": "invalid", "field": key, "message": f"{key} must be a number"}
        ) from None


def int_body(body: dict[str, Any], key: str) -> int | None:
    value = body.get(key)
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ServiceError(422, {"error": "invalid", "field": key, "message": f"{key}"})
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ServiceError(
            422, {"error": "invalid", "field": key, "message": f"{key} must be a number"}
        ) from None


def filter_body(data: Any) -> dict[str, Any]:
    """Only the keys of the API's FilterSettings go through; the API validates the values."""
    if not isinstance(data, dict):
        raise ServiceError(
            422, {"error": "invalid", "field": "settings", "message": "settings expected"}
        )
    return {k: data[k] for k in FILTER_KEYS if k in data}


def _flag(query: dict[str, Any], key: str) -> bool:
    return str((query or {}).get(key, "")).lower() in ("1", "true")


def _custom_id(item: str) -> str:
    if not CUSTOM_ID_RE.match(item):
        raise ServiceError(422, {"error": "invalid", "field": "id", "message": "id"})
    return item


class ManageService:
    """One method per route of :data:`ROUTES`: ``(identity, query, body, **path params)``.

    ``forget`` drops the activity view's cached instance lists after a settings change (the
    WebUI asks its bridge, the edulution plugin its own cache).
    """

    def __init__(
        self,
        store: ConnectionStore,
        forget: Callable[[str], None] = forget_instances,
    ) -> None:
        self.store = store
        self.forget = forget
        self._routes = [(m, re.compile(f"^{p}$"), n, c) for m, p, n, c in ROUTES]

    # ------------------------------------------------------------------ helpers
    def route(self, method: str, path: str) -> tuple[str, bool, dict[str, str]] | None:
        """(method name, needs the change permission, path parameters) of a request."""
        for m, pattern, name, change in self._routes:
            match = pattern.match(path)
            if match and m == method:
                return name, change, match.groupdict()
        return None

    def connection(self, conn: str) -> Connection:
        found = self.store.get(conn)
        if found is None:
            raise ServiceError(
                404, {"error": "unknown_connection", "message": f"no connection {conn!r}"}
            )
        return found

    def client(self, conn: str) -> ControlPlaneClient:
        return ControlPlaneClient(self.connection(conn))

    @staticmethod
    def audit(identity: str | None, what: str, **fields: Any) -> None:
        # Never the token: fields are connection/instance names, domains and flags only.
        details = " ".join(f"{k}={v}" for k, v in fields.items())
        audit.info("user=%s %s %s", identity, what, details)

    # -------------------------------------------------------------- connections
    def connections(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """Every entry of the file; a broken one with ``broken`` and ``problem``."""
        return [item.public() for item in self.store.items()]

    def connection_add(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        conn = self.store.add(body)
        self.audit(identity, "connection add", conn=conn.name, url=conn.url)
        return conn.public()

    def connection_update(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        updated = self.store.update(conn, body)
        if updated is None:
            raise ServiceError(404, {"error": "unknown_connection", "message": conn})
        self.audit(identity, "connection update", conn=conn, url=updated.url)
        return updated.public()

    def connection_remove(self, identity: str, conn: str) -> Connection | BrokenEntry:
        """Forget the connection (the proxy host is not changed); the removed entry."""
        removed = self.store.remove(conn)
        if removed is None:
            raise ServiceError(404, {"error": "unknown_connection", "message": conn})
        return removed

    # ------------------------------------------------------------ per server
    def test(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        """Test a connection: reachability (health, no token) and the token (version)."""
        client = self.client(conn)
        health = client.request("GET", "/v1/health", auth=False)
        version = client.request("GET", "/v1/version")
        return {"health": health, "version": (version or {}).get("version")}

    def overview(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        """Version, instances and their container state of one server (one card of the page)."""
        client = self.client(conn)
        version = (client.request("GET", "/v1/version") or {}).get("version")
        instances = client.request("GET", "/v1/instances") or []
        try:
            states = client.request("GET", "/v1/status") or []
        except ControlPlaneError as exc:
            if exc.status != 404:  # a control plane before 7.3.11 has no bulk status
                raise
            states = [client.request("GET", instance_path(i["name"], "status")) for i in instances]
        by_name = {s.get("name"): s for s in states if isinstance(s, dict)}
        for inst in instances:
            inst["state"] = by_name.get(inst.get("name"))
        return {"version": version, "instances": instances}

    def schema(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        try:
            return self.client(conn).request("GET", "/v1/schema")
        except ControlPlaneError as exc:
            if exc.status == 404:  # older control plane: the form works without defaults
                return {"instance": None, "instance_patch": None}
            raise

    def server_op(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        op: str = "",
    ) -> Any:
        client = self.client(conn)
        self.audit(identity, op, conn=conn)
        return client.request("POST", f"/v1/{op}", timeouts=LONG)

    # ------------------------------------------------------------- instances
    def instances(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        return self.client(conn).request("GET", "/v1/instances")

    def instance_create(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        client = self.client(conn)
        self.audit(
            identity, "instance create", conn=conn, school=body.get("school"), role=body.get("role")
        )
        return client.request("POST", "/v1/instances", body=body, timeouts=LONG)

    def instance_get(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        client = self.client(conn)
        return client.request("GET", instance_path(name))

    def instance_patch(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name)
        self.audit(identity, "instance patch", conn=conn, name=name, fields=",".join(sorted(body)))
        return client.request("PATCH", path, body=body, timeouts=LONG)

    def instance_delete(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name)
        keep = _flag(query, "keep_logs")
        self.audit(identity, "instance delete", conn=conn, name=name, keep_logs=keep)
        client.request(
            "DELETE", path, query={"keep_logs": "true" if keep else "false"}, timeouts=LONG
        )
        return {"deleted": name}

    def instance_action(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
        action: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name, action)
        self.audit(identity, f"instance {action}", conn=conn, name=name)
        return client.request("POST", path, timeouts=LONG)

    def instance_update(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name, "update")
        data = {k: v for k, v in body.items() if k == "image" and v}
        self.audit(
            identity, "instance update", conn=conn, name=name, image=data.get("image", "default")
        )
        return client.request("POST", path, body=data, timeouts=LONG)

    def instance_status(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        client = self.client(conn)
        return client.request("GET", instance_path(name, "status"))

    def instance_logs(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
        kind: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name, *kind.split("/"))
        params = {
            "tail": int_param(query, "tail"),
            "since": int_param(query, "since"),
            "until": int_param(query, "until"),
            "grep": (query or {}).get("grep") or None,
        }
        return client.request("GET", path, query=params, timeouts=(SHORT[0], 60.0))

    # ----------------------------------------------- blocklist and noauth list
    def list_get(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
        kind: str = "",
    ) -> Any:
        client = self.client(conn)
        return client.request("GET", instance_path(name, kind))

    def list_add(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
        kind: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name, kind)
        domain = str(body.get("domain") or "")
        self.audit(identity, f"{kind} add", conn=conn, name=name, domain=domain)
        return client.request("POST", path, body={"domain": domain})

    def list_remove(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
        kind: str = "",
        domain: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name, kind, domain_segment(domain))
        self.audit(identity, f"{kind} remove", conn=conn, name=name, domain=domain)
        return client.request("DELETE", path)

    def list_reload(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
        kind: str = "",
    ) -> Any:
        client = self.client(conn)
        path = instance_path(name, kind, "reload")
        self.audit(identity, f"{kind} reload", conn=conn, name=name)
        return client.request("POST", path, timeouts=(SHORT[0], 60.0))

    # ------------------------------------------------ category filter (ADR-022)
    def catalog(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        """Catalog of one proxy host: age, categories with groups, sources, licences, profiles."""
        return self.client(conn).request("GET", "/v1/catalog")

    def catalog_update(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        self.audit(identity, "catalog update", conn=conn)
        return self.client(conn).request("POST", "/v1/catalog/update")

    def filter_get(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        return self.client(conn).request("GET", instance_path(name, "filter"))

    def filter_put(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        """Categories, schedules and SafeSearch of one instance (validated by the API)."""
        data = filter_body(body)
        self.audit(
            identity,
            "filter set",
            conn=conn,
            name=name,
            categories=",".join(data.get("categories") or []),
        )
        return self.client(conn).request(
            "PUT", instance_path(name, "filter"), body=data, timeouts=(SHORT[0], 60.0)
        )

    def filter_bulk(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """The same filter settings on several instances, on one or more proxy servers.

        One request per instance, one after the other; the answer lists every instance with
        its own result, so one server that is down does not hide the others.
        """
        targets = body.get("targets")
        if not isinstance(targets, list) or not targets or len(targets) > BULK_MAX:
            raise ServiceError(
                422,
                {
                    "error": "invalid",
                    "field": "targets",
                    "message": f"1 to {BULK_MAX} instances expected",
                },
            )
        settings = filter_body(body.get("settings"))
        results: list[dict[str, Any]] = []
        for target in targets:
            target = target if isinstance(target, dict) else {}
            conn, name = str(target.get("conn") or ""), str(target.get("name") or "")
            row: dict[str, Any] = {"conn": conn, "name": name}
            try:
                found = self.store.get(conn)
                if found is None:
                    raise ControlPlaneError("invalid", f"unknown connection {conn!r}")
                answer = ControlPlaneClient(found).request(
                    "PUT", instance_path(name, "filter"), body=settings, timeouts=(SHORT[0], 60.0)
                )
                answer = answer if isinstance(answer, dict) else {}
                row.update(
                    ok=True,
                    applied=answer.get("applied"),
                    reason=answer.get("reason"),
                    detail=answer.get("detail"),
                )
            except ControlPlaneError as exc:
                row.update(ok=False, **exc.as_dict())
            results.append(row)
        self.audit(
            identity,
            "filter bulk",
            targets=",".join(f"{r['conn']}/{r['name']}" for r in results),
            categories=",".join(settings.get("categories") or []),
            failed=sum(1 for r in results if not r["ok"]),
        )
        return {"results": results}

    # ------------------------------------------- own sources and categories (per server)
    def custom_get(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        return self.client(conn).request("GET", "/v1/catalog/custom")

    def custom_add(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        kind: str = "",
    ) -> Any:
        """An own category or source; the control plane validates every field."""
        keys = (
            ("id", "label", "description")
            if kind == "categories"
            else ("id", "name", "url", "format", "category", "license", "min_entries", "max_mb")
        )
        data = {k: body[k] for k in keys if k in body}
        self.audit(identity, f"own {kind} add", conn=conn, id=data.get("id"), url=data.get("url"))
        return self.client(conn).request("POST", f"/v1/catalog/custom/{kind}", body=data)

    def custom_remove(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        kind: str = "",
        item: str = "",
    ) -> Any:
        _custom_id(item)
        self.audit(identity, f"own {kind} remove", conn=conn, id=item)
        self.client(conn).request("DELETE", f"/v1/catalog/custom/{kind}/{item}")
        return {"removed": item}

    def custom_domains_get(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        item: str = "",
    ) -> Any:
        _custom_id(item)
        return self.client(conn).request("GET", f"/v1/catalog/custom/categories/{item}/domains")

    def custom_domains_put(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        item: str = "",
    ) -> Any:
        _custom_id(item)
        domains = body.get("domains") or []
        if not isinstance(domains, list):
            raise ServiceError(
                422, {"error": "invalid", "field": "domains", "message": "a list of domains"}
            )
        self.audit(identity, "own category domains", conn=conn, id=item, count=len(domains))
        return self.client(conn).request(
            "PUT",
            f"/v1/catalog/custom/categories/{item}/domains",
            body={"domains": [str(d) for d in domains]},
        )

    def filter_lookup(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        domain = str((query or {}).get("domain") or "").strip()
        domain_segment(domain)  # no domain: refused here, nothing is sent
        return self.client(conn).request(
            "GET", instance_path(name, "filter", "lookup"), query={"domain": domain}
        )

    def filter_stats(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        days = int_param(query, "days", 30)
        return self.client(conn).request(
            "GET",
            instance_path(name, "filter", "stats"),
            query={"days": days},
            timeouts=(SHORT[0], 60.0),
        )

    # ------------------------------------------- activity log settings and audit (E1, ADR-023)
    def activity(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        """Activity log settings of every instance of one server, with what is stored."""
        return self.client(conn).request("GET", "/v1/activity")

    def activity_settings(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        conn: str = "",
        name: str = "",
    ) -> Any:
        """Switch the log of one instance on/off, set its retention. Switching on needs the
        confirmed privacy notice; who confirmed it is the logged-in global administrator."""
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise ServiceError(422, {"error": "invalid", "field": "enabled", "message": "bool"})
        payload: dict[str, Any] = {"enabled": enabled, "actor": identity}
        retention = int_body(body, "retention_days")
        if retention is not None:
            payload["retention_days"] = retention
        if enabled and body.get("privacy_confirmed") is True:
            payload["ack_by"] = identity
        if not enabled:
            payload["delete_data"] = body.get("delete_data") is True
        self.audit(
            identity,
            "activity settings",
            connection=conn,
            instance=name,
            enabled=enabled,
            retention=payload.get("retention_days"),
            delete_data=payload.get("delete_data"),
        )
        try:
            # switching on or off replaces the container (health-gated): the long timeout
            return self.client(conn).request(
                "PUT", instance_path(name, "activity"), payload, timeouts=LONG
            )
        finally:
            self.forget(conn)

    def activity_audit(
        self, identity: str, query: dict[str, Any], body: dict[str, Any], conn: str = ""
    ) -> Any:
        """Who read activity data on this server (newest first, 100 per page)."""
        days = max(1, min(int_param(query, "days", 7) or 7, 3650))
        offset = max(0, int_param(query, "offset", 0) or 0)
        actor = str((query or {}).get("actor") or "").strip() or None
        now = int(time.time())
        return self.client(conn).request(
            "GET",
            "/v1/activity/audit",
            query={
                "since": now - days * 86400,
                "until": now + 1,
                "actor": actor,
                "limit": 100,
                "offset": offset,
            },
        )

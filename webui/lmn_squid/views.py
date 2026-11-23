# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP endpoints of the plugin under ``/api/lmn/squid/``.

Every endpoint carries ``@authorize`` (the WebUI permission) AND ``@global_admin_only``
(the session's ``sophomorixRole``, checked on the server on every call), so a school
administrator or teacher gets 403 even if a permission was granted to their role by hand.
Every endpoint of a proxy server names its connection in the path; an unknown connection is
404, never another server.
"""

from __future__ import annotations

import logging
from functools import wraps
from typing import Any, Callable

from aj.api.endpoint import EndpointReturn, endpoint
from aj.api.http import HttpPlugin, delete, get, patch, post, put
from aj.auth import SecurityError, authorize
from jadi import component

from .client import (
    LONG,
    SHORT,
    ControlPlaneClient,
    ControlPlaneError,
    domain_segment,
    instance_path,
)
from .connections import CONFIG_PATH, ConnectionConfigError, ConnectionStore

audit = logging.getLogger("lmn_squid.audit")

PERM_LIST = "lm:squid:list"
PERM_CHANGE = "lm:squid:change"
PREFIX = r"/api/lmn/squid"
CONN = r"(?P<conn>[^/]+)"
NAME = r"(?P<name>[^/]+)"
LIST_KINDS = ("blocklist", "noauth")


def require_global_admin(context: Any) -> None:
    """Raise :class:`SecurityError` unless the session is a global administrator (or root).

    ``root`` is the WebUI's local superuser and can read the token file anyway.
    """
    if getattr(context, "identity", None) == "root":
        return
    profile = getattr(context, "profile", None) or {}
    if not isinstance(profile, dict) or profile.get("sophomorixRole") != "globaladministrator":
        raise SecurityError("lm:squid (globaladministrator only)")


def global_admin_only(fx: Callable[..., Any]) -> Callable[..., Any]:
    """Server-side role check plus translation of plugin errors into HTTP answers."""

    @wraps(fx)
    def wrapper(self: Any, http_context: Any, **kwargs: Any) -> Any:
        require_global_admin(self.context)
        try:
            return fx(self, http_context, **kwargs)
        except ControlPlaneError as exc:
            raise EndpointReturn(exc.http_status(), exc.as_dict()) from None
        except ConnectionConfigError as exc:
            raise EndpointReturn(
                422, {"error": "invalid", "field": exc.field, "message": exc.message}
            ) from None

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


def _int_param(http_context: Any, key: str, default: int | None = None) -> int | None:
    value = (http_context.query or {}).get(key)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise EndpointReturn(
            422, {"error": "invalid", "field": key, "message": f"{key} must be a number"}
        ) from None


@component(HttpPlugin)
class Handler(HttpPlugin):
    def __init__(self, context: Any) -> None:
        self.context = context
        self.store = ConnectionStore(CONFIG_PATH)

    # ------------------------------------------------------------------ helpers
    def _client(self, conn: str) -> ControlPlaneClient:
        found = self.store.get(conn)
        if found is None:
            raise EndpointReturn(
                404, {"error": "unknown_connection", "message": f"no connection {conn!r}"}
            )
        return ControlPlaneClient(found)

    def _audit(self, what: str, **fields: Any) -> None:
        # Never the token: fields are connection/instance names, domains and flags only.
        details = " ".join(f"{k}={v}" for k, v in fields.items())
        audit.info("user=%s %s %s", getattr(self.context, "identity", None), what, details)

    # -------------------------------------------------------------- connections
    @get(PREFIX + r"/connections")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_connections(self, http_context: Any) -> Any:
        return [c.public() for c in self.store.load().values()]

    @post(PREFIX + r"/connections")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_connection_add(self, http_context: Any) -> Any:
        conn = self.store.add(_body(http_context))
        self._audit("connection add", conn=conn.name, url=conn.url)
        return conn.public()

    @put(PREFIX + r"/connections/" + CONN)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_connection_update(self, http_context: Any, conn: str = "") -> Any:
        updated = self.store.update(conn, _body(http_context))
        if updated is None:
            raise EndpointReturn(404, {"error": "unknown_connection", "message": conn})
        self._audit("connection update", conn=conn, url=updated.url)
        return updated.public()

    @delete(PREFIX + r"/connections/" + CONN)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_connection_remove(self, http_context: Any, conn: str = "") -> Any:
        if not self.store.remove(conn):
            raise EndpointReturn(404, {"error": "unknown_connection", "message": conn})
        self._audit("connection remove", conn=conn)
        return {"removed": conn}

    # ------------------------------------------------------------ per server
    @get(PREFIX + "/" + CONN + r"/test")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_test(self, http_context: Any, conn: str = "") -> Any:
        """Test a connection: reachability (health, no token) and the token (version)."""
        client = self._client(conn)
        health = client.request("GET", "/v1/health", auth=False)
        version = client.request("GET", "/v1/version")
        return {"health": health, "version": (version or {}).get("version")}

    @get(PREFIX + "/" + CONN + r"/overview")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_overview(self, http_context: Any, conn: str = "") -> Any:
        """Version, instances and their container state of one server (one card of the page)."""
        client = self._client(conn)
        version = (client.request("GET", "/v1/version") or {}).get("version")
        instances = client.request("GET", "/v1/instances") or []
        try:
            states = client.request("GET", "/v1/status") or []
        except ControlPlaneError as exc:
            if exc.status != 404:  # a control plane before 7.3.10 has no bulk status
                raise
            states = [client.request("GET", instance_path(i["name"], "status")) for i in instances]
        by_name = {s.get("name"): s for s in states if isinstance(s, dict)}
        for inst in instances:
            inst["state"] = by_name.get(inst.get("name"))
        return {"version": version, "instances": instances}

    @get(PREFIX + "/" + CONN + r"/schema")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_schema(self, http_context: Any, conn: str = "") -> Any:
        try:
            return self._client(conn).request("GET", "/v1/schema")
        except ControlPlaneError as exc:
            if exc.status == 404:  # older control plane: the form works without defaults
                return {"instance": None, "instance_patch": None}
            raise

    @post(PREFIX + "/" + CONN + r"/(?P<op>update-all|reconcile)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_server_op(self, http_context: Any, conn: str = "", op: str = "") -> Any:
        client = self._client(conn)
        self._audit(op, conn=conn)
        return client.request("POST", f"/v1/{op}", timeouts=LONG)

    # ------------------------------------------------------------- instances
    @get(PREFIX + "/" + CONN + r"/instances")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instances(self, http_context: Any, conn: str = "") -> Any:
        return self._client(conn).request("GET", "/v1/instances")

    @post(PREFIX + "/" + CONN + r"/instances")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_create(self, http_context: Any, conn: str = "") -> Any:
        client = self._client(conn)
        body = _body(http_context)
        self._audit("instance create", conn=conn, school=body.get("school"), role=body.get("role"))
        return client.request("POST", "/v1/instances", body=body, timeouts=LONG)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME)
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_get(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        client = self._client(conn)
        return client.request("GET", instance_path(name))

    @patch(PREFIX + "/" + CONN + r"/instances/" + NAME)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_patch(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        client = self._client(conn)
        path = instance_path(name)
        body = _body(http_context)
        self._audit("instance patch", conn=conn, name=name, fields=",".join(sorted(body)))
        return client.request("PATCH", path, body=body, timeouts=LONG)

    @delete(PREFIX + "/" + CONN + r"/instances/" + NAME)
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_delete(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        client = self._client(conn)
        path = instance_path(name)
        keep = str((http_context.query or {}).get("keep_logs", "")).lower() in ("1", "true")
        self._audit("instance delete", conn=conn, name=name, keep_logs=keep)
        client.request(
            "DELETE", path, query={"keep_logs": "true" if keep else "false"}, timeouts=LONG
        )
        return {"deleted": name}

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<action>start|stop|restart|rollback)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_action(
        self, http_context: Any, conn: str = "", name: str = "", action: str = ""
    ) -> Any:
        client = self._client(conn)
        path = instance_path(name, action)
        self._audit(f"instance {action}", conn=conn, name=name)
        return client.request("POST", path, timeouts=LONG)

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/update")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_update(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        client = self._client(conn)
        path = instance_path(name, "update")
        body = {k: v for k, v in _body(http_context).items() if k == "image" and v}
        self._audit("instance update", conn=conn, name=name, image=body.get("image", "default"))
        return client.request("POST", path, body=body, timeouts=LONG)

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/status")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_status(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        client = self._client(conn)
        return client.request("GET", instance_path(name, "status"))

    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>logs|logs/access)")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_instance_logs(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        client = self._client(conn)
        path = instance_path(name, *kind.split("/"))
        query = {
            "tail": _int_param(http_context, "tail"),
            "since": _int_param(http_context, "since"),
            "until": _int_param(http_context, "until"),
            "grep": (http_context.query or {}).get("grep") or None,
        }
        return client.request("GET", path, query=query, timeouts=(SHORT[0], 60.0))

    # ----------------------------------------------- blocklist and noauth list
    @get(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>blocklist|noauth)")
    @authorize(PERM_LIST)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_get(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        client = self._client(conn)
        return client.request("GET", instance_path(name, kind))

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>blocklist|noauth)")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_add(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        client = self._client(conn)
        path = instance_path(name, kind)
        domain = str(_body(http_context).get("domain") or "")
        self._audit(f"{kind} add", conn=conn, name=name, domain=domain)
        return client.request("POST", path, body={"domain": domain})

    @delete(
        PREFIX
        + "/"
        + CONN
        + r"/instances/"
        + NAME
        + r"/(?P<kind>blocklist|noauth)/(?P<domain>[^/]+)"
    )
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_remove(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = "", domain: str = ""
    ) -> Any:
        client = self._client(conn)
        path = instance_path(name, kind, domain_segment(domain))
        self._audit(f"{kind} remove", conn=conn, name=name, domain=domain)
        return client.request("DELETE", path)

    @post(PREFIX + "/" + CONN + r"/instances/" + NAME + r"/(?P<kind>blocklist|noauth)/reload")
    @authorize(PERM_CHANGE)
    @endpoint(api=True)
    @global_admin_only
    def handle_list_reload(
        self, http_context: Any, conn: str = "", name: str = "", kind: str = ""
    ) -> Any:
        client = self._client(conn)
        path = instance_path(name, kind, "reload")
        self._audit(f"{kind} reload", conn=conn, name=name)
        return client.request("POST", path, timeouts=(SHORT[0], 60.0))

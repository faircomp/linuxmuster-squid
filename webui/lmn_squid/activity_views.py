# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP endpoints of the activity log view ("Internetprotokoll", ADR-023) under
``/api/lmn/squid-activity/``.

Every endpoint carries ``@authorize('lm:squid:activity')`` (true for globaladministrator,
schooladministrator and teacher in permissions.yml) and computes the person's scope from the AD
on the server (:mod:`activity_scope`): a teacher's requests carry exactly the students of their
classes and projects as the ``users`` list to the proxies, which filter on it; a user or group
outside the scope is 403 before any proxy is asked. Students and other roles get 403 even if a
permission was granted by hand. Export is for school and global administrators, the settings
and the audit log for global administrators. State-changing requests (all POST/PUT) pass the
same-origin check of the management view. Every proxy whose instances belong to the school is
asked in parallel; one that does not answer is named and does not block the others.
"""

from __future__ import annotations

import logging
import time
from concurrent import futures
from functools import wraps
from typing import Any, Callable

from aj.api.endpoint import EndpointReturn, endpoint
from aj.api.http import HttpPlugin, get, post, put
from aj.auth import authorize
from jadi import component

from .activity_scope import (
    SCHOOL_RE,
    DirectoryError,
    USER_RE,
    LdapDirectory,
    Scope,
    ScopeDenied,
    scope_for,
)
from .client import LONG, SHORT, ControlPlaneClient, ControlPlaneError, instance_path
from .connections import CONFIG_PATH, Connection, ConnectionFileError, ConnectionStore
from .views import STATE_CHANGING, _body, check_same_origin

audit = logging.getLogger("lmn_squid.audit")

PERM_ACTIVITY = "lm:squid:activity"
PREFIX = r"/api/lmn/squid-activity"
MAX_RANGE = 366 * 86400
WORKERS = 8
# what the browser may choose (the proxy enforces its own limits as well)
RESOLUTIONS = ("hour", "minute")
SORTS = ("requests", "blocked", "last", "name", "bytes")


def activity_endpoint(fx: Callable[..., Any]) -> Callable[..., Any]:
    """Same-origin check of state-changing requests, scope errors as 403, plugin errors as
    readable answers (never a traceback)."""

    @wraps(fx)
    def wrapper(self: Any, http_context: Any, **kwargs: Any) -> Any:
        if str(getattr(http_context, "method", "")).upper() in STATE_CHANGING:
            check_same_origin(http_context)
        try:
            return fx(self, http_context, **kwargs)
        except ScopeDenied as exc:
            raise EndpointReturn(403, {"error": "scope", "message": str(exc)}) from None
        except DirectoryError as exc:
            raise EndpointReturn(503, {"error": "directory", "message": str(exc)}) from None
        except ControlPlaneError as exc:
            raise EndpointReturn(exc.http_status(), exc.as_dict()) from None
        except ConnectionFileError as exc:
            raise EndpointReturn(409, {"error": "config", "message": exc.message}) from None

    return wrapper


def _int(body: dict[str, Any], key: str, default: int | None = None) -> int:
    value = body.get(key, default)
    if isinstance(value, bool) or value is None:
        raise EndpointReturn(422, {"error": "invalid", "field": key, "message": f"{key} missing"})
    try:
        return int(value)
    except (TypeError, ValueError):
        raise EndpointReturn(
            422, {"error": "invalid", "field": key, "message": f"{key} must be a number"}
        ) from None


def _range(body: dict[str, Any]) -> tuple[int, int]:
    since, until = _int(body, "since"), _int(body, "until")
    if since < 0 or until <= since or until - since > MAX_RANGE:
        raise EndpointReturn(
            422, {"error": "invalid", "field": "until", "message": "invalid time range"}
        )
    return since, until


def _school(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not SCHOOL_RE.match(value):
        raise EndpointReturn(422, {"error": "invalid", "field": "school", "message": "school"})
    return value


@component(HttpPlugin)
class ActivityHandler(HttpPlugin):
    # Replaceable in tests (a fake AD with the same shape).
    directory_factory: Callable[[], Any] = LdapDirectory

    def __init__(self, context: Any) -> None:
        self.context = context
        self.store = ConnectionStore(CONFIG_PATH)

    # ------------------------------------------------------------------ helpers
    def _scope(self, school: str | None = None) -> Scope:
        return scope_for(getattr(self.context, "identity", None), self.directory_factory(), school)

    def _require_global(self, scope: Scope) -> None:
        if not scope.is_global:
            raise ScopeDenied("global administrators only")

    def _audit_info(self, scope: Scope, label: str) -> dict[str, Any]:
        return {"actor": scope.user, "role": scope.role, "scope": label[:256]}

    def _log(self, scope: Scope, what: str, label: str) -> None:
        audit.info("user=%s role=%s activity %s scope=%s", scope.user, scope.role, what, label)

    def _fan_out(
        self, call: Callable[[Connection, ControlPlaneClient], Any]
    ) -> tuple[list[tuple[Connection, Any]], list[dict[str, str]]]:
        """``call`` on every connection in parallel: (results, connections that failed)."""
        conns = list(self.store.load().values())
        results: list[tuple[Connection, Any]] = []
        failed: list[dict[str, str]] = []
        if not conns:
            return results, failed
        with futures.ThreadPoolExecutor(max_workers=min(WORKERS, len(conns))) as pool:
            jobs = {pool.submit(call, c, ControlPlaneClient(c)): c for c in conns}
            for job in futures.as_completed(jobs):
                conn = jobs[job]
                try:
                    results.append((conn, job.result()))
                except ControlPlaneError as exc:
                    failed.append(
                        {"connection": conn.display_name or conn.name, "message": exc.message}
                    )
                except Exception as exc:  # noqa: BLE001 - one proxy never blocks the view
                    failed.append(
                        {"connection": conn.display_name or conn.name, "message": str(exc)[:300]}
                    )
        results.sort(key=lambda item: item[0].name)
        return results, failed

    @staticmethod
    def _instances(overview: Any, scope: Scope) -> list[str]:
        """The instances of one proxy that hold activity data of the scope's school."""
        found = []
        for inst in (overview or {}).get("instances") or []:
            if not isinstance(inst, dict):
                continue
            usage = inst.get("usage") or {}
            if not (inst.get("enabled") or usage.get("days")):
                continue
            if scope.school is not None and inst.get("school") != scope.school:
                continue
            found.append(str(inst.get("name")))
        return found

    def _query(
        self,
        scope: Scope,
        path: str,
        body: dict[str, Any],
        timeouts: tuple[float, float] = SHORT,
        text: bool = False,
    ) -> tuple[list[Any], list[dict[str, str]]]:
        """POST ``body`` to ``path`` of every proxy with matching instances."""

        def call(_conn: Connection, client: ControlPlaneClient) -> Any:
            names = self._instances(client.request("GET", "/v1/activity"), scope)
            if not names:
                return None
            return client.request(
                "POST", path, {**body, "instances": names}, timeouts=timeouts, text=text
            )

        results, failed = self._fan_out(call)
        return [r for _c, r in results if r is not None], failed

    def _users_for(self, scope: Scope, body: dict[str, Any]) -> tuple[list[str] | None, str]:
        """The users list sent to the proxies and a label for the audit log."""
        group = body.get("group")
        if isinstance(group, dict) and group.get("name"):
            g = scope.group(str(group.get("kind") or ""), str(group.get("name")))
            members = [m["user"] for m in g.members]
            return scope.restrict(members), f"{g.kind} {g.name}"
        if scope.users is None:
            return None, f"school {scope.school}" if scope.school else "all schools"
        return sorted(scope.users), f"all visible users ({scope.school})"

    # ------------------------------------------------------------------ scope
    @get(PREFIX + r"/scope")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_scope(self, http_context: Any) -> Any:
        """What the person may look at: role, school, classes and projects with members."""
        school = _school((http_context.query or {}).get("school"))
        scope = self._scope(school)
        schools: list[str] = []
        if scope.is_global:
            results, _failed = self._fan_out(
                lambda _c, client: client.request("GET", "/v1/activity")
            )
            schools = sorted(
                {
                    str(i.get("school"))
                    for _c, r in results
                    for i in (r or {}).get("instances") or []
                    if isinstance(i, dict) and i.get("school")
                }
            )
        return {
            "user": scope.user,
            "role": scope.role,
            "school": scope.school,
            "schools": schools,
            "can_export": scope.can_export,
            "is_global": scope.is_global,
            "groups": [{**g.brief(), "members": g.members} for g in scope.groups],
        }

    # ---------------------------------------------------------------- queries
    @post(PREFIX + r"/query/users")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_users(self, http_context: Any) -> Any:
        """Per user: requests, blocked, domains, last seen, active now (merged over proxies)."""
        body = _body(http_context)
        scope = self._scope(_school(body.get("school")))
        since, until = _range(body)
        users, label = self._users_for(scope, body)
        sort = body.get("sort") if body.get("sort") in SORTS else "requests"
        self._log(scope, "users", label)
        if users == []:
            return {"users": [], "unreachable": []}
        results, failed = self._query(
            scope,
            "/v1/activity/users",
            {
                "since": since,
                "until": until,
                "users": users,
                "limit": 1000,
                "sort": sort,
                "audit": self._audit_info(scope, label),
            },
        )
        merged: dict[str, dict[str, Any]] = {}
        for result in results:
            for row in result.get("users") or []:
                cur = merged.get(row["user"])
                if cur is None:
                    merged[row["user"]] = dict(row)
                    continue
                for key in ("requests", "bytes", "blocked"):
                    cur[key] = int(cur.get(key) or 0) + int(row.get(key) or 0)
                if row.get("domains") is not None:
                    cur["domains"] = int(cur.get("domains") or 0) + int(row["domains"])
                cur["last"] = max(int(cur.get("last") or 0), int(row.get("last") or 0))
                cur["active_now"] = bool(cur.get("active_now") or row.get("active_now"))
        for name, row in merged.items():
            row["display"] = scope.names.get(name, name)
        return {"users": list(merged.values()), "unreachable": failed}

    @post(PREFIX + r"/query/timeline")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_timeline(self, http_context: Any) -> Any:
        """One user's activity per hour (heat map) or per minute and domain."""
        body = _body(http_context)
        scope = self._scope(_school(body.get("school")))
        since, until = _range(body)
        user = str(body.get("user") or "").lower()
        if not USER_RE.match(user):
            raise EndpointReturn(422, {"error": "invalid", "field": "user", "message": "user"})
        scope.check_user(user)
        resolution = body.get("resolution") if body.get("resolution") in RESOLUTIONS else "hour"
        self._log(scope, f"timeline {resolution}", f"user {user}")
        results, failed = self._query(
            scope,
            "/v1/activity/timeline",
            {
                "since": since,
                "until": until,
                "user": user,
                "users": None if scope.users is None else [user],
                "resolution": resolution,
                "limit": 5000 if resolution == "minute" else 1000,
                "audit": self._audit_info(scope, f"user {user}"),
            },
        )
        rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        for result in results:
            for row in result.get("rows") or []:
                key = (row.get("t"), row.get("domain"))
                cur = rows.get(key)
                if cur is None:
                    rows[key] = dict(row)
                    continue
                for k in ("requests", "bytes", "blocked"):
                    cur[k] = int(cur.get(k) or 0) + int(row.get(k) or 0)
        ordered = [rows[k] for k in sorted(rows, key=lambda k: (k[0] or 0, k[1] or ""))]
        return {
            "user": user,
            "display": scope.names.get(user, user),
            "resolution": resolution,
            "rows": ordered,
            "unreachable": failed,
        }

    @post(PREFIX + r"/query/domains")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_domains(self, http_context: Any) -> Any:
        """Top domains of a group, a user or the whole scope."""
        body = _body(http_context)
        scope = self._scope(_school(body.get("school")))
        since, until = _range(body)
        user = str(body.get("user") or "").lower()
        if user:
            if not USER_RE.match(user):
                raise EndpointReturn(422, {"error": "invalid", "field": "user", "message": "user"})
            scope.check_user(user)
            users: list[str] | None = [user]
            label = f"user {user}"
        else:
            users, label = self._users_for(scope, body)
        self._log(scope, "domains", label)
        if users == []:
            return {"domains": [], "unreachable": []}
        results, failed = self._query(
            scope,
            "/v1/activity/domains",
            {
                "since": since,
                "until": until,
                "users": users,
                "limit": 100,
                "audit": self._audit_info(scope, label),
            },
        )
        merged: dict[str, dict[str, Any]] = {}
        for result in results:
            for row in result.get("domains") or []:
                cur = merged.get(row["domain"])
                if cur is None:
                    merged[row["domain"]] = dict(row)
                    continue
                for k in ("requests", "bytes", "blocked", "users"):
                    cur[k] = int(cur.get(k) or 0) + int(row.get(k) or 0)
                cur["category"] = cur.get("category") or row.get("category")
        ordered = sorted(merged.values(), key=lambda r: (-int(r["requests"]), r["domain"]))
        return {"domains": ordered[:100], "unreachable": failed}

    @post(PREFIX + r"/query/search")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_search(self, http_context: Any) -> Any:
        """Who of the scope was on a domain (or a subdomain of it)."""
        body = _body(http_context)
        scope = self._scope(_school(body.get("school")))
        since, until = _range(body)
        domain = str(body.get("domain") or "").strip().lower()
        if not domain or len(domain) > 253 or any(c.isspace() for c in domain):
            raise EndpointReturn(422, {"error": "invalid", "field": "domain", "message": "domain"})
        users, label = self._users_for(scope, body)
        self._log(scope, "search", f"{label} domain {domain}")
        if users == []:
            return {"users": [], "unreachable": []}
        results, failed = self._query(
            scope,
            "/v1/activity/search",
            {
                "since": since,
                "until": until,
                "users": users,
                "domain": domain,
                "limit": 1000,
                "audit": self._audit_info(scope, label),
            },
        )
        merged: dict[str, dict[str, Any]] = {}
        for result in results:
            for row in result.get("users") or []:
                cur = merged.get(row["user"])
                if cur is None:
                    merged[row["user"]] = dict(row)
                    continue
                cur["requests"] = int(cur["requests"]) + int(row["requests"])
                cur["blocked"] = int(cur["blocked"]) + int(row["blocked"])
                cur["first"] = min(int(cur["first"]), int(row["first"]))
                cur["last"] = max(int(cur["last"]), int(row["last"]))
                cur["domains"] = sorted(set(cur["domains"]) | set(row["domains"]))[:10]
        for name, row in merged.items():
            row["display"] = scope.names.get(name, name)
        ordered = sorted(merged.values(), key=lambda r: (-int(r["requests"]), r["user"]))
        return {"domain": domain, "users": ordered, "unreachable": failed}

    @post(PREFIX + r"/export")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_export(self, http_context: Any) -> Any:
        """CSV per minute, user and domain: school and global administrators only."""
        body = _body(http_context)
        scope = self._scope(_school(body.get("school")))
        if not scope.can_export:
            raise ScopeDenied("export is for school and global administrators")
        since, until = _range(body)
        users, label = self._users_for(scope, body)
        self._log(scope, "export", label)
        if users == []:
            return {"csv": "time,user,domain,requests,bytes,blocked,category\n", "unreachable": []}
        results, failed = self._query(
            scope,
            "/v1/activity/export",
            {
                "since": since,
                "until": until,
                "users": users,
                "audit": self._audit_info(scope, label),
            },
            timeouts=LONG,
            text=True,
        )
        header = "time,user,domain,requests,bytes,blocked,category\n"
        parts = [header]
        for text in results:
            body_text = str(text or "")
            parts.append(body_text[len(header) :] if body_text.startswith(header) else body_text)
        return {"csv": "".join(parts), "unreachable": failed}

    # ------------------------------------------------- global administrators
    @get(PREFIX + r"/audit")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_audit(self, http_context: Any) -> Any:
        """Who read activity data, from every proxy (newest first)."""
        scope = self._scope()
        self._require_global(scope)
        query = http_context.query or {}
        try:
            days = max(1, min(int(query.get("days") or 7), 3650))
        except ValueError:
            days = 7
        actor = str(query.get("actor") or "") or None
        now = int(time.time())
        params = {"since": now - days * 86400, "until": now + 1, "limit": 1000, "actor": actor}
        results, failed = self._fan_out(
            lambda _c, client: client.request("GET", "/v1/activity/audit", query=params)
        )
        entries = []
        for conn, result in results:
            for entry in (result or {}).get("entries") or []:
                entries.append({**entry, "connection": conn.display_name or conn.name})
        entries.sort(key=lambda e: -int(e.get("ts") or 0))
        return {"entries": entries[:1000], "unreachable": failed}

    @get(PREFIX + r"/settings")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_settings(self, http_context: Any) -> Any:
        """The activity log settings of every instance on every proxy."""
        scope = self._scope()
        self._require_global(scope)
        results, failed = self._fan_out(lambda _c, client: client.request("GET", "/v1/activity"))
        servers = [
            {
                "connection": conn.name,
                "display_name": conn.display_name or conn.name,
                "timezone": (r or {}).get("timezone"),
                "instances": (r or {}).get("instances") or [],
            }
            for conn, r in results
        ]
        return {"servers": servers, "unreachable": failed}

    @put(PREFIX + r"/settings/(?P<conn>[^/]+)/(?P<name>[^/]+)")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @activity_endpoint
    def handle_put_settings(self, http_context: Any, conn: str = "", name: str = "") -> Any:
        """Switch the log of one instance on/off, set its retention; switching on needs the
        confirmed privacy notice (stored on the proxy with who and when)."""
        scope = self._scope()
        self._require_global(scope)
        found = self.store.get(conn)
        if found is None:
            raise EndpointReturn(404, {"error": "unknown_connection", "message": conn})
        body = _body(http_context)
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise EndpointReturn(422, {"error": "invalid", "field": "enabled", "message": "bool"})
        payload: dict[str, Any] = {"enabled": enabled, "actor": scope.user}
        if body.get("retention_days") not in (None, ""):
            payload["retention_days"] = _int(body, "retention_days")
        if enabled:
            if body.get("privacy_confirmed") is True:
                payload["ack_by"] = scope.user
        else:
            payload["delete_data"] = body.get("delete_data") is True
        audit.info(
            "user=%s activity settings connection=%s instance=%s enabled=%s retention=%s "
            "delete_data=%s",
            scope.user,
            conn,
            name,
            enabled,
            payload.get("retention_days"),
            payload.get("delete_data"),
        )
        # switching on or off replaces the container (health-gated): the long timeout
        return ControlPlaneClient(found).request(
            "PUT", instance_path(name, "activity"), payload, timeouts=LONG
        )

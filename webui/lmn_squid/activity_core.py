# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The logic of the activity view ("Internetnutzung", ADR-023), free of the WebUI core.

It runs in the bridge (``bridge.py``, root, one process, threads), never in a WebUI worker:
teachers' workers run with the teacher's own UID and cannot read the proxies' tokens, and
Ajenti's gevent workers are forked after the plugins are imported (lab 2026-11-25, A6/A7). The
caller's identity comes from the bridge (SO_PEERCRED); the scope is computed here from the AD
(:mod:`activity_scope`) and only the users of that scope go to the proxies, which filter on them
and audit every read before it happens. Every request is written to the system log as well
(tag ``lmn-squid-activity``, authpriv), refused ones and those that needed no proxy included.

Performance (spec ``ux-ueberarbeitung.md`` §4): the scope and the proxies' instance lists are
cached briefly (never activity data); all relevant proxies are asked in parallel with an
overall deadline of 5 s; a proxy that does not answer in time, refuses or reports a limit is
named with the kind of failure, the others' data are shown. Proxies that cannot hold data of
the asked school (tagged with other schools, or too old for the activity log) are left out and
never make a request fail (A8).
"""

from __future__ import annotations

import logging
import os
import re
import syslog
import threading
import time
from concurrent import futures
from typing import Any, Callable

from .activity_scope import (
    SCHOOL_RE,
    USER_RE,
    DirectoryError,
    LdapDirectory,
    Scope,
    ScopeDenied,
    cached_scope,
)
from .client import LONG, NOT_MODIFIED, ControlPlaneClient, ControlPlaneError
from .connections import CONFIG_PATH, Connection, ConnectionFileError, ConnectionStore

logger = logging.getLogger("lmn_squid.activity")

# What the page shows for an error of the bridge itself (the details are in its journal)
INTERNAL_MESSAGE = (
    "Interner Fehler des Dienstes der Internetnutzung; Einzelheiten im Journal "
    "(journalctl -u linuxmuster-squid-webui-activity)."
)

MAX_RANGE = 366 * 86400
WORKERS = 8
DEADLINE = 5.0  # all proxies of one view request, seconds
VIEW_TIMEOUTS = (2.0, 5.0)  # connect, read per proxy request
INSTANCES_TTL = 60.0
PEOPLE_MAX = 10
SORTS = ("requests", "blocked", "last", "name", "bytes")
# connection name -> (fetched at, light overview of GET /v1/activity?usage=false)
_INSTANCES: dict[str, tuple[float, Any]] = {}
_INSTANCES_LOCK = threading.Lock()
_POOL: futures.ThreadPoolExecutor | None = None
_POOL_PID = 0
_POOL_LOCK = threading.Lock()


class ServiceError(Exception):
    """An answer other than 200: the HTTP status and the JSON body for the page."""

    def __init__(self, status: int, data: dict[str, Any]) -> None:
        super().__init__(status)
        self.status = status
        self.data = data


def _pool() -> futures.ThreadPoolExecutor:
    """The thread pool of this process, made on first use (never before a fork)."""
    global _POOL, _POOL_PID
    with _POOL_LOCK:
        if _POOL is None or _POOL_PID != os.getpid():
            _POOL = futures.ThreadPoolExecutor(
                max_workers=WORKERS, thread_name_prefix="lmn-squid-activity"
            )
            _POOL_PID = os.getpid()
        return _POOL


def forget_instances(conn: str | None = None) -> None:
    """Drop the cached instance list (after a settings change in the management page)."""
    with _INSTANCES_LOCK:
        if conn is None:
            _INSTANCES.clear()
        else:
            _INSTANCES.pop(conn, None)


def audit_line(text: str) -> None:
    """One line in the system log (authpriv, tag lmn-squid-activity); replaceable in tests."""
    syslog.openlog("lmn-squid-activity", syslog.LOG_PID, syslog.LOG_AUTHPRIV)
    syslog.syslog(syslog.LOG_INFO, text)


def _int(body: dict[str, Any], key: str, default: int | None = None) -> int:
    value = body.get(key, default)
    if isinstance(value, bool) or value is None:
        raise ServiceError(422, {"error": "invalid", "field": key, "message": f"{key} missing"})
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ServiceError(
            422, {"error": "invalid", "field": key, "message": f"{key} must be a number"}
        ) from None


def _range(body: dict[str, Any]) -> tuple[int, int]:
    since, until = _int(body, "since"), _int(body, "until")
    if since < 0 or until <= since or until - since > MAX_RANGE:
        raise ServiceError(
            422, {"error": "invalid", "field": "until", "message": "invalid time range"}
        )
    return since, until


def _school(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not SCHOOL_RE.match(value):
        raise ServiceError(422, {"error": "invalid", "field": "school", "message": "school"})
    return value


def _user(value: Any) -> str:
    user = str(value or "").lower()
    if not USER_RE.match(user):
        raise ServiceError(422, {"error": "invalid", "field": "user", "message": "user"})
    return user


def _failure(conn: Connection, exc: Exception) -> dict[str, Any]:
    """A failed proxy as the page shows it: the kind of failure and the proxy's own words."""
    name = conn.display_name or conn.name
    if isinstance(exc, ControlPlaneError):
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.kind == "http" and exc.status == 422 and detail.get("code"):
            return {
                "connection": name,
                "kind": "limit",
                "code": detail.get("code"),
                "message": str(detail.get("message") or exc.message),
            }
        if exc.kind == "http" and isinstance(detail, dict) and detail.get("message"):
            return {"connection": name, "kind": "error", "message": str(detail["message"])}
        kind = exc.kind if exc.kind != "http" else "error"
        return {"connection": name, "kind": kind, "message": exc.message}
    # an unexpected error: its class and text go to the journal, not to the page
    logger.warning("proxy %s: %s: %s", name, type(exc).__name__, str(exc)[:300])
    return {"connection": name, "kind": "error", "message": ""}


class ActivityService:
    """The activity view's logic; runs in the bridge (root), one instance for all callers."""

    def __init__(
        self,
        store: ConnectionStore | None = None,
        directory_factory: Callable[[], Any] = LdapDirectory,
        audit: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store or ConnectionStore(CONFIG_PATH)
        self.directory_factory = directory_factory
        self._audit_sink = audit or audit_line

    # ------------------------------------------------------------------ helpers
    def audit(self, text: str) -> None:
        try:
            self._audit_sink(text)
        except OSError as exc:  # no /dev/log (tests, containers): the WebUI's own log
            logger.warning("activity audit line not written (%s): %s", exc, text)

    def _scope(self, identity: str, school: str | None = None) -> Scope:
        return cached_scope(identity, self.directory_factory(), school)

    def _audit_info(self, scope: Scope, label: str) -> dict[str, Any]:
        return {"actor": scope.user, "role": scope.role, "scope": label[:256]}

    def _log(self, scope: Scope, what: str, label: str, result: str = "asked") -> None:
        self.audit(
            f"user={scope.user} role={scope.role} school={scope.school or '-'} {what} "
            f"scope={label} result={result}"
        )

    def _fan_out(
        self,
        call: Callable[[Connection, ControlPlaneClient], Any],
        deadline: float = DEADLINE,
        school: str | None = None,
    ) -> tuple[list[tuple[Connection, Any, float]], list[dict[str, Any]]]:
        """``call`` on every connection in parallel within ``deadline``: (results with their
        time in ms, failures with their kind). With ``school``, a connection tagged with other
        schools only (its ``schools``) is not asked."""
        conns = [
            c
            for c in self.store.load().values()
            if school is None or not c.schools or school in c.schools
        ]
        results: list[tuple[Connection, Any, float]] = []
        failed: list[dict[str, Any]] = []
        if not conns:
            return results, failed

        def timed(conn: Connection) -> tuple[Any, float]:
            started = time.monotonic()
            value = call(conn, ControlPlaneClient(conn))
            return value, (time.monotonic() - started) * 1000

        jobs = {_pool().submit(timed, c): c for c in conns}
        done, pending = futures.wait(jobs, timeout=deadline)
        for job in done:
            conn = jobs[job]
            try:
                value, ms = job.result()
                results.append((conn, value, ms))
            except Exception as exc:  # noqa: BLE001 - one proxy never blocks the view
                failed.append(_failure(conn, exc))
        for job in pending:
            conn = jobs[job]
            failed.append(
                {
                    "connection": conn.display_name or conn.name,
                    "kind": "timeout",
                    "message": f"no answer within {deadline:.0f} s",
                }
            )
        results.sort(key=lambda item: item[0].name)
        failed.sort(key=lambda f: f["connection"])
        return results, failed

    @staticmethod
    def _overview(conn: Connection, client: ControlPlaneClient) -> Any:
        now = time.monotonic()
        with _INSTANCES_LOCK:
            hit = _INSTANCES.get(conn.name)
            if hit is not None and now - hit[0] < INSTANCES_TTL:
                return hit[1]
        data = client.request(
            "GET", "/v1/activity", query={"usage": "false"}, timeouts=VIEW_TIMEOUTS
        )
        with _INSTANCES_LOCK:
            _INSTANCES[conn.name] = (now, data)
        return data

    @staticmethod
    def _instances(overview: Any, scope: Scope) -> list[str]:
        """The instances of one proxy that hold activity data of the scope's school."""
        found = []
        for inst in (overview or {}).get("instances") or []:
            if not isinstance(inst, dict):
                continue
            if not (inst.get("enabled") or inst.get("days")):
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
        timeouts: tuple[float, float] = VIEW_TIMEOUTS,
        text: bool = False,
        etags: dict[str, str] | None = None,
        deadline: float = DEADLINE,
    ) -> tuple[list[tuple[Connection, Any]], list[dict[str, Any]], dict[str, Any]]:
        """POST ``body`` to ``path`` of every proxy with matching instances: (answers, failures,
        timing). With ``etags`` (connection -> ETag) a proxy may answer NOT_MODIFIED."""
        started = time.monotonic()

        def call(conn: Connection, client: ControlPlaneClient) -> Any:
            names = self._instances(self._overview(conn, client), scope)
            if not names:
                return None
            return client.request(
                "POST",
                path,
                {**body, "instances": names},
                timeouts=timeouts,
                text=text,
                etag=(etags or {}).get(conn.name),
            )

        results, failed = self._fan_out(call, deadline, scope.school)
        # a control plane without the activity log holds no activity data: not a failure (A8);
        # the management page names old servers
        failed = [f for f in failed if f.get("kind") != "too_old"]
        timing = {
            "total_ms": round((time.monotonic() - started) * 1000),
            "proxies": {c.name: round(ms) for c, _r, ms in results},
        }
        return [(c, r) for c, r, _ms in results if r is not None], failed, timing

    def _users_for(self, scope: Scope, body: dict[str, Any]) -> tuple[list[str] | None, str, Any]:
        """The users list sent to the proxies, a label for the audit, the group (or None).

        A class or project of a school or global administrator lists its teachers only on
        request (``teachers``: true, decision E3); a teacher's scope never holds teachers.
        """
        group = body.get("group")
        if isinstance(group, dict) and group.get("name"):
            g = scope.group(str(group.get("kind") or ""), str(group.get("name")))
            with_teachers = body.get("teachers") is True and scope.role != "teacher"
            members = [m["user"] for m in g.members if with_teachers or m.get("role") != "teacher"]
            return scope.restrict(members), f"{g.kind} {g.name}", g
        if scope.users is None:
            return None, f"school {scope.school}" if scope.school else "all schools", None
        return sorted(scope.users), f"all visible users ({scope.school})", None

    def _empty(self, scope: Scope, what: str, label: str, **extra: Any) -> dict[str, Any]:
        self._log(scope, what, label, "empty scope, no proxy asked")
        return {"unreachable": [], "timing": {"total_ms": 0, "proxies": {}}, **extra}

    def _labels(self) -> dict[str, Any]:
        """Category labels, background categories and lesson hours from the cached overviews."""
        labels: dict[str, str] = {}
        background: set[str] = set()
        lesson: list[str] | None = None
        timezone: str | None = None
        with _INSTANCES_LOCK:
            cached = [v for _t, v in _INSTANCES.values()]
        for overview in cached:
            labels.update((overview or {}).get("category_labels") or {})
            background |= set((overview or {}).get("background_categories") or [])
            lesson = lesson or (overview or {}).get("lesson_hours")
            timezone = timezone or (overview or {}).get("timezone")
        return {
            "category_labels": labels,
            "background_categories": sorted(background),
            "lesson_hours": lesson or ["07:45", "16:00"],
            "timezone": timezone,
        }

    # ------------------------------------------------------------------ scope
    def handle_scope(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """What the person may look at: role, school and the classes and projects (counts only;
        members per group on request). Asks the proxies only for their (cached) overview."""
        started = time.monotonic()
        school = _school(query.get("school"))
        scope = self._scope(identity, school)
        results, failed = self._fan_out(self._overview, school=scope.school)
        failed = [f for f in failed if f.get("kind") != "too_old"]
        schools = sorted(
            {
                str(i.get("school"))
                for _c, r, _ms in results
                for i in (r or {}).get("instances") or []
                if isinstance(i, dict) and i.get("school")
            }
        )
        oldest = sorted(
            str(i.get("oldest"))
            for _c, r, _ms in results
            for i in (r or {}).get("instances") or []
            if isinstance(i, dict)
            and i.get("oldest")
            and (scope.school is None or i.get("school") == scope.school)
        )
        return {
            "user": scope.user,
            "role": scope.role,
            "school": scope.school,
            "oldest": oldest[0] if oldest else None,
            "schools": schools if scope.is_global else [],
            "can_export": scope.can_export,
            "is_global": scope.is_global,
            "groups": [
                {
                    **g.brief(),
                    "students": sum(1 for m in g.members if m.get("role") != "teacher"),
                }
                for g in scope.groups
            ],
            **self._labels(),
            "unreachable": failed,
            "timing": {"total_ms": round((time.monotonic() - started) * 1000)},
        }

    def handle_members(
        self,
        identity: str,
        query: dict[str, Any],
        body: dict[str, Any],
        kind: str = "",
        name: str = "",
    ) -> Any:
        """The visible members of one class or project (teachers only for administrators and
        only with ``teachers=1``). From the AD only: no proxy, no activity data."""
        query = query
        scope = self._scope(identity, _school(query.get("school")))
        g = scope.group(kind, name)
        with_teachers = str(query.get("teachers") or "") == "1" and scope.role != "teacher"
        members = [m for m in g.members if with_teachers or m.get("role") != "teacher"]
        return {
            "kind": g.kind,
            "name": g.name,
            "members": members,
            "teachers_hidden": sum(1 for m in g.members if m.get("role") == "teacher")
            if not with_teachers
            else 0,
        }

    def handle_people(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """Up to 10 people of the scope whose login or name contains ``q`` (at least 2
        characters). From the AD only: no proxy, no activity data, no audit needed."""
        query = query
        q = str(query.get("q") or "").strip().lower()
        if len(q) < 2 or len(q) > 64:
            return {"people": []}
        scope = self._scope(identity, _school(query.get("school")))
        found = []
        for user, display in sorted(scope.names.items(), key=lambda kv: kv[1].lower()):
            if q in user or q in display.lower():
                found.append(
                    {"user": user, "display": display, "classes": scope.classes_of.get(user, [])}
                )
                if len(found) >= PEOPLE_MAX:
                    break
        return {"people": found}

    # ---------------------------------------------------------------- queries
    def handle_users(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """Per user of a class (or the scope): requests, blocked, last seen, active now; the
        distinct domains only with ``with_domains`` (expensive, off by default)."""
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        since, until = _range(body)
        users, label, _g = self._users_for(scope, body)
        sort = body.get("sort") if body.get("sort") in SORTS else "requests"
        if users == []:
            return self._empty(scope, "users", label, users=[])
        self._log(scope, "users", label)
        results, failed, timing = self._query(
            scope,
            "/v1/activity/users",
            {
                "since": since,
                "until": until,
                "users": users,
                "limit": max(1, min(len(users) if users else 1000, 1000)),
                "sort": sort,
                "with_domains": body.get("with_domains") is True,
                "audit": self._audit_info(scope, label),
            },
        )
        merged: dict[str, dict[str, Any]] = {}
        for _conn, result in results:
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
        return {"users": list(merged.values()), "unreachable": failed, "timing": timing}

    def handle_day(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """One student's day (the student page): minutes and domains, merged over the proxies.

        ``etags`` (connection -> ETag of the browser's last answer): when no proxy has anything
        new the answer is ``{"not_modified": true}``; the proxies audit every one of these.
        """
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        user = _user(body.get("user"))
        scope.check_user(user)
        day = str(body.get("day") or "")
        if len(day) != 10:
            raise ServiceError(422, {"error": "invalid", "field": "day", "message": "day"})
        payload: dict[str, Any] = {
            "user": user,
            "day": day,
            "users": None if scope.users is None else [user],
            "audit": self._audit_info(scope, f"user {user}"),
        }
        for key in ("start", "end", "since_minute"):
            if body.get(key) not in (None, ""):
                payload[key] = _int(body, key)
        etags = body.get("etags") if isinstance(body.get("etags"), dict) else None
        self._log(scope, "day", f"user {user} {day}")
        results, failed, timing = self._query(scope, "/v1/activity/day", payload, etags=etags)
        if etags and results and all(r is NOT_MODIFIED for _c, r in results):
            return {"not_modified": True, "unreachable": failed, "timing": timing}
        if any(r is NOT_MODIFIED for _c, r in results):
            # some proxies have news: everything again, without ETags
            results, failed, timing = self._query(scope, "/v1/activity/day", payload)
        return {
            **merge_days([r for _c, r in results]),
            "user": user,
            "display": scope.names.get(user, user),
            "classes": scope.classes_of.get(user, []),
            "day": day,
            "etags": {c.name: r.get("_etag") for c, r in results if isinstance(r, dict)},
            "unreachable": failed,
            "timing": timing,
        }

    def handle_timeline(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """One user's activity per hour (heat map) or per minute, optionally of one domain."""
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        since, until = _range(body)
        user = _user(body.get("user"))
        scope.check_user(user)
        resolution = "minute" if body.get("resolution") == "minute" else "hour"
        domain = str(body.get("domain") or "").strip().lower() or None
        if domain is not None and (len(domain) > 253 or any(c.isspace() for c in domain)):
            raise ServiceError(422, {"error": "invalid", "field": "domain", "message": "domain"})
        label = f"user {user}" + (f" domain {domain}" if domain else "")
        self._log(scope, f"timeline {resolution}", label)
        payload = {
            "since": since,
            "until": until,
            "user": user,
            "users": None if scope.users is None else [user],
            "resolution": resolution,
            "limit": 5000 if resolution == "minute" else 1000,
            "domain": domain,
            "audit": self._audit_info(scope, label),
        }
        etags = body.get("etags") if isinstance(body.get("etags"), dict) else None
        results, failed, timing = self._query(scope, "/v1/activity/timeline", payload, etags=etags)
        if etags and results and all(r is NOT_MODIFIED for _c, r in results):
            return {"not_modified": True, "unreachable": failed, "timing": timing}
        if any(r is NOT_MODIFIED for _c, r in results):
            results, failed, timing = self._query(scope, "/v1/activity/timeline", payload)
        rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        for _conn, result in results:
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
            "etags": {c.name: r.get("_etag") for c, r in results if isinstance(r, dict)},
            "unreachable": failed,
            "timing": timing,
        }

    def handle_domains(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """Top domains of a group or of one user (background services hidden on request)."""
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        since, until = _range(body)
        if body.get("user"):
            user = _user(body.get("user"))
            scope.check_user(user)
            users: list[str] | None = [user]
            label = f"user {user}"
        else:
            users, label, _g = self._users_for(scope, body)
        if users == []:
            return self._empty(scope, "domains", label, domains=[])
        self._log(scope, "domains", label)
        results, failed, timing = self._query(
            scope,
            "/v1/activity/domains",
            {
                "since": since,
                "until": until,
                "users": users,
                "limit": 50,
                "hide_background": body.get("hide_background") is True,
                "audit": self._audit_info(scope, label),
            },
        )
        merged: dict[str, dict[str, Any]] = {}
        for _conn, result in results:
            for row in result.get("domains") or []:
                cur = merged.get(row["domain"])
                if cur is None:
                    merged[row["domain"]] = dict(row)
                    continue
                for k in ("requests", "bytes", "blocked", "users"):
                    cur[k] = int(cur.get(k) or 0) + int(row.get(k) or 0)
                cur["category"] = cur.get("category") or row.get("category")
        ordered = sorted(merged.values(), key=lambda r: (-int(r["requests"]), r["domain"]))
        return {"domains": ordered[:50], "unreachable": failed, "timing": timing}

    def handle_blocked(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """Blocked attempts of a group per domain: how often, by how many, the category."""
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        since, until = _range(body)
        users, label, _g = self._users_for(scope, body)
        if users == []:
            return self._empty(scope, "blocked", label, domains=[])
        self._log(scope, "blocked", label)
        results, failed, timing = self._query(
            scope,
            "/v1/activity/blocked",
            {
                "since": since,
                "until": until,
                "users": users,
                "limit": 100,
                "audit": self._audit_info(scope, label),
            },
        )
        merged: dict[str, dict[str, Any]] = {}
        for _conn, result in results:
            for row in result.get("domains") or []:
                cur = merged.get(row["domain"])
                if cur is None:
                    merged[row["domain"]] = dict(row)
                    continue
                cur["blocked"] = int(cur["blocked"]) + int(row["blocked"])
                cur["users"] = int(cur["users"]) + int(row["users"])
                cur["category"] = cur.get("category") or row.get("category")
        ordered = sorted(
            merged.values(), key=lambda r: (-int(r["users"]), -int(r["blocked"]), r["domain"])
        )
        return {"domains": ordered, "unreachable": failed, "timing": timing}

    def handle_search(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """Who of the group (or the scope) was on a domain (or a subdomain of it)."""
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        since, until = _range(body)
        domain = str(body.get("domain") or "").strip().lower()
        if not domain or len(domain) > 253 or any(c.isspace() for c in domain):
            raise ServiceError(422, {"error": "invalid", "field": "domain", "message": "domain"})
        users, label, _g = self._users_for(scope, body)
        if users == []:
            return self._empty(scope, "search", f"{label} domain {domain}", users=[])
        self._log(scope, "search", f"{label} domain {domain}")
        results, failed, timing = self._query(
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
        for _conn, result in results:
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
        return {"domain": domain, "users": ordered, "unreachable": failed, "timing": timing}

    def handle_export(self, identity: str, query: dict[str, Any], body: dict[str, Any]) -> Any:
        """CSV per minute, user and domain: school and global administrators only. Refused as a
        whole when a proxy cannot deliver its part (never a CSV with rows missing)."""
        body = body
        scope = self._scope(identity, _school(body.get("school")))
        if not scope.can_export:
            raise ScopeDenied("export is for school and global administrators")
        since, until = _range(body)
        users, label, _g = self._users_for(scope, body)
        header = "time,user,domain,requests,bytes,blocked,category\n"
        if users == []:
            return {**self._empty(scope, "export", label), "csv": header}
        self._log(scope, "export", label)
        results, failed, timing = self._query(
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
            deadline=LONG[1],
        )
        if failed and all(f.get("kind") == "too_large" for f in failed):
            # the proxies' own size limit: the same answer as the merged CSV being too large
            self._log(scope, "export", label, "refused: too large")
            raise ServiceError(409, {"error": "export_too_large", "message": "", "unreachable": []})
        if failed:
            self._log(scope, "export", label, "refused: a proxy failed")
            raise ServiceError(
                409, {"error": "export_incomplete", "message": "", "unreachable": failed}
            )
        parts = [header]
        truncated = False
        for _conn, text in results:
            body_text = str(text or "")
            truncated = truncated or "# truncated" in body_text or "# stopped" in body_text
            parts.append(body_text[len(header) :] if body_text.startswith(header) else body_text)
        if truncated:
            raise ServiceError(409, {"error": "export_too_large", "message": "", "unreachable": []})
        return {"csv": "".join(parts), "unreachable": [], "timing": timing}

    # ------------------------------------------------------------------ dispatch
    ROUTES: dict[tuple[str, str], str] = {
        ("GET", "scope"): "handle_scope",
        ("GET", "people"): "handle_people",
        ("POST", "query/users"): "handle_users",
        ("POST", "query/day"): "handle_day",
        ("POST", "query/timeline"): "handle_timeline",
        ("POST", "query/domains"): "handle_domains",
        ("POST", "query/blocked"): "handle_blocked",
        ("POST", "query/search"): "handle_search",
        ("POST", "export"): "handle_export",
    }
    MEMBERS = re.compile(
        r"^group/(?P<kind>class|project)/(?P<name>[A-Za-z0-9][\w\-]{0,63})/members$"
    )

    def dispatch(
        self, identity: str, method: str, path: str, query: dict[str, Any], body: dict[str, Any]
    ) -> tuple[int, Any]:
        """One request of the view for ``identity`` (from the bridge): (status, JSON body)."""
        try:
            match = self.MEMBERS.match(path)
            if method == "GET" and match:
                return 200, self.handle_members(identity, query, body, **match.groupdict())
            name = self.ROUTES.get((method, path))
            if name is None:
                return 404, {"error": "not_found", "message": path[:100]}
            return 200, getattr(self, name)(identity, query, body)
        except ServiceError as exc:
            return exc.status, exc.data
        except ScopeDenied as exc:
            self.audit(f"user={identity} refused path={path} reason={exc}")
            return 403, {"error": "scope", "message": str(exc)}
        except DirectoryError as exc:
            return 503, {"error": "directory", "message": str(exc)}
        except ControlPlaneError as exc:
            return exc.http_status(), exc.as_dict()
        except ConnectionFileError as exc:
            return 409, {"error": "config", "message": exc.message}
        except Exception:  # noqa: BLE001 - one German answer; class and traceback to the journal
            logger.exception("request of %s failed: %s %s", identity, method, path[:100])
            return 502, {"error": "bridge", "message": INTERNAL_MESSAGE}


def merge_days(answers: list[dict[str, Any]]) -> dict[str, Any]:
    """The day answers of several proxies as one: minutes and domains added up, totals again."""
    minutes: dict[int, list[int]] = {}
    domains: dict[str, dict[str, Any]] = {}
    other = {"count": 0, "requests": 0}
    for answer in answers:
        for t, n, x, d in answer.get("minutes") or []:
            row = minutes.setdefault(int(t), [0, 0, 0])
            row[0] += int(n)
            row[1] += int(x)
            row[2] = max(row[2], int(d))
        for dom in answer.get("domains") or []:
            cur = domains.get(dom["domain"])
            if cur is None:
                domains[dom["domain"]] = dict(dom)
                continue
            for k in ("minutes", "requests", "blocked"):
                cur[k] = int(cur.get(k) or 0) + int(dom.get(k) or 0)
            cur["category"] = cur.get("category") or dom.get("category")
            cur["first"] = min(int(cur["first"]), int(dom["first"]))
            cur["last"] = max(int(cur["last"]), int(dom["last"]))
        for k in ("count", "requests"):
            other[k] += int((answer.get("other") or {}).get(k) or 0)
    ordered = sorted(domains.values(), key=lambda d: (-int(d["minutes"]), -int(d["requests"])))
    return {
        "minutes": [[t, n, x, d] for t, (n, x, d) in sorted(minutes.items())],
        "domains": ordered,
        "other": other,
        "totals": {
            "active_minutes": len(minutes),
            "requests": sum(r[0] for r in minutes.values()),
            "blocked": sum(r[1] for r in minutes.values()),
            "domains": len(domains) + other["count"],
            "first": min(minutes) if minutes else None,
            "last": max(minutes) if minutes else None,
        },
        "cursor": max(minutes) // 60 if minutes else None,
    }

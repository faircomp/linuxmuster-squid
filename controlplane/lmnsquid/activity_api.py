# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""REST endpoints of the activity log (ADR-023), registered by :func:`lmnsquid.api.create_app`.

Settings per instance (``GET``/``PUT /v1/instances/{name}/activity``, ``DELETE …/activity/data``)
and the queries (``POST /v1/activity/{users,timeline,domains,search,export}``). Every query
carries ``audit`` (who asks, in which role, for what): it is written to the audit log before
anything is read, and a query whose audit line cannot be written is refused (503). The users a
query may see are the ``users`` list the caller sends (the WebUI computes it per person from
the AD); the proxy restricts every SQL statement to that list. Omitted = everyone, which only
the token holder (global administrator, CLI) can ask for.
"""

from __future__ import annotations

import datetime
import hashlib
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from . import activity, activity_audit
from .activity import ActivityError
from .activity_query import MAX_USERS, SLOW_SECONDS, Categorizer, Query, Source
from .config import Settings
from .models import ACTIVITY_RETENTION_MAX, Instance
from .store import Store

audit = logging.getLogger("lmnsquid.audit")

_TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f]*$")
_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,62}$")


def _printable(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    if len(value) > limit or not _TEXT_RE.match(value):
        raise ValueError(f"at most {limit} printable characters")
    return value


class AuditInfo(BaseModel):
    """Who asks: the WebUI sends the person, their role and what they selected (class …)."""

    actor: str = Field(min_length=1)
    role: str | None = None
    scope: str | None = None

    @field_validator("actor")
    @classmethod
    def _v_actor(cls, v: str) -> str:
        return _printable(v, 128) or ""

    @field_validator("role")
    @classmethod
    def _v_role(cls, v: str | None) -> str | None:
        return _printable(v, 64)

    @field_validator("scope")
    @classmethod
    def _v_scope(cls, v: str | None) -> str | None:
        return _printable(v, 256)


class Scoped(BaseModel):
    """What every query names: the instances, the users it may see, who asks."""

    instances: list[str] | None = None
    users: list[str] | None = Field(default=None, max_length=MAX_USERS)
    audit: AuditInfo

    @field_validator("instances")
    @classmethod
    def _v_instances(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            for name in v:
                if not _NAME_RE.match(name):
                    raise ValueError(f"invalid instance name {name!r}")
        return v

    @field_validator("users")
    @classmethod
    def _v_users(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            for name in v:
                if not _USER_RE.match(name):
                    raise ValueError(f"invalid user name {name[:70]!r}")
        return v


class QueryBase(Scoped):
    since: int
    until: int


class UsersQuery(QueryBase):
    limit: int = 100
    offset: int = Field(default=0, ge=0)
    sort: Literal["requests", "blocked", "last", "name", "bytes"] = "requests"
    with_domains: bool = True


class TimelineQuery(QueryBase):
    user: str
    resolution: Literal["hour", "minute"] = "hour"
    limit: int = 1000
    offset: int = Field(default=0, ge=0)
    # minute resolution: only this domain (the drill-down of the student page)
    domain: str | None = Field(default=None, max_length=253)

    @field_validator("user")
    @classmethod
    def _v_user(cls, v: str) -> str:
        if not _USER_RE.match(v):
            raise ValueError("invalid user name")
        return v


class DomainsQuery(QueryBase):
    limit: int = 50
    hide_background: bool = False


class BlockedQuery(QueryBase):
    limit: int = 100


class DayQuery(Scoped):
    """Body of ``POST /v1/activity/day``: one user's day (the student page)."""

    user: str
    day: datetime.date
    start: int | None = None
    end: int | None = None
    since_minute: int | None = Field(default=None, ge=0)
    domain_limit: int = 100

    @field_validator("user")
    @classmethod
    def _v_user(cls, v: str) -> str:
        if not _USER_RE.match(v):
            raise ValueError("invalid user name")
        return v


class SearchQuery(QueryBase):
    domain: str = Field(min_length=1, max_length=253)
    limit: int = 200


class ActivitySettings(BaseModel):
    """Body of ``PUT /v1/instances/{name}/activity``."""

    enabled: bool
    retention_days: int | None = None
    # Switching on needs the confirmed privacy notice: the person who confirmed it.
    ack_by: str | None = None
    # Switching off: delete the data at once (else it expires with the retention).
    delete_data: bool = False
    actor: str = "api"

    @field_validator("retention_days")
    @classmethod
    def _v_retention(cls, v: int | None) -> int | None:
        if v is not None and not 1 <= v <= ACTIVITY_RETENTION_MAX:
            raise ValueError(f"retention_days must be between 1 and {ACTIVITY_RETENTION_MAX}")
        return v

    @field_validator("ack_by")
    @classmethod
    def _v_ack(cls, v: str | None) -> str | None:
        return _printable(v, 128)

    @field_validator("actor")
    @classmethod
    def _v_actor(cls, v: str) -> str:
        return _printable(v, 128) or "api"


# How long switching the log waits for a collector run to finish (seconds).
COLLECT_LOCK_WAIT = 120.0


def register(
    app: FastAPI,
    settings: Settings,
    store: Store,
    auth: list[Any],
    require: Callable[[str], Instance],
    ensure: Callable[[Instance], dict[str, Any]],
    container_status: Callable[[str], dict[str, Any]],
    is_current: Callable[[Instance], bool],
    categorizer: Categorizer | None = None,
) -> None:
    """``ensure`` makes the container match a definition (health-gated, the previous container
    stays when it fails); ``is_current`` says whether the running container already does."""
    zone = ZoneInfo(settings.filter_timezone)
    audit_path = activity_audit.audit_dir(settings.activity_dir)

    def _fail(code: str, message: str, http: int = status.HTTP_422_UNPROCESSABLE_ENTITY) -> None:
        raise HTTPException(status_code=http, detail={"code": code, "message": message})

    def _settings_view(inst: Instance) -> dict[str, Any]:
        return {
            "name": inst.name,
            "school": inst.school,
            "role": inst.role,
            "enabled": inst.activity_log_enabled,
            "retention_days": inst.activity_retention_days,
            "ack_by": inst.activity_ack_by,
            "ack_at": inst.activity_ack_at,
            "usage": activity.usage(settings.activity_dir, settings.activity_spool_dir, inst.name),
        }

    def _audit(entry: dict[str, Any]) -> None:
        try:
            activity_audit.record(audit_path, zone, entry)
        except OSError as exc:
            audit.error("activity audit log not writable: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="the activity audit log cannot be written; no data is read",
            ) from exc

    def _sources(names: list[str] | None) -> list[Source]:
        known = {inst.name: inst for inst in store.list()}
        if names is None:
            chosen = list(known.values())
        else:
            missing = [n for n in names if n not in known]
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"instance(s) not found: {', '.join(missing)}",
                )
            chosen = [known[n] for n in names]
        return [Source(i.name, i.activity_retention_days) for i in chosen]

    def _query_audit(kind: str, body: QueryBase, sources: list[Source], **extra: Any) -> None:
        users = body.users
        _audit(
            {
                "action": kind,
                "actor": body.audit.actor,
                "role": body.audit.role,
                "scope": body.audit.scope,
                "since": body.since,
                "until": body.until,
                "instances": [s.name for s in sources],
                "users_count": None if users is None else len(users),
                # whose data: the list itself, up to 200 names (a class, a project)
                "users": None if users is None else sorted(users)[:200],
                **extra,
            }
        )

    def _run(
        call: Callable[[], dict[str, Any]], kind: str = "", users: list[str] | None = None
    ) -> dict[str, Any]:
        started = time.monotonic()
        try:
            return call()
        except ActivityError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": exc.code, "message": str(exc)},
            ) from None
        finally:
            took = time.monotonic() - started
            if took > SLOW_SECONDS:
                # the kind and the size, never names
                audit.info(
                    "activity slow query kind=%s users=%s seconds=%.2f",
                    kind,
                    "all" if users is None else len(users),
                    took,
                )

    def _etag(paths: list[Path], body: BaseModel) -> str:
        """Changes when a file the answer comes from or the question changes."""
        parts = [body.model_dump_json(exclude={"audit"})]
        for path in sorted(paths):
            for suffix in ("", "-wal"):
                try:
                    st = os.stat(f"{path}{suffix}")
                except FileNotFoundError:
                    continue
                if suffix and st.st_size == 0:
                    continue  # an empty WAL appears with the first reader: no change
                parts.append(f"{path}{suffix}:{st.st_mtime_ns}:{st.st_size}")
        return '"' + hashlib.sha1("|".join(parts).encode()).hexdigest() + '"'

    def _maybe_304(request: Request, etag: str) -> Response | None:
        """After the audit line: an unchanged answer is 304 (the WebUI keeps the last one)."""
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
        return None

    def _lesson_hours() -> list[str]:
        return settings.activity_lesson_hours.split("-", 1)

    # ------------------------------------------------------------- settings
    @app.get("/v1/activity", dependencies=auth)
    def activity_overview(usage: bool = True) -> dict[str, Any]:
        """Settings of every instance; ``usage=false`` is the light form the WebUI asks before
        each view (no stat of every day file): the oldest day per instance, the lesson hours and
        the category labels."""
        if usage:
            instances = [_settings_view(inst) for inst in store.list()]
        else:
            instances = []
            for inst in store.list():
                files = activity.day_files(activity.data_dir(settings.activity_dir, inst.name))
                instances.append(
                    {
                        "name": inst.name,
                        "school": inst.school,
                        "role": inst.role,
                        "enabled": inst.activity_log_enabled,
                        "retention_days": inst.activity_retention_days,
                        "oldest": files[0][0].isoformat() if files else None,
                        "days": len(files),
                    }
                )
        labels, background, _order = categorizer.meta() if categorizer else ({}, [], [])
        return {
            "timezone": settings.filter_timezone,
            "audit_retention_days": settings.activity_audit_retention_days,
            "lesson_hours": _lesson_hours(),
            "category_labels": labels,
            "background_categories": background,
            "instances": instances,
        }

    @app.get("/v1/instances/{name}/activity", dependencies=auth)
    def get_activity(name: str) -> dict[str, Any]:
        inst = require(name)
        view = _settings_view(inst)
        try:
            state = container_status(name)
            view["image_capable"] = state.get("activity_capable") if state.get("exists") else None
        except Exception:  # noqa: BLE001 - the settings stay readable without Docker
            view["image_capable"] = None
        return view

    def _audit_settings(
        body: ActivitySettings, name: str, merged: Instance, switching_on: bool, result: str
    ) -> None:
        _audit(
            {
                "action": "settings",
                "actor": body.actor,
                "instance": name,
                "enabled": merged.activity_log_enabled,
                "retention_days": merged.activity_retention_days,
                "ack_by": body.ack_by if switching_on else None,
                "delete_data": bool(body.delete_data and not body.enabled),
                "result": result[:300],
            }
        )

    @app.put("/v1/instances/{name}/activity", dependencies=auth)
    def put_activity(name: str, body: ActivitySettings) -> dict[str, Any]:
        inst = require(name)
        updates: dict[str, Any] = {}
        switching_on = body.enabled and not inst.activity_log_enabled
        if switching_on:
            if not body.ack_by:
                _fail(
                    "ack_missing",
                    "switching the activity log on needs the confirmed privacy notice "
                    "(ack_by: who confirmed it)",
                )
            updates["activity_ack_by"] = body.ack_by
            updates["activity_ack_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(
                timespec="seconds"
            )
        updates["activity_log_enabled"] = body.enabled
        if body.retention_days is not None:
            updates["activity_retention_days"] = body.retention_days
        merged = Instance.model_validate(
            {**inst.model_dump(exclude={"name", "container_name"}), **updates}
        )
        toggled = merged.activity_log_enabled != inst.activity_log_enabled
        result: dict[str, Any] | None = None
        # No collector run while the log is switched: the container needs the spool for ~10 s
        # before the definition says "on", and a run in between took the definition's "off"
        # and removed the fresh spool (cold recheck N2). A run that is busy is waited for.
        lock = activity.hold_collect_lock(settings.activity_dir, COLLECT_LOCK_WAIT)
        if lock is None:
            _fail(
                "busy",
                "the activity collector is working through a backlog; try again in a minute",
                status.HTTP_409_CONFLICT,
            )
        try:
            return _switch(name, body, inst, merged, switching_on, toggled, result)
        finally:
            lock.release()  # type: ignore[union-attr]

    def _switch(
        name: str,
        body: ActivitySettings,
        inst: Instance,
        merged: Instance,
        switching_on: bool,
        toggled: bool,
        result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        try:
            # The definition is written only after the container matches it: a failure leaves
            # the instance as it was (lab 2026-11-25: the definition said "on", the container
            # had no spool, and switching on again did nothing). Switching on again while the
            # container lacks the log (an earlier failure, a manual change) applies it.
            if toggled or (merged.activity_log_enabled and not is_current(merged)):
                if merged.activity_log_enabled:
                    activity.ensure_spool(settings.activity_spool_dir, name)
                result = ensure(merged)
            store.put(merged)
        except HTTPException as exc:
            _audit_settings(body, name, merged, switching_on, f"failed: {exc.detail}")
            _fail("apply_failed", f"activity log not changed: {exc.detail}", exc.status_code)
        except Exception as exc:  # noqa: BLE001 - reported legibly, nothing half done
            _audit_settings(body, name, merged, switching_on, f"failed: {exc}")
            _fail(
                "apply_failed",
                f"activity log not changed: {type(exc).__name__}: {exc}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        _audit_settings(body, name, merged, switching_on, "ok")
        deleted = None
        if body.delete_data and not merged.activity_log_enabled:
            deleted = activity.delete_data(settings.activity_dir, settings.activity_spool_dir, name)
        else:
            activity.apply_retention(
                settings.activity_dir, name, merged.activity_retention_days, zone
            )
        if not merged.activity_log_enabled:
            # nothing waits in it any more (or the collector removes it once it is empty)
            activity.remove_spool_if_empty(settings.activity_spool_dir, name)
        audit.info(
            "activity settings name=%s enabled=%s retention=%d deleted=%s by=%s",
            name,
            merged.activity_log_enabled,
            merged.activity_retention_days,
            deleted,
            body.actor,
        )
        view = _settings_view(merged)
        view["status"] = result
        view["deleted_days"] = deleted
        return view

    @app.delete("/v1/instances/{name}/activity/data", dependencies=auth)
    def delete_activity_data(name: str, actor: str = "api") -> dict[str, Any]:
        require(name)
        try:
            actor = _printable(actor, 128) or "api"
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit({"action": "delete_data", "actor": actor, "instance": name})
        deleted = activity.delete_data(settings.activity_dir, settings.activity_spool_dir, name)
        audit.info("activity data deleted name=%s days=%d by=%s", name, deleted, actor)
        return {"name": name, "deleted_days": deleted}

    # -------------------------------------------------------------- queries
    def _query(sources: list[Source]) -> Query:
        return Query(settings.activity_dir, zone, sources, categorizer=categorizer)

    def _check_in_scope(user: str, users: list[str] | None) -> None:
        if users is not None and user.lower() not in {u.lower() for u in users}:
            _fail("not_in_scope", "user not in scope", status.HTTP_403_FORBIDDEN)

    @app.post("/v1/activity/users", dependencies=auth)
    def query_users(body: UsersQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        _query_audit("users", body, sources)
        return _run(
            lambda: _query(sources).users(
                body.since,
                body.until,
                body.users,
                body.limit,
                body.offset,
                body.sort,
                body.with_domains,
            ),
            "users",
            body.users,
        )

    @app.post("/v1/activity/timeline", dependencies=auth)
    def query_timeline(body: TimelineQuery, request: Request) -> Any:
        sources = _sources(body.instances)
        _check_in_scope(body.user, body.users)
        extra: dict[str, Any] = {"user": body.user, "resolution": body.resolution}
        if body.domain:
            extra["domain"] = body.domain
        _query_audit("timeline", body, sources, **extra)
        query = _query(sources)
        etag = _etag([p for _d, p, _w in query.files(body.since, body.until)], body)
        not_modified = _maybe_304(request, etag)
        if not_modified is not None:
            return not_modified
        data = _run(
            lambda: query.timeline(
                body.user,
                body.since,
                body.until,
                body.resolution,
                body.limit,
                body.offset,
                body.domain,
            ),
            "timeline",
            body.users,
        )
        return JSONResponse(data, headers={"ETag": etag})

    @app.post("/v1/activity/day", dependencies=auth)
    def query_day(body: DayQuery, request: Request) -> Any:
        sources = _sources(body.instances)
        _check_in_scope(body.user, body.users)
        query = _query(sources)
        day_start, day_end = query._day_bounds(body.day)
        _audit(
            {
                "action": "day",
                "actor": body.audit.actor,
                "role": body.audit.role,
                "scope": body.audit.scope,
                "since": max(day_start, body.start or day_start),
                "until": min(day_end, body.end or day_end),
                "instances": [s.name for s in sources],
                "user": body.user,
                "live": body.since_minute is not None,
            }
        )
        etag = _etag(query.day_files(body.day), body)
        not_modified = _maybe_304(request, etag)
        if not_modified is not None:
            return not_modified
        data = _run(
            lambda: query.day(
                body.user, body.day, body.start, body.end, body.since_minute, body.domain_limit
            ),
            "day",
            [body.user],
        )
        return JSONResponse(data, headers={"ETag": etag})

    @app.post("/v1/activity/domains", dependencies=auth)
    def query_domains(body: DomainsQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        _query_audit("domains", body, sources)
        return _run(
            lambda: _query(sources).domains(
                body.since, body.until, body.users, body.limit, body.hide_background
            ),
            "domains",
            body.users,
        )

    @app.post("/v1/activity/blocked", dependencies=auth)
    def query_blocked(body: BlockedQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        _query_audit("blocked", body, sources)
        return _run(
            lambda: _query(sources).blocked(body.since, body.until, body.users, body.limit),
            "blocked",
            body.users,
        )

    @app.post("/v1/activity/search", dependencies=auth)
    def query_search(body: SearchQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        _query_audit("search", body, sources, domain=body.domain)
        return _run(
            lambda: _query(sources).search(
                body.domain, body.since, body.until, body.users, body.limit
            ),
            "search",
            body.users,
        )

    @app.post("/v1/activity/export", dependencies=auth)
    def query_export(body: QueryBase) -> StreamingResponse:
        sources = _sources(body.instances)
        try:
            lines = _query(sources).export(body.since, body.until, body.users)
        except ActivityError as exc:
            raise HTTPException(
                status_code=422, detail={"code": exc.code, "message": str(exc)}
            ) from exc
        _query_audit("export", body, sources)
        return StreamingResponse(lines, media_type="text/csv; charset=utf-8")

    @app.get("/v1/activity/audit", dependencies=auth)
    def read_audit(
        since: int | None = None,
        until: int | None = None,
        actor: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        now = int(time.time())
        until = until if until is not None else now + 1
        since = since if since is not None else until - 7 * 86400
        if until <= since or until - since > 3660 * 86400:
            raise HTTPException(status_code=422, detail="invalid range")
        if not 1 <= limit <= 1000 or offset < 0:
            raise HTTPException(status_code=422, detail="limit 1-1000, offset >= 0")
        if actor is not None and (len(actor) > 128 or not _TEXT_RE.match(actor)):
            raise HTTPException(status_code=422, detail="invalid actor")
        return activity_audit.read(audit_path, zone, since, until, actor, limit, offset)

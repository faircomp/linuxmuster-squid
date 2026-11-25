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
import logging
import re
import time
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from . import activity, activity_audit
from .activity import ActivityError
from .activity_query import MAX_USERS, Query, Source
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


class QueryBase(BaseModel):
    since: int
    until: int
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

    @field_validator("user")
    @classmethod
    def _v_user(cls, v: str) -> str:
        if not _USER_RE.match(v):
            raise ValueError("invalid user name")
        return v


class DomainsQuery(QueryBase):
    limit: int = 50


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


def register(
    app: FastAPI,
    settings: Settings,
    store: Store,
    auth: list[Any],
    require: Callable[[str], Instance],
    apply: Callable[[Instance], dict[str, Any]],
    container_status: Callable[[str], dict[str, Any]],
) -> None:
    zone = ZoneInfo(settings.filter_timezone)
    audit_path = activity_audit.audit_dir(settings.activity_dir)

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

    def _run(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return call()
        except ActivityError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    # ------------------------------------------------------------- settings
    @app.get("/v1/activity", dependencies=auth)
    def activity_overview() -> dict[str, Any]:
        return {
            "timezone": settings.filter_timezone,
            "audit_retention_days": settings.activity_audit_retention_days,
            "instances": [_settings_view(inst) for inst in store.list()],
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

    @app.put("/v1/instances/{name}/activity", dependencies=auth)
    def put_activity(name: str, body: ActivitySettings) -> dict[str, Any]:
        inst = require(name)
        updates: dict[str, Any] = {}
        switching_on = body.enabled and not inst.activity_log_enabled
        if switching_on:
            if not body.ack_by:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="switching the activity log on needs the confirmed privacy notice "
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
        _audit(
            {
                "action": "settings",
                "actor": body.actor,
                "instance": name,
                "enabled": merged.activity_log_enabled,
                "retention_days": merged.activity_retention_days,
                "ack_by": body.ack_by if switching_on else None,
                "delete_data": bool(body.delete_data and not body.enabled),
            }
        )
        if merged.activity_log_enabled != inst.activity_log_enabled:
            # the container gets (or loses) the spool and the receiver: replaced, health-gated
            result: dict[str, Any] | None = apply(merged)
        else:
            store.put(merged)
            result = None
        deleted = None
        if body.delete_data and not merged.activity_log_enabled:
            deleted = activity.delete_data(settings.activity_dir, settings.activity_spool_dir, name)
        else:
            activity.apply_retention(
                settings.activity_dir, name, merged.activity_retention_days, zone
            )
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
        return Query(settings.activity_dir, zone, sources)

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
            )
        )

    @app.post("/v1/activity/timeline", dependencies=auth)
    def query_timeline(body: TimelineQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        if body.users is not None and body.user.lower() not in {u.lower() for u in body.users}:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="user not in scope")
        _query_audit("timeline", body, sources, user=body.user, resolution=body.resolution)
        return _run(
            lambda: _query(sources).timeline(
                body.user, body.since, body.until, body.resolution, body.limit, body.offset
            )
        )

    @app.post("/v1/activity/domains", dependencies=auth)
    def query_domains(body: DomainsQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        _query_audit("domains", body, sources)
        return _run(lambda: _query(sources).domains(body.since, body.until, body.users, body.limit))

    @app.post("/v1/activity/search", dependencies=auth)
    def query_search(body: SearchQuery) -> dict[str, Any]:
        sources = _sources(body.instances)
        _query_audit("search", body, sources, domain=body.domain)
        return _run(
            lambda: _query(sources).search(
                body.domain, body.since, body.until, body.users, body.limit
            )
        )

    @app.post("/v1/activity/export", dependencies=auth)
    def query_export(body: QueryBase) -> StreamingResponse:
        sources = _sources(body.instances)
        try:
            lines = _query(sources).export(body.since, body.until, body.users)
        except ActivityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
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

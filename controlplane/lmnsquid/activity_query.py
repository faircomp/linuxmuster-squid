# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Queries over the activity log's day files (ADR-023), with hard limits.

Every query names a time range (``since`` <= t < ``until``, epoch seconds), optionally a list of
users it is restricted to (the WebUI passes the users the asking person may see: that list is
the scope, the proxy filters on it in SQL) and the instances to read. Only day files within an
instance's retention are read, also before the collector deleted older ones.

Limits: ranges, page sizes, the user list and a time budget per query (an SQLite progress
handler); a query over the budget fails with a readable message instead of running on.
"""

from __future__ import annotations

import csv
import datetime
import io
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from . import activity
from . import filterdecision as fd
from .activity import ActivityError

logger = logging.getLogger("lmnsquid.activity")

DAY = 86400
MAX_RANGE_DAYS = 366
MAX_MINUTE_RANGE = 2 * DAY
MAX_EXPORT_DAYS = 31
MAX_EXPORT_ROWS = 1_000_000
MAX_USERS = 10_000
MAX_LIMIT = 1000
MAX_DOMAIN_LIMIT = 500
MAX_TIMELINE_ROWS = 5000
MAX_SEARCH_CANDIDATES = 5000
TIME_BUDGET = 20.0
ACTIVE_SECONDS = 300
MAX_DAY_DOMAINS = 200
SLOW_SECONDS = 1.0
# catalog groups whose domains are background services (ads, trackers, telemetry), not pages a
# student opened: hidden in the views on request
BACKGROUND_GROUPS = ("ads", "telemetry")


class Categorizer:
    """Category ids of domains (also of allowed ones) from the host's catalog and own lists,
    their German labels, and which of them are background services.

    The catalog file is opened once and again only when ``current.sqlite`` changes; the labels
    come from the catalog description (``sources.yml``) and the admin's own categories, read again
    after 60 s. Nothing of it is activity data.
    """

    def __init__(self, catalog_dir: str, config: Callable[[], Any] | None = None) -> None:
        self.catalog_dir = catalog_dir
        self.config = config
        self.lock = threading.Lock()
        self._catalog: fd.Catalog | None = None
        self._stamp: tuple[int, int] | None = None
        self._custom: tuple[float, dict[str, frozenset[str]], dict[str, str]] | None = None
        self._meta: tuple[float, dict[str, str], list[str], list[str]] | None = None

    def _current(self) -> fd.Catalog | None:
        path = os.path.join(self.catalog_dir, "current.sqlite")
        try:
            st = os.stat(path)
        except OSError:
            return None
        stamp = (st.st_ino, st.st_mtime_ns)
        if stamp != self._stamp:
            if self._catalog is not None:
                self._catalog.close()
            try:
                self._catalog = fd.Catalog(path)
            except Exception:  # noqa: BLE001 - an unusable catalog: no categories, no error
                self._catalog = None
            self._stamp = stamp
        return self._catalog

    def _own(self) -> tuple[dict[str, frozenset[str]], dict[str, str]]:
        now = time.monotonic()
        if self._custom is None or now - self._custom[0] > 60:
            lists, labels = fd.read_custom(os.path.join(self.catalog_dir, "custom"))
            self._custom = (now, lists, labels)
        return self._custom[1], self._custom[2]

    def meta(self) -> tuple[dict[str, str], list[str], list[str]]:
        """(labels {id: label}, background ids, the order of the categories)."""
        now = time.monotonic()
        with self.lock:
            if self._meta is None or now - self._meta[0] > 60:
                labels: dict[str, str] = {}
                background: list[str] = []
                order: list[str] = []
                try:
                    config = self.config() if self.config else None
                except Exception:  # noqa: BLE001 - labels are a convenience
                    config = None
                for cat in getattr(config, "categories", None) or []:
                    labels[str(cat["id"])] = str(cat.get("label") or cat["id"])
                    order.append(str(cat["id"]))
                    if cat.get("group") in BACKGROUND_GROUPS:
                        background.append(str(cat["id"]))
                _lists, own_labels = self._own()
                labels.update(own_labels)
                order += sorted(own_labels)
                self._meta = (now, labels, background, order)
            return self._meta[1], self._meta[2], self._meta[3]

    def lookup(self, hosts: list[str]) -> dict[str, list[str]]:
        """Category ids of each host (catalog and own lists), in the order of the categories."""
        _labels, background, order = self.meta()
        rank = {cid: i for i, cid in enumerate(order)}
        out: dict[str, list[str]] = {}
        with self.lock:
            catalog = self._current()
            own, _own_labels = self._own()
            for host in hosts:
                found: set[str] = set()
                parts = fd.suffixes(host)
                if catalog is not None:
                    try:
                        fmask, _hits = catalog.lookup(host, parts)
                    except sqlite3.Error:
                        fmask = 0
                    for bit, (_src, cid) in catalog.feeds.items():
                        if fmask & (1 << bit):
                            found.add(cid)
                for cid, names in own.items():
                    if fd.listed(host, names, parts):
                        found.add(cid)
                if found:
                    # pages first, background services last
                    out[host] = sorted(
                        found, key=lambda c: (c in background, rank.get(c, len(rank)), c)
                    )
        return out


@dataclass
class Source:
    """One instance to read: its name and retention."""

    name: str
    retention_days: int


class Budget:
    def __init__(self, seconds: float = TIME_BUDGET) -> None:
        self.deadline = time.monotonic() + seconds

    def expired(self) -> bool:
        return time.monotonic() > self.deadline

    def handler(self) -> Callable[[], int]:
        return lambda: 1 if self.expired() else 0

    def check(self) -> None:
        if self.expired():
            raise ActivityError(
                "query too large: choose a shorter range or fewer users", "query_too_large"
            )


def check_range(since: int, until: int, max_seconds: int = MAX_RANGE_DAYS * DAY) -> None:
    if since < 0 or until <= since:
        raise ActivityError("until must be after since")
    if until - since > max_seconds:
        raise ActivityError(
            f"range too long (at most {max_seconds // DAY or 1} days)", "range_too_long"
        )


def check_users(users: list[str] | None) -> list[str] | None:
    if users is None:
        return None
    if len(users) > MAX_USERS:
        raise ActivityError(f"too many users (at most {MAX_USERS})", "too_many_users")
    cleaned = sorted({u.strip().lower() for u in users if isinstance(u, str) and u.strip()})
    return cleaned


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Query:
    def __init__(
        self,
        data_root: str,
        zone: ZoneInfo,
        sources: list[Source],
        now: float | None = None,
        budget: Budget | None = None,
        categorizer: Categorizer | None = None,
    ) -> None:
        self.data_root = data_root
        self.zone = zone
        self.categorizer = categorizer
        self.sources = sources
        self.now = time.time() if now is None else now
        self.budget = budget or Budget()

    # -- files --------------------------------------------------------------------------------

    def _day_bounds(self, day: datetime.date) -> tuple[int, int]:
        start = datetime.datetime.combine(day, datetime.time(), self.zone)
        end = datetime.datetime.combine(
            day + datetime.timedelta(days=1), datetime.time(), self.zone
        )
        return int(start.timestamp()), int(end.timestamp())

    def files(self, since: int, until: int) -> list[tuple[datetime.date, Path, bool]]:
        """(day, path, whole day in range) of every day file the range touches, oldest first.

        A day counts as whole when the range covers it, or covers it from its start up to now
        (there is no data after now).
        """
        first = datetime.datetime.fromtimestamp(since, self.zone).date()
        last = datetime.datetime.fromtimestamp(until - 1, self.zone).date()
        today = activity.today_in(self.zone, self.now)
        out: list[tuple[datetime.date, Path, bool]] = []
        for source in self.sources:
            keep_from = activity.oldest_kept(today, source.retention_days)
            for day, path in activity.day_files(activity.data_dir(self.data_root, source.name)):
                if day < first or day > last or day < keep_from:
                    continue
                start, end = self._day_bounds(day)
                whole = since <= start and (until >= end or until >= self.now)
                out.append((day, path, whole))
        out.sort(key=lambda item: item[0])
        return out

    def _categories(self, hosts: list[str]) -> tuple[dict[str, list[str]], set[str]]:
        if self.categorizer is None or not hosts:
            return {}, set()
        _labels, background, _order = self.categorizer.meta()
        return self.categorizer.lookup(hosts), set(background)

    def day_files(self, day: datetime.date) -> list[Path]:
        """The files of one local day (one per instance), within each instance's retention."""
        today = activity.today_in(self.zone, self.now)
        out = []
        for source in self.sources:
            if day < activity.oldest_kept(today, source.retention_days) or day > today:
                continue
            path = activity.data_dir(self.data_root, source.name) / activity.day_name(day)
            if path.is_file():
                out.append(path)
        return out

    def _open(self, path: Path) -> sqlite3.Connection:
        db = activity.connect_day(path, create=False)
        db.set_progress_handler(self.budget.handler(), 20_000)
        return db

    def _run(self, path: Path, work: Callable[[sqlite3.Connection], None]) -> None:
        self.budget.check()
        try:
            db = self._open(path)
        except sqlite3.Error:
            return  # deleted by the retention meanwhile, or not readable: no data from it
        try:
            work(db)
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise ActivityError(
                    "query too large: choose a shorter range or fewer users", "query_too_large"
                ) from None
            raise
        finally:
            db.close()

    @staticmethod
    def _user_filter(users: list[str] | None, column: str = "u") -> tuple[str, list[Any]]:
        if users is None:
            return "", []
        return (
            f" AND {column} IN (SELECT id FROM users WHERE name IN "
            "(SELECT value FROM json_each(?)))",
            [json.dumps(users)],
        )

    # -- queries ------------------------------------------------------------------------------

    def users(
        self,
        since: int,
        until: int,
        users: list[str] | None,
        limit: int = 100,
        offset: int = 0,
        sort: str = "requests",
        with_domains: bool = True,
    ) -> dict[str, Any]:
        """Per user: requests, bytes, blocked, distinct domains, last seen, active now."""
        check_range(since, until)
        users = check_users(users)
        limit = max(1, min(limit, MAX_LIMIT))
        if users == []:
            return {"total": 0, "users": []}
        hs, he = since // 3600, (until - 1) // 3600
        ms, me = since // 60, (until - 1) // 60
        acc: dict[str, list[int]] = {}
        domains: dict[str, set[str]] = {}
        where, args = self._user_filter(users, "uh.u")

        for _day, path, whole in self.files(since, until):

            def work(db: sqlite3.Connection, whole: bool = whole) -> None:
                for name, n, b, x, last in db.execute(
                    "SELECT us.name, sum(uh.n), sum(uh.b), sum(uh.x), max(uh.last) FROM uh "
                    "JOIN users us ON us.id = uh.u WHERE uh.hr BETWEEN ? AND ?"
                    + where
                    + " GROUP BY us.name",
                    [hs, he, *args],
                ):
                    row = acc.setdefault(name, [0, 0, 0, 0])
                    row[0] += n
                    row[1] += b
                    row[2] += x
                    row[3] = max(row[3], last)
                if not with_domains:
                    return
                if whole:
                    w2, a2 = self._user_filter(users, "uhd.u")
                    sql = (
                        "SELECT us.name, ho.name FROM uhd JOIN users us ON us.id = uhd.u "
                        "JOIN hosts ho ON ho.id = uhd.h WHERE 1" + w2
                    )
                    params: list[Any] = a2
                else:
                    w2, a2 = self._user_filter(users, "act.u")
                    sql = (
                        "SELECT DISTINCT us.name, ho.name FROM act JOIN users us ON us.id = act.u "
                        "JOIN hosts ho ON ho.id = act.h WHERE act.m BETWEEN ? AND ?" + w2
                    )
                    params = [ms, me, *a2]
                for name, host in db.execute(sql, params):
                    domains.setdefault(name, set()).add(host)

            self._run(path, work)

        keys: dict[str, Callable[[tuple[str, list[int]]], Any]] = {
            "requests": lambda kv: (-kv[1][0], kv[0]),
            "blocked": lambda kv: (-kv[1][2], -kv[1][0], kv[0]),
            "last": lambda kv: (-kv[1][3], kv[0]),
            "name": lambda kv: kv[0],
            "bytes": lambda kv: (-kv[1][1], kv[0]),
        }
        ordered = sorted(acc.items(), key=keys.get(sort, keys["requests"]))
        page = ordered[offset : offset + limit]
        return {
            "total": len(ordered),
            "users": [
                {
                    "user": name,
                    "requests": n,
                    "bytes": b,
                    "blocked": x,
                    "domains": len(domains.get(name, ())) if with_domains else None,
                    "last": last * 60,
                    "active_now": last * 60 >= self.now - ACTIVE_SECONDS,
                }
                for name, (n, b, x, last) in page
            ],
        }

    def timeline(
        self,
        user: str,
        since: int,
        until: int,
        resolution: str = "hour",
        limit: int = 1000,
        offset: int = 0,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """One user's activity: per hour (heat map) or per minute and domain; ``domain`` (minute
        resolution only) keeps the minutes of that one domain (the drill-down)."""
        user = user.strip().lower()
        if not user:
            raise ActivityError("user missing")
        if resolution == "minute":
            check_range(since, until, MAX_MINUTE_RANGE)
            limit = max(1, min(limit, MAX_TIMELINE_ROWS))
            ms, me = since // 60, (until - 1) // 60
            rows: dict[tuple[int, str], list[Any]] = {}
            for _day, path, _whole in self.files(since, until):

                def work_m(db: sqlite3.Connection) -> None:
                    extra, args = "", []
                    if domain:
                        extra = " AND act.h = (SELECT id FROM hosts WHERE name = ?)"
                        args = [domain.strip().lower()]
                    for m, host, n, b, x, c in db.execute(
                        "SELECT act.m, ho.name, act.n, act.b, act.x, act.c FROM act "
                        "JOIN hosts ho ON ho.id = act.h WHERE act.u = "
                        "(SELECT id FROM users WHERE name = ?) AND act.m BETWEEN ? AND ?" + extra,
                        [user, ms, me, *args],
                    ):
                        row = rows.setdefault((m, host), [0, 0, 0, None])
                        row[0] += n
                        row[1] += b
                        row[2] += x
                        row[3] = c or row[3]

                self._run(path, work_m)
            ordered = sorted(rows.items())
            return {
                "user": user,
                "resolution": "minute",
                "total": len(ordered),
                "rows": [
                    {
                        "t": m * 60,
                        "domain": host,
                        "requests": n,
                        "bytes": b,
                        "blocked": x,
                        "category": c,
                    }
                    for (m, host), (n, b, x, c) in ordered[offset : offset + limit]
                ],
            }
        if resolution != "hour":
            raise ActivityError("resolution must be hour or minute")
        check_range(since, until)
        hs, he = since // 3600, (until - 1) // 3600
        hours: dict[int, list[int]] = {}
        for _day, path, _whole in self.files(since, until):

            def work_h(db: sqlite3.Connection) -> None:
                for hr, n, b, x, last in db.execute(
                    "SELECT hr, n, b, x, last FROM uh WHERE u = "
                    "(SELECT id FROM users WHERE name = ?) AND hr BETWEEN ? AND ?",
                    [user, hs, he],
                ):
                    row = hours.setdefault(hr, [0, 0, 0, 0])
                    row[0] += n
                    row[1] += b
                    row[2] += x
                    row[3] = max(row[3], last)

            self._run(path, work_h)
        return {
            "user": user,
            "resolution": "hour",
            "total": len(hours),
            "rows": [
                {"t": hr * 3600, "requests": n, "bytes": b, "blocked": x, "last": last * 60}
                for hr, (n, b, x, last) in sorted(hours.items())
            ],
        }

    def domains(
        self,
        since: int,
        until: int,
        users: list[str] | None,
        limit: int = 50,
        hide_background: bool = False,
    ) -> dict[str, Any]:
        """Top domains of the users (or of everyone): requests, bytes, blocked, users, category
        (of a blocked request), the catalog's categories of the domain and whether it is a
        background service (ads, trackers, telemetry); ``hide_background`` leaves those out."""
        check_range(since, until)
        users = check_users(users)
        limit = max(1, min(limit, MAX_DOMAIN_LIMIT))
        if users == []:
            return {"total": 0, "domains": []}
        ms, me = since // 60, (until - 1) // 60
        acc: dict[str, list[Any]] = {}
        files = self.files(since, until)
        for _day, path, whole in files:

            def work(db: sqlite3.Connection, whole: bool = whole) -> None:
                if whole:
                    w, a = self._user_filter(users, "uhd.u")
                    sql = (
                        "SELECT ho.name, sum(uhd.n), sum(uhd.b), sum(uhd.x), max(uhd.c) FROM uhd "
                        "JOIN hosts ho ON ho.id = uhd.h WHERE 1" + w + " GROUP BY uhd.h"
                    )
                    params: list[Any] = a
                else:
                    w, a = self._user_filter(users, "act.u")
                    sql = (
                        "SELECT ho.name, sum(act.n), sum(act.b), sum(act.x), max(act.c) FROM act "
                        "JOIN hosts ho ON ho.id = act.h WHERE act.m BETWEEN ? AND ?"
                        + w
                        + " GROUP BY act.h"
                    )
                    params = [ms, me, *a]
                for host, n, b, x, c in db.execute(sql, params):
                    row = acc.setdefault(host, [0, 0, 0, None])
                    row[0] += n
                    row[1] += b
                    row[2] += x
                    row[3] = c or row[3]

            self._run(path, work)
        ordered = sorted(acc.items(), key=lambda kv: (-kv[1][0], kv[0]))
        cats, background = self._categories([h for h, _r in ordered[: limit * 4]])
        if hide_background:
            ordered = [
                kv
                for kv in ordered[: limit * 4]
                if not (cats.get(kv[0]) and set(cats[kv[0]]) <= background)
            ]
        ordered = ordered[:limit]
        top = [host for host, _row in ordered]
        who: dict[str, set[str]] = {host: set() for host in top}
        if top:
            for _day, path, whole in files:

                def work_users(db: sqlite3.Connection, whole: bool = whole) -> None:
                    hosts_json = json.dumps(top)
                    if whole:
                        w, a = self._user_filter(users, "uhd.u")
                        sql = (
                            "SELECT DISTINCT ho.name, us.name FROM uhd JOIN hosts ho ON "
                            "ho.id = uhd.h JOIN users us ON us.id = uhd.u WHERE ho.name IN "
                            "(SELECT value FROM json_each(?))" + w
                        )
                        params: list[Any] = [hosts_json, *a]
                    else:
                        w, a = self._user_filter(users, "act.u")
                        sql = (
                            "SELECT DISTINCT ho.name, us.name FROM act JOIN hosts ho ON "
                            "ho.id = act.h JOIN users us ON us.id = act.u WHERE ho.name IN "
                            "(SELECT value FROM json_each(?)) AND act.m BETWEEN ? AND ?" + w
                        )
                        params = [hosts_json, ms, me, *a]
                    for host, name in db.execute(sql, params):
                        who[host].add(name)

                self._run(path, work_users)
        return {
            "total": len(acc),
            "domains": [
                {
                    "domain": host,
                    "requests": n,
                    "bytes": b,
                    "blocked": x,
                    "category": c,
                    "categories": cats.get(host, []),
                    "background": bool(cats.get(host)) and set(cats[host]) <= background,
                    "users": len(who.get(host, ())),
                }
                for host, (n, b, x, c) in ordered
            ],
        }

    def blocked(
        self, since: int, until: int, users: list[str] | None, limit: int = 100
    ) -> dict[str, Any]:
        """Blocked attempts of the users per domain: how often, by how many, the category."""
        check_range(since, until)
        users = check_users(users)
        limit = max(1, min(limit, MAX_DOMAIN_LIMIT))
        if users == []:
            return {"total": 0, "domains": []}
        ms, me = since // 60, (until - 1) // 60
        acc: dict[str, list[Any]] = {}
        for _day, path, whole in self.files(since, until):

            def work(db: sqlite3.Connection, whole: bool = whole) -> None:
                if whole:
                    w, a = self._user_filter(users, "uhd.u")
                    sql = (
                        "SELECT ho.name, us.name, sum(uhd.x), max(uhd.c) FROM uhd "
                        "JOIN hosts ho ON ho.id = uhd.h JOIN users us ON us.id = uhd.u "
                        "WHERE uhd.x > 0" + w + " GROUP BY uhd.h, uhd.u"
                    )
                    params: list[Any] = a
                else:
                    w, a = self._user_filter(users, "act.u")
                    sql = (
                        "SELECT ho.name, us.name, sum(act.x), max(act.c) FROM act "
                        "JOIN hosts ho ON ho.id = act.h JOIN users us ON us.id = act.u "
                        "WHERE act.x > 0 AND act.m BETWEEN ? AND ?" + w + " GROUP BY act.h, act.u"
                    )
                    params = [ms, me, *a]
                for host, name, x, c in db.execute(sql, params):
                    row = acc.setdefault(host, [0, set(), None])
                    row[0] += x
                    row[1].add(name)
                    row[2] = c or row[2]

            self._run(path, work)
        ordered = sorted(acc.items(), key=lambda kv: (-len(kv[1][1]), -kv[1][0], kv[0]))
        return {
            "total": len(ordered),
            "domains": [
                {"domain": host, "blocked": x, "users": len(who), "category": c}
                for host, (x, who, c) in ordered[:limit]
            ],
        }

    def day(
        self,
        user: str,
        day: datetime.date,
        start: int | None = None,
        end: int | None = None,
        since_minute: int | None = None,
        domain_limit: int = 100,
    ) -> dict[str, Any]:
        """One user's day: active minutes (requests, blocked, domains per minute) and the domains
        with the minutes they were used in, from the primary key (user, minute) only.

        ``start``/``end`` (epoch seconds, within the day) narrow it to a part of the day;
        ``since_minute`` returns only the minutes from that one on (the live delta), the domains
        and totals stay those of the whole range.
        """
        user = user.strip().lower()
        if not user:
            raise ActivityError("user missing")
        day_start, day_end = self._day_bounds(day)
        start = day_start if start is None else max(day_start, start)
        end = day_end if end is None else min(day_end, end)
        if end <= start:
            raise ActivityError("until must be after since")
        domain_limit = max(1, min(domain_limit, MAX_DAY_DOMAINS))
        ms, me = start // 60, (end - 1) // 60
        first_minute = ms if since_minute is None else max(ms, since_minute - 1)
        minutes: dict[int, list[int]] = {}
        domains: dict[str, list[Any]] = {}
        for path in self.day_files(day):

            def work(db: sqlite3.Connection) -> None:
                uid = db.execute("SELECT id FROM users WHERE name = ?", [user]).fetchone()
                if uid is None:
                    return
                for m, n, x, d in db.execute(
                    "SELECT m, sum(n), sum(x), count(*) FROM act WHERE u = ? AND m BETWEEN ? AND ? "
                    "GROUP BY m",
                    [uid[0], ms, me],
                ):
                    row = minutes.setdefault(m, [0, 0, 0])
                    row[0] += n
                    row[1] += x
                    row[2] = max(row[2], d)
                for host, mins, n, x, c, first, last in db.execute(
                    "SELECT ho.name, count(*), sum(act.n), sum(act.x), max(act.c), min(act.m), "
                    "max(act.m) FROM act JOIN hosts ho ON ho.id = act.h "
                    "WHERE act.u = ? AND act.m BETWEEN ? AND ? GROUP BY act.h",
                    [uid[0], ms, me],
                ):
                    row = domains.setdefault(host, [0, 0, 0, None, first, last])
                    row[0] += mins
                    row[1] += n
                    row[2] += x
                    row[3] = c or row[3]
                    row[4] = min(row[4], first)
                    row[5] = max(row[5], last)

            self._run(path, work)
        ordered = sorted(domains.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))
        top, rest = ordered[:domain_limit], ordered[domain_limit:]
        cats, background = self._categories([h for h, _r in top])
        return {
            "user": user,
            "day": day.isoformat(),
            "start": start,
            "end": end,
            "minutes": [
                [m * 60, n, x, d] for m, (n, x, d) in sorted(minutes.items()) if m >= first_minute
            ],
            "domains": [
                {
                    "domain": host,
                    "minutes": mins,
                    "requests": n,
                    "blocked": x,
                    "category": c,
                    "categories": cats.get(host, []),
                    "background": bool(cats.get(host)) and set(cats[host]) <= background,
                    "first": first * 60,
                    "last": last * 60,
                }
                for host, (mins, n, x, c, first, last) in top
            ],
            "other": {"count": len(rest), "requests": sum(r[1] for _h, r in rest)},
            "totals": {
                "active_minutes": len(minutes),
                "requests": sum(r[0] for r in minutes.values()),
                "blocked": sum(r[1] for r in minutes.values()),
                "domains": len(domains),
                "first": min(minutes) * 60 if minutes else None,
                "last": max(minutes) * 60 if minutes else None,
            },
            "cursor": max(minutes) if minutes else None,
        }

    def search(
        self,
        domain: str,
        since: int,
        until: int,
        users: list[str] | None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Who was on ``domain`` (or a subdomain of it) in the range."""
        check_range(since, until)
        users = check_users(users)
        limit = max(1, min(limit, MAX_LIMIT))
        domain = domain.strip().lower().rstrip(".")
        if not domain or len(domain) > activity.MAX_HOST or any(c.isspace() for c in domain):
            raise ActivityError("invalid domain")
        if users == []:
            return {"total": 0, "users": []}
        ms, me = since // 60, (until - 1) // 60
        found: dict[str, list[Any]] = {}
        for _day, path, whole in self.files(since, until):

            def work(db: sqlite3.Connection, whole: bool = whole) -> None:
                host_ids = {
                    int(i): str(n)
                    for i, n in db.execute(
                        "SELECT id, name FROM hosts WHERE name = ? OR name LIKE ? ESCAPE '\\'",
                        [domain, "%." + _like_escape(domain)],
                    )
                }
                if not host_ids:
                    return
                w, a = self._user_filter(users, "uhd.u")
                hosts_json = json.dumps(sorted(host_ids))
                cands = db.execute(
                    "SELECT uhd.u, us.name, uhd.h, uhd.n, uhd.x, uhd.first, uhd.last FROM uhd "
                    "JOIN users us ON us.id = uhd.u WHERE uhd.h IN (SELECT value FROM json_each(?))"
                    + w
                    + " LIMIT ?",
                    [hosts_json, *a, MAX_SEARCH_CANDIDATES + 1],
                ).fetchall()
                if len(cands) > MAX_SEARCH_CANDIDATES:
                    raise ActivityError(
                        "too many hits: choose a shorter range or a longer name", "too_many_hits"
                    )
                if not whole:
                    # a partial day: the candidates' minutes in one statement (primary key
                    # prefix user + minute per candidate), not one query per candidate
                    names = {c[0]: c[1] for c in cands if not (c[6] < ms or c[5] > me)}
                    cands = [
                        (u, names[u], h, n, x, first, last)
                        for u, h, n, x, first, last in db.execute(
                            "SELECT u, h, sum(n), sum(x), min(m), max(m) FROM act "
                            "WHERE u IN (SELECT value FROM json_each(?)) AND m BETWEEN ? AND ? "
                            "AND h IN (SELECT value FROM json_each(?)) GROUP BY u, h",
                            [json.dumps(sorted(names)), ms, me, hosts_json],
                        )
                    ]
                for _u, name, h, n, x, first, last in cands:
                    row = found.setdefault(name, [0, 0, first, last, set()])
                    row[0] += n
                    row[1] += x
                    row[2] = min(row[2], first)
                    row[3] = max(row[3], last)
                    row[4].add(host_ids[h])

            self._run(path, work)
        ordered = sorted(found.items(), key=lambda kv: (-kv[1][0], kv[0]))
        return {
            "domain": domain,
            "total": len(ordered),
            "users": [
                {
                    "user": name,
                    "requests": n,
                    "blocked": x,
                    "first": first * 60,
                    "last": last * 60,
                    "domains": sorted(hosts)[:10],
                }
                for name, (n, x, first, last, hosts) in ordered[:limit]
            ],
        }

    def export(self, since: int, until: int, users: list[str] | None) -> Iterator[str]:
        """CSV, one row per minute, user and domain (at most 31 days, 1 million rows)."""
        check_range(since, until, MAX_EXPORT_DAYS * DAY)
        users = check_users(users)
        files = self.files(since, until)
        ms, me = since // 60, (until - 1) // 60
        # The export is long-running by nature: its own, larger budget.
        self.budget = Budget(120.0)

        def lines() -> Iterator[str]:
            buf = io.StringIO()
            out = csv.writer(buf, lineterminator="\n")
            out.writerow(["time", "user", "domain", "requests", "bytes", "blocked", "category"])
            yield buf.getvalue()
            written = 0
            if users == []:
                return
            for _day, path, _whole in files:
                try:
                    db = self._open(path)
                except sqlite3.Error:
                    continue
                try:
                    w, a = self._user_filter(users, "act.u")
                    cursor = db.execute(
                        "SELECT act.m, us.name, ho.name, act.n, act.b, act.x, act.c FROM act "
                        "JOIN users us ON us.id = act.u JOIN hosts ho ON ho.id = act.h "
                        "WHERE act.m BETWEEN ? AND ?" + w + " ORDER BY act.m",
                        [ms, me, *a],
                    )
                    while True:
                        batch = cursor.fetchmany(5000)
                        if not batch:
                            break
                        buf.seek(0)
                        buf.truncate()
                        for m, name, host, n, b, x, c in batch:
                            if written >= MAX_EXPORT_ROWS:
                                break
                            stamp = datetime.datetime.fromtimestamp(m * 60, self.zone)
                            out.writerow(
                                [stamp.isoformat(timespec="minutes"), name, host, n, b, x, c or ""]
                            )
                            written += 1
                        yield buf.getvalue()
                        if written >= MAX_EXPORT_ROWS:
                            yield f"# truncated after {MAX_EXPORT_ROWS} rows\n"
                            return
                except sqlite3.OperationalError as exc:
                    yield f"# stopped: {'too large' if 'interrupted' in str(exc) else 'error'}\n"
                    return
                finally:
                    db.close()

        return lines()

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
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from . import activity
from .activity import ActivityError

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
            raise ActivityError("query too large: choose a shorter range or fewer users")


def check_range(since: int, until: int, max_seconds: int = MAX_RANGE_DAYS * DAY) -> None:
    if since < 0 or until <= since:
        raise ActivityError("until must be after since")
    if until - since > max_seconds:
        raise ActivityError(f"range too long (at most {max_seconds // DAY or 1} days)")


def check_users(users: list[str] | None) -> list[str] | None:
    if users is None:
        return None
    if len(users) > MAX_USERS:
        raise ActivityError(f"too many users (at most {MAX_USERS})")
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
    ) -> None:
        self.data_root = data_root
        self.zone = zone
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
                    "query too large: choose a shorter range or fewer users"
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
    ) -> dict[str, Any]:
        """One user's activity: per hour (heat map) or per minute and domain."""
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
                    for m, host, n, b, x, c in db.execute(
                        "SELECT act.m, ho.name, act.n, act.b, act.x, act.c FROM act "
                        "JOIN hosts ho ON ho.id = act.h WHERE act.u = "
                        "(SELECT id FROM users WHERE name = ?) AND act.m BETWEEN ? AND ?",
                        [user, ms, me],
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
    ) -> dict[str, Any]:
        """Top domains of the users (or of everyone): requests, bytes, blocked, users, category."""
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
        ordered = sorted(acc.items(), key=lambda kv: (-kv[1][0], kv[0]))[:limit]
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
                    "users": len(who.get(host, ())),
                }
                for host, (n, b, x, c) in ordered
            ],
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
                cands = db.execute(
                    "SELECT uhd.u, us.name, uhd.h, uhd.n, uhd.x, uhd.first, uhd.last FROM uhd "
                    "JOIN users us ON us.id = uhd.u WHERE uhd.h IN (SELECT value FROM json_each(?))"
                    + w
                    + " LIMIT ?",
                    [json.dumps(sorted(host_ids)), *a, MAX_SEARCH_CANDIDATES + 1],
                ).fetchall()
                if len(cands) > MAX_SEARCH_CANDIDATES:
                    raise ActivityError("too many hits: choose a shorter range or a longer name")
                for u, name, h, n, x, first, last in cands:
                    if not whole:
                        if last < ms or first > me:
                            continue
                        n, x, first, last = db.execute(
                            "SELECT sum(n), sum(x), min(m), max(m) FROM act "
                            "WHERE u = ? AND m BETWEEN ? AND ? AND h = ?",
                            [u, ms, me, h],
                        ).fetchone()
                        if not n:
                            continue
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

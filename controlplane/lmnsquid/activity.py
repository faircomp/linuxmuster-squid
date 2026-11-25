# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Activity log (ADR-023): collect the spool of every instance into one SQLite file per day.

The data-plane image writes finished files ``act-*.log`` into the host's spool of the instance
(``<activity_spool_dir>/<name>/``, mounted while the log is on). ``lmnsquid-activity collect``
(a systemd timer, every 30 s, as ``lmnsquid``) reads each finished file, sums its lines per
user, domain and minute, and adds them to ``<activity_dir>/<name>/<YYYY-MM-DD>.sqlite`` (local
day of ``filter_timezone``). The file's name goes into the same transaction (table
``ingested``), so a run that stops anywhere neither loses nor counts a file twice: a file
already recorded for a day is skipped for that day and deleted. Memory is bounded by one spool
file (the daemon finishes a file at the latest every 16 MiB).

Retention: whole day files are deleted once they are ``retention_days`` days old (the day of
today counts as the first), never rows in a big table.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from .models import Instance

logger = logging.getLogger("lmnsquid.activity")

FORMAT = "1"
SPOOL_CONTAINER_DIR = "/var/log/lmnsquid-activity"
ACTIVITY_LABEL = "org.faircomp.linuxmuster-squid.activity"
# A part file nobody wrote to for this long belongs to a daemon that ended without finishing it.
STALE_PART_SECONDS = 300
# Lines with a time this far in the future are dropped (a wrong clock must not create files).
FUTURE_SLACK_SECONDS = 86400
MAX_HOST = 253
MAX_USER = 64
SPOOL_MODE = 0o1733  # owner rwx; others may create (squid's proxy user), not list; sticky
DAY_SUFFIX = ".sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS hosts(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
-- one row per user, minute (epoch minute) and domain: requests, bytes, blocked, category
CREATE TABLE IF NOT EXISTS act(
    u INTEGER NOT NULL, m INTEGER NOT NULL, h INTEGER NOT NULL,
    n INTEGER NOT NULL, b INTEGER NOT NULL, x INTEGER NOT NULL, c TEXT,
    PRIMARY KEY(u, m, h)) WITHOUT ROWID;
-- per user and hour (epoch hour): the overview and the heat map
CREATE TABLE IF NOT EXISTS uh(
    u INTEGER NOT NULL, hr INTEGER NOT NULL,
    n INTEGER NOT NULL, b INTEGER NOT NULL, x INTEGER NOT NULL, last INTEGER NOT NULL,
    PRIMARY KEY(u, hr)) WITHOUT ROWID;
-- per user and domain for the whole day: top domains and "who was on X" (index on h)
CREATE TABLE IF NOT EXISTS uhd(
    u INTEGER NOT NULL, h INTEGER NOT NULL,
    n INTEGER NOT NULL, b INTEGER NOT NULL, x INTEGER NOT NULL, c TEXT,
    first INTEGER NOT NULL, last INTEGER NOT NULL,
    PRIMARY KEY(u, h)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS uhd_h ON uhd(h);
CREATE TABLE IF NOT EXISTS ingested(f TEXT PRIMARY KEY, at INTEGER NOT NULL) WITHOUT ROWID;
"""


class ActivityError(Exception):
    """A request the activity log cannot serve (bad input, limit), with a readable reason and a
    code the WebUI translates (``invalid``, ``range_too_long``, ``too_many_users``,
    ``too_many_hits``, ``query_too_large``)."""

    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


# -- paths ------------------------------------------------------------------------------------


def _safe(name: str) -> str:
    if not name or "/" in name or "\\" in name or name.startswith(".") or ".." in name:
        raise ValueError(f"unsafe instance name: {name!r}")
    return name


def data_dir(root: str, name: str) -> Path:
    return Path(root) / _safe(name)


def spool_dir(root: str, name: str) -> Path:
    return Path(root) / _safe(name)


def ensure_spool(root: str, name: str) -> Path:
    """The instance's spool (created before Docker mounts it, else Docker makes a root dir).

    Mode 1733: squid's ``proxy`` user in the container may create files there but cannot list
    the directory; the sticky bit keeps one writer from removing another's files, the owner (the
    control plane) reads and removes them after collecting. The receiver writes its files 0644:
    nobody else on the host reaches them, ``activity_spool_dir`` itself is 0750 lmnsquid. No
    set-group-id bit: the service runs with ``RestrictSUIDSGID=yes``, which refuses it (lab
    2026-11-25, the first design used 3733).
    """
    base = Path(root)
    base.mkdir(mode=0o750, parents=True, exist_ok=True)
    path = spool_dir(root, name)
    try:
        st = path.lstat()
    except FileNotFoundError:
        st = None
    if st is not None and (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()):
        # Docker created it (root:root 0755) because the spool was missing when the container
        # was started: squid cannot write into it and chmod is refused (cold recheck N2, B).
        # The parent is ours: an empty one goes, a non-empty one is put aside.
        try:
            path.rmdir() if stat.S_ISDIR(st.st_mode) else path.unlink()
        except OSError:
            aside = base / f".stale-{_safe(name)}-{int(time.time())}"
            os.rename(path, aside)
            logger.warning("activity: %s: spool not ours, put aside as %s", name, aside)
        else:
            logger.warning("activity: %s: spool not ours (uid %d), created again", name, st.st_uid)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if stat.S_IMODE(path.stat().st_mode) != SPOOL_MODE:
        os.chmod(path, SPOOL_MODE)
    return path


def spool_ok(root: str, name: str) -> bool | None:
    """Whether the spool is ours with its mode (``None``: there is none)."""
    try:
        st = spool_dir(root, name).lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.geteuid()
        and stat.S_IMODE(st.st_mode) == SPOOL_MODE
    )


def day_name(day: datetime.date) -> str:
    return f"{day.isoformat()}{DAY_SUFFIX}"


def parse_day_name(name: str) -> datetime.date | None:
    if not name.endswith(DAY_SUFFIX) or len(name) != 10 + len(DAY_SUFFIX):
        return None
    try:
        return datetime.date.fromisoformat(name[:10])
    except ValueError:
        return None


def day_files(directory: Path) -> list[tuple[datetime.date, Path]]:
    """The day files of one instance, oldest first."""
    found: list[tuple[datetime.date, Path]] = []
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return []
    for entry in entries:
        day = parse_day_name(entry.name)
        if day is not None and entry.is_file(follow_symlinks=False):
            found.append((day, Path(entry.path)))
    found.sort()
    return found


def oldest_kept(today: datetime.date, retention_days: int) -> datetime.date:
    """The first day still kept: ``retention_days`` = 1 keeps today only."""
    return today - datetime.timedelta(days=retention_days - 1)


def today_in(zone: ZoneInfo, now: float | None = None) -> datetime.date:
    return datetime.datetime.fromtimestamp(time.time() if now is None else now, zone).date()


def remove_day_file(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.unlink(f"{path}{suffix}")
        except FileNotFoundError:
            pass


def apply_retention(
    root: str, name: str, retention_days: int, zone: ZoneInfo, now: float | None = None
) -> list[str]:
    """Delete the day files of ``name`` older than its retention; their names."""
    keep_from = oldest_kept(today_in(zone, now), retention_days)
    removed: list[str] = []
    for day, path in day_files(data_dir(root, name)):
        if day < keep_from:
            remove_day_file(path)
            removed.append(path.name)
    return removed


def remove_spool_if_empty(root: str, name: str) -> bool:
    """Remove the spool of an instance whose log is off once nothing waits in it."""
    try:
        spool_dir(root, name).rmdir()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def purge_instance(data_root: str, spool_root: str, name: str) -> None:
    """Delete everything the activity log holds of ``name``: day files and spool."""
    shutil.rmtree(data_dir(data_root, name), ignore_errors=True)
    shutil.rmtree(spool_dir(spool_root, name), ignore_errors=True)
    shutil.rmtree(quarantine_dir(spool_root, name), ignore_errors=True)


def delete_data(data_root: str, spool_root: str, name: str) -> int:
    """Delete the day files and the spool's content of ``name`` (the spool directory stays, a
    running container may still have it mounted); the number of day files removed."""
    files = day_files(data_dir(data_root, name))
    for _day, path in files:
        remove_day_file(path)
    # what the collector gave up on is activity data too
    shutil.rmtree(data_dir(data_root, name) / QUARANTINE_DIR, ignore_errors=True)
    shutil.rmtree(quarantine_dir(spool_root, name), ignore_errors=True)
    _unlink(data_dir(data_root, name) / ATTEMPTS_FILE)
    spool = spool_dir(spool_root, name)
    try:
        for entry in os.scandir(spool):
            if entry.is_file(follow_symlinks=False):
                try:
                    os.unlink(entry.path)
                except OSError:
                    pass
    except FileNotFoundError:
        pass
    return len(files)


def usage(data_root: str, spool_root: str, name: str) -> dict[str, object]:
    """Days, bytes, oldest and newest day held for ``name``; files waiting in its spool."""
    files = day_files(data_dir(data_root, name))
    total = 0
    for _day, path in files:
        for suffix in ("", "-wal"):
            try:
                total += os.stat(f"{path}{suffix}").st_size
            except FileNotFoundError:
                pass
    waiting = 0
    waiting_bytes = 0
    last = 0.0
    for _day, path in files[-1:]:
        try:
            last = max(last, os.stat(f"{path}-wal").st_mtime)
        except FileNotFoundError:
            pass
        last = max(last, os.stat(path).st_mtime)
    try:
        for entry in os.scandir(spool_dir(spool_root, name)):
            if entry.name.startswith(("act-", ".part-")):
                st = entry.stat(follow_symlinks=False)
                waiting += 1
                waiting_bytes += st.st_size
                last = max(last, st.st_mtime)
    except (FileNotFoundError, PermissionError):
        pass
    return {
        "days": len(files),
        "bytes": total,
        "oldest": files[0][0].isoformat() if files else None,
        "newest": files[-1][0].isoformat() if files else None,
        "spool_files": waiting,
        "spool_bytes": waiting_bytes,
        "quarantined": len(quarantined(data_root, name, spool_root)),
        # when lines last arrived (newest spool file or day file); with the log on and nothing
        # for long, the WebUI says so (cold recheck N2)
        "last_data": int(last) if last else None,
        "spool_ok": spool_ok(spool_root, name),
    }


# -- parsing ----------------------------------------------------------------------------------


@dataclass
class Counters:
    files: int = 0
    lines: int = 0
    used: int = 0
    anonymous: int = 0
    side: int = 0
    broken: int = 0
    dropped_old: int = 0
    rows: int = 0
    days: set[str] = field(default_factory=set)


Parsed = tuple[int, str, str, int, int, str | None, bool]


def parse_line(line: bytes) -> Parsed | None:
    """``(epoch second, user, host, bytes, blocked, category, side)`` of one log line.

    Format ``lmnactivity``: ``%ts %un %>rd %>Hs %Ss %<st %{category}note``. ``None`` for a line
    without a user (``-``: no ticket, a domain without authentication). Raises ``ValueError``
    for a broken line. ``side`` marks squid's ``NONE_NONE`` lines: the SNI peek of a CONNECT
    (``NONE_NONE/200``) and the error page served inside TLS for a refused CONNECT
    (``NONE_NONE/403 GET https://…``) belong to the CONNECT's own line (see :func:`aggregate`).
    """
    parts = line.split(None, 6)
    if len(parts) < 6:
        raise ValueError("too few fields")
    ts = int(parts[0])
    user_raw = parts[1].decode("utf-8", "strict")
    if user_raw == "-":
        return None
    user = unquote(user_raw).split("@", 1)[0].strip().lower()
    if not user or len(user) > MAX_USER or any(ch.isspace() for ch in user):
        raise ValueError("bad user")
    host = parts[2].decode("ascii", "strict").strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or host == "-" or len(host) > MAX_HOST:
        raise ValueError("bad host")
    status = parts[3]
    squid_status = parts[4]
    size = int(parts[5]) if parts[5] != b"-" else 0
    category: str | None = None
    if len(parts) == 7:
        raw = parts[6].strip()
        if raw and raw != b"-":
            category = raw.decode("ascii", "replace").split(",", 1)[0][:64]
    blocked = int(
        category is not None or status == b"403" or squid_status.startswith(b"TCP_DENIED")
    )
    side = squid_status.startswith(b"NONE")
    return ts, user, host, max(size, 0), blocked, category, side


class DayMapper:
    """Epoch minute -> local day (cached per minute; the zone's offsets are whole minutes)."""

    def __init__(self, zone: ZoneInfo) -> None:
        self.zone = zone
        self._cache: dict[int, datetime.date] = {}

    def day(self, minute: int) -> datetime.date:
        found = self._cache.get(minute)
        if found is None:
            found = datetime.datetime.fromtimestamp(minute * 60, self.zone).date()
            if len(self._cache) > 100_000:
                self._cache.clear()
            self._cache[minute] = found
        return found


Key = tuple[str, int, str]  # user, minute, host
Agg = dict[datetime.date, dict[Key, list]]


# A side line belongs to the CONNECT line of the same user and domain within this many seconds.
SIDE_WINDOW = 2

# Streaming (cold check 2026-11-25, M1): a spool file is read in chunks of this many lines; each
# chunk goes into the day files in its own transaction (ledger name "<file>#<chunk>"), so memory
# does not grow with the file and a run cut short continues where it stopped.
CHUNK_LINES = 20_000
# squid writes lines in completion order; a side line and its CONNECT line may be this many
# seconds out of order and still be paired across chunks.
PAIR_SLACK = 30
# A spool file whose collection failed (or killed the run) this many times goes to quarantine.
MAX_ATTEMPTS = 3
QUARANTINE_DIR = "quarantine"
ATTEMPTS_FILE = ".attempts.json"


def aggregate(
    lines: Iterable[bytes],
    days: DayMapper,
    counters: Counters,
    keep_from: datetime.date | None,
    now: float,
) -> Agg:
    """Sum the lines of one spool file per local day, user, minute and domain.

    One HTTPS visit is one request: squid logs a CONNECT (``TCP_TUNNEL`` or ``TCP_DENIED``) plus
    a ``NONE_NONE`` side line (the SNI peek, or the error page of a refused CONNECT). A side
    line next to its CONNECT line adds nothing but, if it says "blocked" (an SNI in a filter
    category behind an allowed CONNECT), marks that request blocked with its category. A side
    line without such a partner counts only when it is a blocked attempt (a peek of an allowed
    CONNECT alone is the tunnel's, which is in the same or a neighbouring file).
    """
    out: Agg = {}
    parsed_lines: list[Parsed] = []
    for line in lines:
        counters.lines += 1
        try:
            parsed = parse_line(line)
        except (ValueError, UnicodeDecodeError):
            counters.broken += 1
            continue
        if parsed is None:
            counters.anonymous += 1
            continue
        ts = parsed[0]
        if ts > now + FUTURE_SLACK_SECONDS or ts <= 0:
            counters.broken += 1
            continue
        if keep_from is not None and days.day(ts // 60) < keep_from:
            counters.dropped_old += 1
            continue
        parsed_lines.append(parsed)

    def add(ts: int, user: str, host: str, size: int, blocked: int, category: str | None) -> list:
        minute = ts // 60
        bucket = out.setdefault(days.day(minute), {})
        key = (user, minute, host)
        row = bucket.get(key)
        if row is None:
            row = bucket[key] = [0, 0, 0, None]
        row[0] += 1
        row[1] += size
        row[2] += blocked
        if category is not None:
            row[3] = category
        counters.used += 1
        return row

    # CONNECT and plain lines first; remember them for their side lines
    partners: dict[tuple[str, str], list[list]] = {}
    for ts, user, host, size, blocked, category, side in parsed_lines:
        if side:
            continue
        row = add(ts, user, host, size, blocked, category)
        partners.setdefault((user, host), []).append([ts, blocked, row])
    for ts, user, host, size, blocked, category, side in parsed_lines:
        if not side:
            continue
        partner = next(
            (p for p in partners.get((user, host), ()) if abs(p[0] - ts) <= SIDE_WINDOW), None
        )
        if partner is not None:
            counters.side += 1
            if blocked and not partner[1]:
                partner[1] = 1
                partner[2][2] += 1
                if category is not None:
                    partner[2][3] = category
            continue
        if not blocked:
            counters.side += 1
            continue
        add(ts, user, host, size, blocked, category)
    return out


def complete_lines(data: bytes, counters: Counters) -> list[bytes]:
    """The lines of a spool file; a last line without newline is a write cut short (broken)."""
    lines = data.split(b"\n")
    tail = lines.pop()
    if tail.strip():
        counters.broken += 1
    return [line for line in lines if line.strip()]


# -- the day file -----------------------------------------------------------------------------


def connect_day(path: Path, create: bool) -> sqlite3.Connection:
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        os.chmod(path, 0o600)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(SCHEMA)
        db.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('format', ?)", (FORMAT,))
        db.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('day', ?)", (path.name[:10],))
        return db
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30, isolation_level=None)
    db.execute("PRAGMA query_only=1")
    return db


def _ids(db: sqlite3.Connection, table: str, names: Iterable[str]) -> dict[str, int]:
    wanted = sorted(set(names))
    ids: dict[str, int] = {}
    for i in range(0, len(wanted), 500):
        chunk = wanted[i : i + 500]
        db.executemany(f"INSERT OR IGNORE INTO {table}(name) VALUES (?)", [(n,) for n in chunk])
        marks = ",".join("?" * len(chunk))
        for row_id, name in db.execute(
            f"SELECT id, name FROM {table} WHERE name IN ({marks})", chunk
        ):
            ids[str(name)] = int(row_id)
    return ids


def store_day(
    db: sqlite3.Connection,
    source: str,
    rows: dict[Key, list],
    adjust: dict[Key, list] | None = None,
    legacy: str | None = None,
) -> bool:
    """Add one spool file's (or one chunk's) rows of one day in one transaction; ``False`` if it
    was already in. ``adjust``: rows stored by an earlier chunk that a side line of this chunk
    marks blocked (``[blocked to add, category]``). ``legacy``: the file's ledger name of a
    collector before the chunks (a file it stored whole is not stored again)."""
    adjust = adjust or {}
    db.execute("BEGIN IMMEDIATE")
    try:
        names = (source,) if legacy is None else (source, legacy)
        marks = ",".join("?" * len(names))
        if db.execute(f"SELECT 1 FROM ingested WHERE f IN ({marks})", names).fetchone():
            db.execute("ROLLBACK")
            return False
        users = _ids(db, "users", [k[0] for k in rows] + [k[0] for k in adjust])
        hosts = _ids(db, "hosts", [k[2] for k in rows] + [k[2] for k in adjust])
        act = []
        hourly: dict[tuple[int, int], list[int]] = {}
        daily: dict[tuple[int, int], list] = {}
        for (user, minute, host), (n, b, x, c) in rows.items():
            u = users[user]
            h = hosts[host]
            act.append((u, minute, h, n, b, x, c))
            hk = (u, minute // 60)
            hr = hourly.get(hk)
            if hr is None:
                hourly[hk] = [n, b, x, minute]
            else:
                hr[0] += n
                hr[1] += b
                hr[2] += x
                hr[3] = max(hr[3], minute)
            dk = (u, h)
            dr = daily.get(dk)
            if dr is None:
                daily[dk] = [n, b, x, c, minute, minute]
            else:
                dr[0] += n
                dr[1] += b
                dr[2] += x
                if c is not None:
                    dr[3] = c
                dr[4] = min(dr[4], minute)
                dr[5] = max(dr[5], minute)
        act.sort()
        db.executemany(
            "INSERT INTO act(u, m, h, n, b, x, c) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(u, m, h) DO UPDATE SET n = n + excluded.n, b = b + excluded.b, "
            "x = x + excluded.x, c = coalesce(excluded.c, c)",
            act,
        )
        db.executemany(
            "INSERT INTO uh(u, hr, n, b, x, last) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(u, hr) DO UPDATE SET n = n + excluded.n, b = b + excluded.b, "
            "x = x + excluded.x, last = max(last, excluded.last)",
            [(u, hr, *v) for (u, hr), v in sorted(hourly.items())],
        )
        db.executemany(
            "INSERT INTO uhd(u, h, n, b, x, c, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(u, h) DO UPDATE SET n = n + excluded.n, b = b + excluded.b, "
            "x = x + excluded.x, c = coalesce(excluded.c, c), "
            "first = min(first, excluded.first), last = max(last, excluded.last)",
            [(u, h, *v) for (u, h), v in sorted(daily.items())],
        )
        for (user, minute, host), (blocked, c) in sorted(adjust.items()):
            u, h = users[user], hosts[host]
            db.execute(
                "UPDATE act SET x = x + ?, c = coalesce(?, c) WHERE u = ? AND m = ? AND h = ?",
                (blocked, c, u, minute, h),
            )
            db.execute("UPDATE uh SET x = x + ? WHERE u = ? AND hr = ?", (blocked, u, minute // 60))
            db.execute(
                "UPDATE uhd SET x = x + ?, c = coalesce(?, c) WHERE u = ? AND h = ?",
                (blocked, c, u, h),
            )
        db.execute("INSERT INTO ingested(f, at) VALUES (?, ?)", (source, int(time.time())))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return True


# -- collecting -------------------------------------------------------------------------------


def spool_files(directory: Path, now: float) -> list[Path]:
    """Finished files, oldest first, and parts a daemon left behind (no write for 5 minutes)."""
    found: list[Path] = []
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return []
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        if entry.name.startswith("act-") and entry.name.endswith(".log"):
            found.append(Path(entry.path))
        elif entry.name.startswith(".part-"):
            st = entry.stat(follow_symlinks=False)
            if now - st.st_mtime >= STALE_PART_SECONDS:
                if st.st_size == 0:
                    _unlink(Path(entry.path))
                else:
                    found.append(Path(entry.path))
    # act-<epoch>-<token>-<seq>.log and .part-<epoch>-... sort by their epoch
    found.sort(key=lambda p: p.name.split("-", 1)[1])
    return found


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _source_name(path: Path) -> str:
    """The ledger name of a spool file: the same for a part and its finished file."""
    name = path.name
    if name.startswith(".part-"):
        name = "act-" + name[len(".part-") :] + ".log"
    return name


class _FileCollector:
    """One spool file, streamed: what :func:`aggregate` computes for the whole file, in chunks of
    :data:`CHUNK_LINES` lines with memory bound by the chunk and the pairing window, each chunk
    stored per day in one transaction (ledger ``<file>#<chunk>``)."""

    def __init__(
        self,
        target: Path,
        source: str,
        days: DayMapper,
        counters: Counters,
        keep_from: datetime.date | None,
        now: float,
    ) -> None:
        self.target = target
        self.source = source
        self.days = days
        self.counters = counters
        self.keep_from = keep_from
        self.now = now
        self.chunk = 0
        self.lines_in_chunk = 0
        self.rows: Agg = {}
        self.adjust: dict[datetime.date, dict[Key, list]] = {}
        # (user, host) -> CONNECT/plain lines of the last seconds: [ts, blocked, day, key, chunk]
        self.recent: dict[tuple[str, str], list[list]] = {}
        self.pending: list[Parsed] = []  # side lines waiting for a CONNECT that may follow
        self.max_ts = 0

    def _add(
        self, ts: int, user: str, host: str, size: int, blocked: int, cat: str | None
    ) -> tuple:
        minute = ts // 60
        day = self.days.day(minute)
        key = (user, minute, host)
        bucket = self.rows.setdefault(day, {})
        row = bucket.get(key)
        if row is None:
            row = bucket[key] = [0, 0, 0, None]
        row[0] += 1
        row[1] += size
        row[2] += blocked
        if cat is not None:
            row[3] = cat
        self.counters.used += 1
        return day, key

    def _mark_blocked(self, partner: list, cat: str | None) -> None:
        partner[1] = 1
        day, key = partner[2], partner[3]
        row = self.rows.get(day, {}).get(key) if partner[4] == self.chunk else None
        if row is not None:
            row[2] += 1
            if cat is not None:
                row[3] = cat
            return
        # the row went into the day file with an earlier chunk: correct it with this chunk
        adj = self.adjust.setdefault(day, {}).setdefault(key, [0, None])
        adj[0] += 1
        if cat is not None:
            adj[1] = cat

    def _resolve(self, side: Parsed) -> None:
        ts, user, host, size, blocked, cat, _side = side
        partner = next(
            (p for p in self.recent.get((user, host), ()) if abs(p[0] - ts) <= SIDE_WINDOW), None
        )
        if partner is not None:
            self.counters.side += 1
            if blocked and not partner[1]:
                self._mark_blocked(partner, cat)
            return
        if not blocked:
            self.counters.side += 1
            return
        self._add(ts, user, host, size, blocked, cat)

    def _settle(self, final: bool = False) -> None:
        """Resolve the side lines no later CONNECT can pair any more; forget old partners."""
        horizon = self.max_ts - SIDE_WINDOW - PAIR_SLACK
        waiting: list[Parsed] = []
        for side in self.pending:
            if final or side[0] < horizon:
                self._resolve(side)
            else:
                waiting.append(side)
        self.pending = waiting
        if final:
            return
        oldest_needed = horizon - SIDE_WINDOW - PAIR_SLACK
        for k in list(self.recent):
            kept = [p for p in self.recent[k] if p[0] >= oldest_needed]
            if kept:
                self.recent[k] = kept
            else:
                del self.recent[k]

    def line(self, raw: bytes) -> None:
        c = self.counters
        c.lines += 1
        self.lines_in_chunk += 1
        try:
            parsed = parse_line(raw)
        except (ValueError, UnicodeDecodeError):
            c.broken += 1
            parsed = None
        else:
            if parsed is None:
                c.anonymous += 1
        if parsed is not None:
            ts = parsed[0]
            if ts > self.now + FUTURE_SLACK_SECONDS or ts <= 0:
                c.broken += 1
            elif self.keep_from is not None and self.days.day(ts // 60) < self.keep_from:
                c.dropped_old += 1
            else:
                self.max_ts = max(self.max_ts, ts)
                if parsed[6]:
                    self.pending.append(parsed)
                else:
                    ts, user, host, size, blocked, cat, _side = parsed
                    day, key = self._add(ts, user, host, size, blocked, cat)
                    self.recent.setdefault((user, host), []).append(
                        [ts, blocked, day, key, self.chunk]
                    )
        if self.lines_in_chunk >= CHUNK_LINES:
            self._settle()
            self.flush()

    def flush(self) -> None:
        name = f"{self.source}#{self.chunk}"
        for day in sorted(set(self.rows) | set(self.adjust)):
            rows = self.rows.get(day, {})
            db = connect_day(self.target / day_name(day), create=True)
            try:
                if store_day(db, name, rows, self.adjust.get(day), legacy=self.source):
                    self.counters.rows += len(rows)
                    self.counters.days.add(day.isoformat())
            finally:
                db.close()
        self.rows = {}
        self.adjust = {}
        self.chunk += 1
        self.lines_in_chunk = 0

    def run(self, fh: Iterable[bytes]) -> None:
        for raw in fh:
            if not raw.endswith(b"\n"):
                if raw.strip():
                    self.counters.broken += 1  # a write cut short
                continue
            if raw.strip():
                self.line(raw)
        self._settle(final=True)
        if self.rows or self.adjust or self.chunk == 0:
            self.flush()


def _read_attempts(directory: Path) -> dict[str, int]:
    try:
        data = json.loads((directory / ATTEMPTS_FILE).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _write_attempts(directory: Path, attempts: dict[str, int]) -> None:
    path = directory / ATTEMPTS_FILE
    if not attempts:
        _unlink(path)
        return
    tmp = directory / (ATTEMPTS_FILE + ".tmp")
    tmp.write_text(json.dumps(attempts, sort_keys=True))
    os.replace(tmp, path)


def quarantine_dir(spool_root: str, name: str) -> Path:
    """Where the collector puts a spool file it gave up on: beside the instance spools, on the
    same filesystem (a rename, also for a file the collector cannot read; cold recheck N3), not
    in the directory the container mounts."""
    return Path(spool_root) / ".quarantine" / _safe(name)


def quarantined(data_root: str, name: str, spool_root: str | None = None) -> list[str]:
    """Spool files of ``name`` the collector gave up on (also those a build before the move
    put into the data directory)."""
    found: set[str] = set()
    places = [data_dir(data_root, name) / QUARANTINE_DIR]
    if spool_root is not None:
        places.append(quarantine_dir(spool_root, name))
    for place in places:
        try:
            found.update(e.name for e in os.scandir(place))
        except (FileNotFoundError, PermissionError):
            pass
    return sorted(found)


def _quarantine(path: Path, spool_root: str, inst: str, attempts: int) -> None:
    """Move ``path`` into the quarantine by rename: atomic, nothing left behind on failure (a
    copy whose source could not be removed reported data as missing that were there, N4)."""
    directory = quarantine_dir(spool_root, inst)
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    os.replace(path, directory / path.name)
    logger.error(
        "activity: %s: spool file %s failed %d times, moved to %s (not counted; delete it or "
        "move it back into the spool to try again)",
        inst,
        path.name,
        attempts,
        directory,
    )


def collect_instance(
    inst: Instance,
    data_root: str,
    spool_root: str,
    zone: ZoneInfo,
    now: float | None = None,
    counters: Counters | None = None,
) -> Counters:
    """Collect the spool of ``inst`` into its day files and apply its retention.

    Every file on its own: a file that fails is counted (before it is read, so a run killed by
    it counts too), the others go on; after :data:`MAX_ATTEMPTS` the file goes to quarantine."""
    counters = counters or Counters()
    now = time.time() if now is None else now
    days = DayMapper(zone)
    keep_from = oldest_kept(today_in(zone, now), inst.activity_retention_days)
    target = data_dir(data_root, inst.name)
    files = spool_files(spool_dir(spool_root, inst.name), now)
    if files:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    attempts = _read_attempts(target)
    for path in files:
        source = _source_name(path)
        tried = attempts.get(source, 0)
        if tried >= MAX_ATTEMPTS:
            try:
                _quarantine(path, spool_root, inst.name, tried)
            except OSError as exc:
                # the counter stays: the next run tries the move again (N3)
                logger.error("activity: %s: quarantine of %s failed: %s", inst.name, path.name, exc)
                continue
            attempts.pop(source, None)
            _write_attempts(target, attempts)
            continue
        attempts[source] = tried + 1
        _write_attempts(target, attempts)
        try:
            with open(path, "rb") as fh:
                counters.files += 1
                _FileCollector(target, source, days, counters, keep_from, now).run(fh)
        except FileNotFoundError:
            attempts.pop(source, None)
            _write_attempts(target, attempts)
            continue
        except Exception as exc:  # noqa: BLE001 - one file must not stop the others
            logger.error(
                "activity: %s: collecting %s failed (attempt %d of %d): %s: %s",
                inst.name,
                path.name,
                tried + 1,
                MAX_ATTEMPTS,
                type(exc).__name__,
                exc,
            )
            continue
        # stored completely: whether or not it can be removed now, it is no failed attempt (a
        # file that stays is skipped by the ledger next time, and never quarantined; N4)
        attempts.pop(source, None)
        _write_attempts(target, attempts)
        try:
            _unlink(path)
        except OSError as exc:
            logger.error(
                "activity: %s: %s is collected but cannot be removed: %s", inst.name, path.name, exc
            )
    # files that left the spool (collected by an older run, deleted by hand) need no counter
    waiting = {_source_name(p) for p in spool_files(spool_dir(spool_root, inst.name), now)}
    stale = [k for k in attempts if k not in waiting]
    if stale:
        for k in stale:
            attempts.pop(k)
        _write_attempts(target, attempts)
    apply_retention(data_root, inst.name, inst.activity_retention_days, zone, now)
    return counters


@dataclass
class Paths:
    data_root: str
    spool_root: str
    zone: ZoneInfo


def collect_all(
    instances: list[Instance], paths: Paths, now: float | None = None
) -> dict[str, Counters]:
    """One run over every instance that has the log on or still has spool files or data."""
    results: dict[str, Counters] = {}
    for inst in instances:
        has_spool = spool_dir(paths.spool_root, inst.name).is_dir()
        has_data = data_dir(paths.data_root, inst.name).is_dir()
        if not (inst.activity_log_enabled or has_spool or has_data):
            continue
        try:
            results[inst.name] = collect_instance(
                inst, paths.data_root, paths.spool_root, paths.zone, now
            )
            if not inst.activity_log_enabled and has_spool:
                remove_spool_if_empty(paths.spool_root, inst.name)
        except Exception as exc:  # noqa: BLE001 - one instance must not stop the others
            logger.error(
                "activity: collecting %s failed: %s: %s", inst.name, type(exc).__name__, exc
            )
    return results


@dataclass
class Lock:
    path: Path
    fd: int = -1

    def acquire(self) -> bool:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self.fd)
            self.fd = -1
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return False
            raise
        return True

    def release(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def collect_lock(data_root: str) -> Lock:
    """The collector's lock; the control plane holds it while it switches the log on or off,
    so no collector run sees the definition in between (cold recheck N2)."""
    return Lock(Path(data_root) / ".collect.lock")


def hold_collect_lock(data_root: str, timeout: float) -> Lock | None:
    """Wait up to ``timeout`` seconds for the collector's lock; ``None`` if a run keeps it."""
    lock = collect_lock(data_root)
    deadline = time.monotonic() + timeout
    while not lock.acquire():
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)
    return lock


def iter_instances(instances_dir: str) -> Iterator[Instance]:
    from .store import Store

    yield from Store(instances_dir).list()


class _JournalFormatter(logging.Formatter):
    LEVELS = {logging.ERROR: 3, logging.WARNING: 4, logging.INFO: 5}

    def format(self, record: logging.LogRecord) -> str:
        return f"<{self.LEVELS.get(record.levelno, 6)}>{super().format(record)}"


def main(argv: list[str] | None = None) -> int:
    """``lmnsquid-activity collect``: one collector run (the systemd timer calls it)."""
    from .config import load_settings

    parser = argparse.ArgumentParser(prog="lmnsquid-activity")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("collect", help="collect the spools into the day files, apply the retention")
    args = parser.parse_args(argv)
    # The unit runs with LogLevelMax=notice, so its idle runs leave nothing in the journal (also
    # not systemd's "Starting/Finished", which are info): work lines go out as notice, errors as
    # err, through the journal's <N> level prefix.
    handler = logging.StreamHandler()
    handler.setFormatter(_JournalFormatter("%(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    settings = load_settings()
    if args.command == "collect":
        paths = Paths(
            settings.activity_dir, settings.activity_spool_dir, ZoneInfo(settings.filter_timezone)
        )
        lock = collect_lock(settings.activity_dir)
        if not lock.acquire():
            logger.info("activity: another collector run is still working")
            return 0
        try:
            started = time.monotonic()
            results = collect_all(list(iter_instances(settings.instances_dir)), paths)
            from . import activity_audit

            activity_audit.apply_retention(
                activity_audit.audit_dir(settings.activity_dir),
                settings.activity_audit_retention_days,
                paths.zone,
            )
        finally:
            lock.release()
        for name, c in results.items():
            if c.used or c.broken:
                logger.info(
                    "activity: %s: %d file(s), %d line(s), %d used, %d without user, "
                    "%d HTTPS side line(s), %d broken, %d too old, %d row(s) into %s (%.2f s)",
                    name,
                    c.files,
                    c.lines,
                    c.used,
                    c.anonymous,
                    c.side,
                    c.broken,
                    c.dropped_old,
                    c.rows,
                    ", ".join(sorted(c.days)) or "-",
                    time.monotonic() - started,
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())

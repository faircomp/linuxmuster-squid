# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit log of the activity log (ADR-023): who read whose activity data, when.

One JSON line per access in ``<activity_dir>/_audit/<YYYY-MM-DD>.jsonl`` (local day, 0600),
appended with a single ``write`` on an ``O_APPEND`` file, so concurrent API workers never mix
lines. A query is answered only after its audit line is written: an audit log that cannot be
written refuses the query. Kept ``activity_audit_retention_days`` days (config.yml, default
365), deleted as whole day files like the data.
"""

from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SUFFIX = ".jsonl"
MAX_READ_LINES = 200_000


def audit_dir(activity_dir: str) -> Path:
    # Instance names always contain a "-" and never start with "_": no clash.
    return Path(activity_dir) / "_audit"


def record(
    directory: Path, zone: ZoneInfo, entry: dict[str, Any], now: float | None = None
) -> None:
    """Append ``entry`` (plus the time) to today's audit file; raises ``OSError`` on failure."""
    now = time.time() if now is None else now
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    day = datetime.datetime.fromtimestamp(now, zone).date()
    line = json.dumps({"ts": int(now), **entry}, ensure_ascii=False, sort_keys=True) + "\n"
    fd = os.open(
        directory / f"{day.isoformat()}{SUFFIX}", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
    )
    try:
        data = line.encode("utf-8")
        if os.write(fd, data) != len(data):
            raise OSError("short write to the audit log")
    finally:
        os.close(fd)


def _files(directory: Path) -> list[tuple[datetime.date, Path]]:
    found: list[tuple[datetime.date, Path]] = []
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return []
    for entry in entries:
        if not entry.name.endswith(SUFFIX):
            continue
        try:
            day = datetime.date.fromisoformat(entry.name[: -len(SUFFIX)])
        except ValueError:
            continue
        found.append((day, Path(entry.path)))
    found.sort()
    return found


def apply_retention(directory: Path, days: int, zone: ZoneInfo, now: float | None = None) -> int:
    today = datetime.datetime.fromtimestamp(time.time() if now is None else now, zone).date()
    keep_from = today - datetime.timedelta(days=days - 1)
    removed = 0
    for day, path in _files(directory):
        if day < keep_from:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def read(
    directory: Path,
    zone: ZoneInfo,
    since: int,
    until: int,
    actor: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Entries with ``since <= ts < until`` (optionally of one actor), newest first, paged."""
    first = datetime.datetime.fromtimestamp(since, zone).date()
    last = datetime.datetime.fromtimestamp(max(since, until - 1), zone).date()
    matched: list[dict[str, Any]] = []
    read_lines = 0
    truncated = False
    for day, path in reversed(_files(directory)):
        if day < first or day > last:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            read_lines += 1
            if read_lines > MAX_READ_LINES:
                truncated = True
                break
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            ts = int(entry.get("ts") or 0)
            if not since <= ts < until:
                continue
            if actor and entry.get("actor") != actor:
                continue
            matched.append(entry)
        if truncated:
            break
    return {
        "total": len(matched),
        "truncated": truncated,
        "entries": matched[offset : offset + limit],
    }

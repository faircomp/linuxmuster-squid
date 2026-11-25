# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Activity log (ADR-023): the image's UDP receiver, the collector (parsing, aggregation,
restart without loss or double counting, broken lines, day split, retention) and the queries
(scope by user list, limits, whole and partial days)."""

from __future__ import annotations

import datetime
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from lmnsquid import activity
from lmnsquid.activity import ActivityError, parse_line
from lmnsquid.activity_query import MAX_USERS, Budget, Query, Source
from lmnsquid.models import Instance

LOGD = Path(__file__).resolve().parents[2] / "image" / "lmn-activity-logd"
ZONE = ZoneInfo("Europe/Berlin")
# 2026-11-25 10:00:00 Europe/Berlin (UTC+1)
T0 = int(datetime.datetime(2026, 11, 25, 10, 0, tzinfo=ZONE).timestamp())


def _inst(**over: Any) -> Instance:
    data: dict[str, Any] = dict(
        school="default-school",
        role="students",
        ad_group="students",
        realm="EX.LAN",
        visible_hostname="proxy.example.lan",
        keytab_secret="proxy.keytab",
        image="ghcr.io/x/y:1",
        activity_log_enabled=True,
        activity_ack_by="admin",
        activity_ack_at="2026-11-25T09:00:00+00:00",
    )
    data.update(over)
    return Instance(**data)


def line(
    ts: int,
    user: str,
    host: str,
    status: int = 200,
    sq: str = "TCP_TUNNEL",
    size: int = 100,
    cat: str = "-",
) -> str:
    return f"{ts} {user} {host} {status} {sq} {size} {cat}\n"


class Env:
    def __init__(self, tmp: Path) -> None:
        self.data = str(tmp / "activity")
        self.spool_root = str(tmp / "spool")
        self.inst = _inst()
        self.spool = activity.ensure_spool(self.spool_root, self.inst.name)
        self.seq = 0

    def put(self, text: str, name: str | None = None) -> Path:
        self.seq += 1
        path = self.spool / (name or f"act-{T0:010d}-abcd{self.seq:04d}-{self.seq:06d}.log")
        path.write_text(text)
        return path

    def collect(self, now: float = T0 + 3600, **over: Any) -> activity.Counters:
        inst = _inst(**over) if over else self.inst
        return activity.collect_instance(inst, self.data, self.spool_root, ZONE, now=now)

    def db(self, day: str = "2026-11-25") -> sqlite3.Connection:
        return sqlite3.connect(Path(self.data) / self.inst.name / f"{day}.sqlite")

    def total(self, day: str = "2026-11-25") -> int:
        return self.db(day).execute("SELECT coalesce(sum(n), 0) FROM act").fetchone()[0]

    def query(self, now: float = T0 + 3600) -> Query:
        return Query(self.data, ZONE, [Source(self.inst.name, 7)], now=now)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


# -- parsing ----------------------------------------------------------------------------------


def test_parse_line_user_without_realm_and_blocked_flags() -> None:
    assert parse_line(b"1795599222 Anna.Schmidt@EX.LAN www.Example.com. 200 TCP_TUNNEL 512 -") == (
        1795599222,
        "anna.schmidt",
        "www.example.com",
        512,
        0,
        None,
    )
    # squid may %-encode the @ of the principal
    assert parse_line(b"1 s1%40EX.LAN a.b 200 TCP_MISS 1 -")[1] == "s1"  # type: ignore[index]
    assert parse_line(b"1 s1 a.b 403 TCP_DENIED 10 porn")[4:] == (1, "porn")  # type: ignore[index]
    assert parse_line(b"1 s1 a.b 403 TCP_DENIED 10 -")[4] == 1  # type: ignore[index]
    assert parse_line(b"1 s1 a.b 200 NONE_NONE - ads")[3:] == (0, 1, "ads")  # type: ignore[index]
    # no ticket / a domain without authentication: no user, not counted
    assert parse_line(b"1 - healthcheck.invalid 407 TCP_DENIED 3497 -") is None


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"garbage",
        b"x s1 a.b 200 TCP_MISS 1 -",
        b"1 s1 - 200 TCP_MISS 1 -",
        b"1 " + b"u" * 80 + b" a.b 200 TCP_MISS 1 -",
        b"1 s1 a.b 200 TCP_MISS notanumber -",
    ],
)
def test_parse_line_refuses_broken_lines(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_line(raw)


# -- collecting -------------------------------------------------------------------------------


def test_collect_sums_per_minute_and_deletes_the_spool_file(env: Env) -> None:
    f = env.put(
        line(T0, "s1@EX.LAN", "a.example")
        + line(T0 + 10, "s1@EX.LAN", "a.example", size=50)
        + line(T0 + 70, "s1@EX.LAN", "a.example")
        + line(T0 + 5, "s2@EX.LAN", "b.example", 403, "TCP_DENIED", cat="porn")
        + line(T0 + 6, "-", "healthcheck.invalid", 407, "TCP_DENIED")
    )
    c = env.collect()
    assert (c.files, c.lines, c.used, c.anonymous, c.broken) == (1, 5, 4, 1, 0)
    assert not f.exists()
    db = env.db()
    rows = db.execute(
        "SELECT us.name, act.m, ho.name, n, b, x, c FROM act JOIN users us ON us.id = u "
        "JOIN hosts ho ON ho.id = h ORDER BY 1, 2"
    ).fetchall()
    assert rows == [
        ("s1", T0 // 60, "a.example", 2, 150, 0, None),
        ("s1", T0 // 60 + 1, "a.example", 1, 100, 0, None),
        ("s2", T0 // 60, "b.example", 1, 100, 1, "porn"),
    ]
    assert db.execute("SELECT sum(n), sum(x) FROM uh").fetchone() == (4, 1)
    assert db.execute(
        "SELECT n, first, last FROM uhd WHERE u = (SELECT id FROM users WHERE name='s1')"
    ).fetchone() == (3, T0 // 60, T0 // 60 + 1)
    assert oct(os.stat(Path(env.data) / env.inst.name / "2026-11-25.sqlite").st_mode)[-3:] == "600"


def test_a_file_collected_twice_is_counted_once(env: Env) -> None:
    text = line(T0, "s1", "a.example") * 3
    f = env.put(text)
    env.collect()
    # a run that stopped after the commit, before the unlink: the same file is there again
    f.write_text(text)
    c = env.collect()
    assert c.rows == 0 and not f.exists()
    assert env.total() == 3


def test_restart_between_two_files_loses_nothing(env: Env) -> None:
    env.put(line(T0, "s1", "a.example"))
    env.collect()
    env.put(line(T0 + 1, "s1", "a.example"))
    env.put(line(T0 + 2, "s1", "b.example"))
    env.collect()
    assert env.total() == 3


def test_broken_and_cut_lines_are_counted_not_stored(env: Env) -> None:
    env.put(line(T0, "s1", "a.example") + "complete garbage\n" + "1795599222 s1 a.exa")
    c = env.collect()
    assert (c.used, c.broken) == (1, 2)
    assert env.total() == 1


def test_parts_are_taken_only_when_stale(env: Env) -> None:
    part = env.put(line(T0, "s1", "a.example"), name=f".part-{T0:010d}-ffff0000-000001")
    env.collect(now=time.time())
    assert part.exists(), "a part being written must stay"
    old = time.time() - activity.STALE_PART_SECONDS - 5
    os.utime(part, (old, old))
    env.collect(now=time.time())
    assert not part.exists()
    assert env.total() == 1
    # its finished twin (same ledger name) is not counted again
    env.put(line(T0, "s1", "a.example"), name=f"act-{T0:010d}-ffff0000-000001.log")
    env.collect(now=time.time())
    assert env.total() == 1


def test_lines_split_at_local_midnight(env: Env) -> None:
    midnight = int(datetime.datetime(2026, 11, 26, 0, 0, tzinfo=ZONE).timestamp())
    env.put(line(midnight - 30, "s1", "a.example") + line(midnight + 30, "s1", "a.example"))
    env.collect(now=midnight + 60)
    assert env.total("2026-11-25") == 1
    assert env.total("2026-11-26") == 1


def test_retention_deletes_whole_days_and_drops_old_lines(env: Env) -> None:
    for day in ("2026-11-17", "2026-11-18", "2026-11-19", "2026-11-25"):
        (Path(env.data) / env.inst.name).mkdir(parents=True, exist_ok=True)
        activity.connect_day(Path(env.data) / env.inst.name / f"{day}.sqlite", True).close()
    old = int(datetime.datetime(2026, 11, 10, 12, 0, tzinfo=ZONE).timestamp())
    env.put(line(old, "s1", "a.example") + line(T0, "s1", "a.example"))
    c = env.collect(activity_retention_days=7)
    assert c.dropped_old == 1
    names = sorted(p.name for _d, p in activity.day_files(Path(env.data) / env.inst.name))
    # 7 days: 2026-11-19 .. 2026-11-25 are kept
    assert names == ["2026-11-19.sqlite", "2026-11-25.sqlite"]
    activity.apply_retention(env.data, env.inst.name, 1, ZONE, now=T0)
    names = sorted(p.name for _d, p in activity.day_files(Path(env.data) / env.inst.name))
    assert names == ["2026-11-25.sqlite"]


def test_future_lines_are_dropped(env: Env) -> None:
    env.put(line(T0 + 3 * 86400, "s1", "a.example"))
    c = env.collect(now=T0)
    assert c.broken == 1 and c.used == 0


def test_spool_mode_and_purge(env: Env) -> None:
    assert oct(env.spool.stat().st_mode & 0o7777) == oct(activity.SPOOL_MODE)
    env.put(line(T0, "s1", "a.example"))
    env.collect()
    activity.purge_instance(env.data, env.spool_root, env.inst.name)
    assert not (Path(env.data) / env.inst.name).exists()
    assert not env.spool.exists()


def test_collect_all_skips_instances_without_the_log(tmp_path: Path) -> None:
    paths = activity.Paths(str(tmp_path / "a"), str(tmp_path / "s"), ZONE)
    off = _inst(
        role="teachers", activity_log_enabled=False, activity_ack_by=None, activity_ack_at=None
    )
    assert activity.collect_all([off], paths) == {}
    assert not (tmp_path / "a").exists()


def test_lock_allows_one_run(tmp_path: Path) -> None:
    a = activity.Lock(tmp_path / "x.lock")
    b = activity.Lock(tmp_path / "x.lock")
    assert a.acquire()
    assert not b.acquire()
    a.release()
    assert b.acquire()
    b.release()


# -- the receiver in the image ----------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return int(port)


def _receiver(directory: Path, **env: str) -> tuple[subprocess.Popen[bytes], int]:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-I", str(LOGD), f"127.0.0.1:{port}", str(directory)],
        stderr=subprocess.PIPE,
        env={"PATH": os.environ.get("PATH", ""), **env},
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            break  # the receiver holds the port
        finally:
            probe.close()
        time.sleep(0.05)
    return proc, port


def _send(port: int, *lines: str) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for text in lines:
        s.sendto(text.encode(), ("127.0.0.1", port))
    s.close()


def _wait_files(directory: Path, prefix: str, count: int = 1, timeout: float = 10) -> list[Path]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = sorted(p for p in directory.iterdir() if p.name.startswith(prefix))
        if len(found) >= count:
            return found
        time.sleep(0.05)
    return sorted(p for p in directory.iterdir() if p.name.startswith(prefix))


def test_receiver_finishes_files_on_time_and_on_sigterm(tmp_path: Path) -> None:
    proc, port = _receiver(tmp_path, LMN_ACTIVITY_ROLL_SECONDS="0.3")
    try:
        _send(port, line(T0, "-", "healthcheck.invalid", 407, "TCP_DENIED"))
        _send(port, line(T0, "s1", "a.example"), line(T0, "s1", "b.example"))
        done = _wait_files(tmp_path, "act-")
        assert len(done) == 1
        assert done[0].read_text().count("\n") == 2, "the line without a user is not written"
        assert oct(done[0].stat().st_mode)[-3:] == "640"
        _send(port, line(T0 + 1, "s2", "c.example"))
        _wait_files(tmp_path, ".part-")
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    assert proc.returncode == 0
    done = _wait_files(tmp_path, "act-", 2)
    assert len(done) == 2
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".part-")]


def test_receiver_drops_lines_while_the_collector_is_behind(tmp_path: Path) -> None:
    proc, port = _receiver(tmp_path, LMN_ACTIVITY_ROLL_SECONDS="0.2", LMN_ACTIVITY_PENDING_MAX="10")
    try:
        _send(port, line(T0, "s1", "a.example"))
        assert len(_wait_files(tmp_path, "act-")) == 1
        _send(port, line(T0 + 1, "s1", "b.example"))
        time.sleep(1.0)
        assert len(_wait_files(tmp_path, "act-", timeout=0.1)) == 1
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".part-")]
    finally:
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=10)
    assert b"wait for the collector" in err


def test_receiver_survives_an_unwritable_directory(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    proc, port = _receiver(gone, LMN_ACTIVITY_ROLL_SECONDS="0.2")
    try:
        _send(port, line(T0, "s1", "a.example"))
        time.sleep(0.5)
        assert proc.poll() is None
        gone.mkdir()
        _send(port, line(T0, "s1", "b.example"))
        assert len(_wait_files(gone, "act-")) == 1
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)


# -- queries ----------------------------------------------------------------------------------


def _fill(env: Env) -> None:
    env.put(
        line(T0, "s1", "a.example")
        + line(T0 + 60, "s1", "a.example")
        + line(T0 + 3600, "s1", "cdn.b.example")
        + line(T0, "s2", "b.example", 403, "TCP_DENIED", cat="porn")
        + line(T0 + 120, "t1", "secret.example")
    )
    env.collect()


def test_users_overview_is_limited_to_the_given_users(env: Env) -> None:
    _fill(env)
    q = env.query()
    all_users = q.users(T0 - 3600, T0 + 7200, None)
    assert {u["user"] for u in all_users["users"]} == {"s1", "s2", "t1"}
    scoped = q.users(T0 - 3600, T0 + 7200, ["s1", "S2", "nobody"])
    assert [u["user"] for u in scoped["users"]] == ["s1", "s2"]
    s1 = scoped["users"][0]
    assert (s1["requests"], s1["domains"], s1["blocked"]) == (3, 2, 0)
    assert q.users(T0, T0 + 60, [])["users"] == []
    # partial day: only 10:00-10:59
    part = env.query(now=T0 + 86400).users(T0, T0 + 3600, ["s1"])
    assert part["users"][0]["requests"] == 2 and part["users"][0]["domains"] == 1


def test_active_now(env: Env) -> None:
    _fill(env)
    users = env.query(now=T0 + 3600 + 60).users(T0, T0 + 7200, None)["users"]
    active = {u["user"]: u["active_now"] for u in users}
    assert active == {"s1": True, "s2": False, "t1": False}


def test_timeline_hour_and_minute(env: Env) -> None:
    _fill(env)
    q = env.query()
    hours = q.timeline("s1", T0 - 86400, T0 + 86400, "hour")["rows"]
    assert [(r["t"], r["requests"]) for r in hours] == [(T0, 2), (T0 + 3600, 1)]
    minutes = q.timeline("s1", T0, T0 + 7200, "minute")["rows"]
    assert [(r["t"], r["domain"]) for r in minutes] == [
        (T0, "a.example"),
        (T0 + 60, "a.example"),
        (T0 + 3600, "cdn.b.example"),
    ]
    with pytest.raises(ActivityError):
        q.timeline("s1", T0, T0 + 3 * 86400, "minute")


def test_top_domains_with_users_and_category(env: Env) -> None:
    _fill(env)
    q = env.query()
    top = q.domains(T0 - 3600, T0 + 7200, ["s1", "s2"])["domains"]
    assert [(d["domain"], d["requests"], d["users"]) for d in top] == [
        ("a.example", 2, 1),
        ("b.example", 1, 1),
        ("cdn.b.example", 1, 1),
    ]
    assert top[1]["category"] == "porn" and top[1]["blocked"] == 1
    assert "secret.example" not in {d["domain"] for d in top}
    # partial range from the minute table
    assert [d["domain"] for d in q.domains(T0 + 3000, T0 + 4000, None)["domains"]] == [
        "cdn.b.example"
    ]


def test_search_matches_subdomains_within_scope(env: Env) -> None:
    _fill(env)
    q = env.query()
    hits = q.search("b.example", T0 - 3600, T0 + 7200, None)["users"]
    assert {h["user"]: h["domains"] for h in hits} == {"s1": ["cdn.b.example"], "s2": ["b.example"]}
    assert q.search("b.example", T0 - 3600, T0 + 7200, ["s2"])["total"] == 1
    # partial range excludes s1's visit at 11:00
    assert [h["user"] for h in q.search("b.example", T0, T0 + 600, None)["users"]] == ["s2"]
    # LIKE wildcards are literal
    assert q.search("%.example", T0 - 3600, T0 + 7200, None)["total"] == 0


def test_export_csv(env: Env) -> None:
    _fill(env)
    text = "".join(env.query().export(T0 - 3600, T0 + 7200, ["s1"]))
    rows = text.strip().splitlines()
    assert rows[0] == "time,user,domain,requests,bytes,blocked,category"
    assert len(rows) == 4 and all(",s1," in r for r in rows[1:])


def test_limits(env: Env) -> None:
    q = env.query()
    with pytest.raises(ActivityError):
        q.users(T0, T0 - 1, None)
    with pytest.raises(ActivityError):
        q.users(T0 - 400 * 86400, T0, None)
    with pytest.raises(ActivityError):
        q.users(T0, T0 + 60, ["u"] * (MAX_USERS + 1))
    with pytest.raises(ActivityError):
        q.export(T0 - 40 * 86400, T0, None)
    with pytest.raises(ActivityError):
        q.search("bad domain", T0, T0 + 60, None)


def test_time_budget_stops_a_query(env: Env) -> None:
    _fill(env)
    q = Query(env.data, ZONE, [Source(env.inst.name, 7)], now=T0 + 3600, budget=Budget(-1))
    with pytest.raises(ActivityError, match="too large"):
        q.users(T0 - 3600, T0 + 7200, None)


def test_queries_ignore_days_beyond_the_retention(env: Env) -> None:
    _fill(env)
    later = T0 + 10 * 86400
    q = Query(env.data, ZONE, [Source(env.inst.name, 7)], now=later)
    assert q.users(T0 - 3600, later, None)["total"] == 0

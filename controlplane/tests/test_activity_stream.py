# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The collector streams a spool file (cold check 2026-11-25, M1): memory does not grow with the
file, a run cut short continues without counting twice, one failing file stops neither the other
files nor the other instances, and a file that keeps failing goes to quarantine."""

from __future__ import annotations

import json
import os
import random
import resource
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from test_activity import T0, ZONE, Env, _inst, line

from lmnsquid import activity


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _dump(env: Env, day: str = "2026-11-25") -> dict[str, Any]:
    db = env.db(day)
    q = {
        "act": "SELECT us.name, a.m, ho.name, a.n, a.b, a.x, a.c FROM act a "
        "JOIN users us ON us.id = a.u JOIN hosts ho ON ho.id = a.h ORDER BY 1, 2, 3",
        "uh": "SELECT us.name, hr, n, b, x, last FROM uh JOIN users us ON us.id = u ORDER BY 1, 2",
        "uhd": "SELECT us.name, ho.name, n, b, x, c, first, last FROM uhd "
        "JOIN users us ON us.id = u JOIN hosts ho ON ho.id = h ORDER BY 1, 2",
    }
    return {k: db.execute(v).fetchall() for k, v in q.items()}


def _traffic(seed: int, count: int) -> str:
    """Lines as squid writes them: CONNECTs with their side lines next to them (either order),
    refused CONNECTs, SNI categories behind allowed CONNECTs, blocked side lines alone."""
    rnd = random.Random(seed)
    out = []
    ts = T0
    for i in range(count):
        ts += rnd.choice((0, 0, 1, 2))
        user = f"s{rnd.randrange(4)}"
        host = f"h{rnd.randrange(6)}.example"
        kind = rnd.randrange(5)
        pair = []
        if kind == 0:
            pair = [line(ts, user, host, 200, "NONE_NONE", 0), line(ts, user, host)]
        elif kind == 1:
            pair = [
                line(ts, user, host, 200, "TCP_DENIED", 0),
                line(ts + 1, user, host, 403, "NONE_NONE", 30),
            ]
        elif kind == 2:
            pair = [line(ts, user, host, 200, "NONE_NONE", 0, cat="porn"), line(ts + 1, user, host)]
        elif kind == 3:
            pair = [line(ts, user, host, 403, "NONE_NONE", 10, cat="gambling")]
        else:
            pair = [line(ts, user, host, 200, "TCP_MISS", 500 + i)]
        if rnd.random() < 0.5:
            pair.reverse()
        out.extend(pair)
    return "".join(out)


@pytest.mark.parametrize("chunk", [1, 3, 7, 50])
def test_chunks_give_what_the_whole_file_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk: int
) -> None:
    """Side lines and their CONNECT lines across chunk boundaries pair as in one piece."""
    text = _traffic(7, 400)
    whole = Env(tmp_path / "whole")
    whole.put(text)
    monkeypatch.setattr(activity, "CHUNK_LINES", 10**9)
    c1 = whole.collect()
    streamed = Env(tmp_path / "streamed")
    streamed.put(text)
    monkeypatch.setattr(activity, "CHUNK_LINES", chunk)
    c2 = streamed.collect()
    a, b = _dump(streamed), _dump(whole)
    # every count the same; with several categories for one user and domain in one minute (or
    # one day), which of them is stored depends on the order of the lines, also across files:
    # it must be one of them
    assert [r[:6] for r in a["act"]] == [r[:6] for r in b["act"]]
    assert a["uh"] == b["uh"]
    assert [r[:5] + r[6:] for r in a["uhd"]] == [r[:5] + r[6:] for r in b["uhd"]]
    cats: dict[tuple[str, int, str], set[Any]] = {}
    for raw in text.splitlines():
        ts, user, host, *_r, cat = raw.split()
        cats.setdefault((user, int(ts) // 60, host), {None}).add(None if cat == "-" else cat)
    assert all(r[6] in cats[(r[0], r[1], r[2])] for r in a["act"])
    per_day = {(u, h): c for (u, _m, h), cs in cats.items() for c in cs}
    assert all(r[5] is None or (r[0], r[1]) in per_day for r in a["uhd"])
    assert (c2.lines, c2.used, c2.side, c2.broken) == (c1.lines, c1.used, c1.side, c1.broken)
    # and both equal the reference: aggregate() over all lines at once
    ref = activity.aggregate(
        [ln.encode() + b"\n" for ln in text.splitlines()],
        activity.DayMapper(ZONE),
        activity.Counters(),
        None,
        T0 + 3600,
    )
    rows = sum(r[0] for day in ref.values() for r in day.values())
    assert rows == whole.total()


def test_a_run_cut_short_counts_nothing_twice(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    text = _traffic(3, 300)
    env.put(text)
    monkeypatch.setattr(activity, "CHUNK_LINES", 40)
    real = activity.store_day
    calls = {"n": 0}

    def dies_on_the_fifth(*a: Any, **k: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 5:
            raise MemoryError("killed")
        return real(*a, **k)

    monkeypatch.setattr(activity, "store_day", dies_on_the_fifth)
    env.collect()
    monkeypatch.setattr(activity, "store_day", real)
    assert list(env.spool.glob("act-*")), "the file stays for the next run"
    env.collect()
    assert not list(env.spool.glob("act-*"))
    reference = Env(env.spool.parents[1] / "ref")
    reference.put(text)
    monkeypatch.setattr(activity, "CHUNK_LINES", 40)
    reference.collect()
    assert _dump(env) == _dump(reference)


def test_a_failing_file_stops_neither_files_nor_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    data, spool = str(tmp_path / "activity"), str(tmp_path / "spool")
    students = _inst(role="students", ad_group="students")
    teachers = _inst(role="teachers", ad_group="teachers")
    paths = activity.Paths(data, spool, ZONE)
    bad = activity.ensure_spool(spool, students.name) / f"act-{T0:010d}-bad00000-000001.log"
    bad.write_text(line(T0, "s1", "a.example"))
    good = activity.ensure_spool(spool, students.name) / f"act-{T0 + 1:010d}-ok000000-000002.log"
    good.write_text(line(T0, "s2", "b.example"))
    other = activity.ensure_spool(spool, teachers.name) / f"act-{T0:010d}-t0000000-000001.log"
    other.write_text(line(T0, "t1", "c.example"))
    real = activity._FileCollector.run

    def poisoned(self: Any, fh: Any) -> None:
        if self.source == bad.name:
            raise RuntimeError("poisoned")
        real(self, fh)

    monkeypatch.setattr(activity._FileCollector, "run", poisoned)
    caplog.set_level("INFO")
    for run in range(1, activity.MAX_ATTEMPTS + 1):
        res = activity.collect_all([students, teachers], paths, now=T0 + 3600)
        assert res[teachers.name].used == (1 if run == 1 else 0)
        assert bad.exists() and not good.exists()
    attempts = json.loads((Path(data) / students.name / activity.ATTEMPTS_FILE).read_text())
    assert attempts == {bad.name: activity.MAX_ATTEMPTS}
    activity.collect_all([students, teachers], paths, now=T0 + 3600)
    assert not bad.exists()
    assert activity.quarantined(data, students.name, spool) == [bad.name]
    assert activity.usage(data, spool, students.name)["quarantined"] == 1
    assert "moved to" in caplog.text and bad.name in caplog.text
    assert not (Path(data) / students.name / activity.ATTEMPTS_FILE).exists()
    # switching off with deletion removes the quarantine too (personal data)
    activity.delete_data(data, spool, students.name)
    assert activity.quarantined(data, students.name, spool) == []


def test_a_run_killed_by_a_file_counts_as_an_attempt(env: Env) -> None:
    """A file that kills the process (out of memory) is counted before it is read."""
    path = env.put(line(T0, "s1", "a.example"))
    target = Path(env.data) / env.inst.name
    target.mkdir(parents=True)
    (target / activity.ATTEMPTS_FILE).write_text(json.dumps({path.name: activity.MAX_ATTEMPTS}))
    env.collect()
    assert activity.quarantined(env.data, env.inst.name, env.spool_root) == [path.name]


def _big_file(path: Path, mib: int) -> int:
    """About ``mib`` MiB of lines of 2000 students on 3000 domains over 6 hours."""
    rnd = random.Random(1)
    lines = 0
    with open(path, "w") as fh:
        size = 0
        while size < mib * 1024 * 1024:
            chunk = []
            for _ in range(10_000):
                ts = T0 + rnd.randrange(6 * 3600)
                chunk.append(
                    f"{ts} s{rnd.randrange(2000)}@EX.LAN host{rnd.randrange(3000)}.lasttest.example"
                    f" 200 TCP_TUNNEL {rnd.randrange(100000)} -\n"
                )
            text = "".join(chunk)
            fh.write(text)
            size += len(text)
            lines += len(chunk)
    return lines


RUNNER = """
import resource, sys, time
from zoneinfo import ZoneInfo
from lmnsquid import activity
from test_activity import _inst
inst = _inst()
c = activity.collect_instance(inst, sys.argv[1], sys.argv[2], ZoneInfo("Europe/Berlin"), now=float(sys.argv[3]))
print(c.lines, c.used, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
"""


def test_memory_does_not_grow_with_the_file(tmp_path: Path) -> None:
    """A 24 MiB file (the collector before streaming: 409 MiB, over the unit's 256 MB) in a
    process of its own: peak RSS at most half the limit."""
    env = Env(tmp_path)
    expected = _big_file(env.spool / f"act-{T0:010d}-big00000-000001.log", 24)
    out = subprocess.run(
        [sys.executable, "-c", RUNNER, env.data, env.spool_root, str(T0 + 7 * 3600)],
        capture_output=True,
        text=True,
        cwd=Path(__file__).parent,
        env={"PYTHONPATH": f"{Path(__file__).parents[1]}:{Path(__file__).parent}"},
        timeout=600,
        check=True,
    )
    lines, used, peak_mib = (int(v) for v in out.stdout.split())
    assert lines == used == expected
    # alone 64 MiB, inside the whole suite about 100 MiB (cause not found); half the unit's
    # limit separates both from the collector before streaming (409 MiB for this file)
    assert peak_mib < 128, f"peak RSS {peak_mib} MiB"
    total = sum(
        sqlite3.connect(p).execute("SELECT sum(n) FROM act").fetchone()[0]
        for p in (Path(env.data) / env.inst.name).glob("*.sqlite")
    )
    assert total == expected
    _ = resource  # the runner measures in its own process


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
def test_an_unreadable_file_reaches_the_quarantine(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold recheck N3: under the unit, spool and data directory are separate mounts; moving a
    file the collector cannot read to the data directory meant copying it, which failed, and the
    counter started again. The quarantine is beside the spool now: a rename."""
    path = env.put(line(T0, "s1", "a.example"))
    path.chmod(0)
    for _ in range(activity.MAX_ATTEMPTS):
        env.collect()
    assert path.exists()
    # a move that fails keeps the counter; the next run moves it
    real = os.replace

    def fails_once(src: Any, dst: Any) -> None:
        monkeypatch.setattr(os, "replace", real)
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(os, "replace", fails_once)
    env.collect()
    assert path.exists() and activity.quarantined(env.data, env.inst.name, env.spool_root) == []
    env.collect()
    assert not path.exists()
    assert activity.quarantined(env.data, env.inst.name, env.spool_root) == [path.name]
    assert activity.usage(env.data, env.spool_root, env.inst.name)["quarantined"] == 1
    target = activity.quarantine_dir(env.spool_root, env.inst.name) / path.name
    assert target.exists()
    (target).chmod(0o600)


def test_a_collected_file_that_cannot_be_removed_is_no_loss(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold recheck N4: a file stored completely whose removal fails is not a failed attempt:
    never quarantined (the WebUI would report data as missing that are there), never counted
    twice."""
    path = env.put(line(T0, "s1", "a.example") + line(T0 + 1, "s2", "b.example"))

    real = activity._unlink

    def refuse(p: Any) -> None:
        if Path(p).parent == env.spool:  # the spool file, not the collector's own files
            raise PermissionError(13, "Permission denied", str(p))
        real(p)

    monkeypatch.setattr(activity, "_unlink", refuse)
    for _ in range(activity.MAX_ATTEMPTS + 2):
        env.collect()
    assert path.exists()
    assert activity.quarantined(env.data, env.inst.name, env.spool_root) == []
    assert env.total() == 2

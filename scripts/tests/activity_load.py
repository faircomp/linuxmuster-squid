#!/usr/bin/env python3
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic load for the activity log (ADR-023): collector time and memory, day file size,
query times. Not part of run.sh (minutes of CPU); the numbers go into docs/operations.md.

    .venv/bin/python scripts/tests/activity_load.py [--users 1000] [--days 7] [--rate 8] [--work DIR]

Model per school day: every user is online from 8:00 to 16:00, active in 70 % of the minutes
with on average ``--rate`` requests per active minute over 1-6 domains from a personal pool of
120 domains (Zipf over 30 000 domains); 2 % of the requests are blocked. The lines go into
30-second spool files as the receiver writes them; every day is collected as a backlog in a
child process (its peak RSS is the collector's memory), the last day also as single 30-second
runs (what the timer does).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import random
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controlplane"))

from lmnsquid import activity
from lmnsquid.activity_query import Query, Source
from lmnsquid.models import Instance

ZONE = ZoneInfo("Europe/Berlin")
NAME = "default-school-students"
HOSTS = 30_000


def instance(retention: int) -> Instance:
    return Instance(
        school="default-school",
        role="students",
        ad_group="students",
        realm="EX.LAN",
        visible_hostname="proxy.example.lan",
        keytab_secret="proxy.keytab",
        image="ghcr.io/x/y:1",
        activity_log_enabled=True,
        activity_ack_by="load",
        activity_ack_at="now",
        activity_retention_days=retention,
    )


def zipf_hosts(rng: random.Random) -> list[str]:
    weights = [1.0 / (i + 1) for i in range(HOSTS)]
    names = [f"h{i}.example{i % 97}.org" for i in range(HOSTS)]
    return rng.choices(names, weights=weights, k=120)


def generate_day(
    spool: Path, day: datetime.date, users: int, rate: float, seed: int
) -> int:
    rng = random.Random(seed)
    pools = [zipf_hosts(rng) for _ in range(users)]
    start = int(datetime.datetime.combine(day, datetime.time(8, 0), ZONE).timestamp())
    lines = 0
    for window in range(8 * 120):  # 30-second files
        t0 = start + window * 30
        out: list[str] = []
        for u in range(users):
            if rng.random() > 0.7:
                continue
            n = max(1, int(rng.expovariate(1 / (rate / 2))))
            hosts = rng.sample(pools[u], k=min(len(pools[u]), rng.randint(1, 3)))
            for _ in range(n):
                host = rng.choice(hosts)
                blocked = rng.random() < 0.02
                status, sq, cat = (
                    ("403", "TCP_DENIED", "ads")
                    if blocked
                    else ("200", "TCP_TUNNEL", "-")
                )
                out.append(
                    f"{t0 + rng.randrange(30)} schueler{u:04d}@EX.LAN {host} {status} {sq} "
                    f"{rng.randrange(200, 90000)} {cat}\n"
                )
        lines += len(out)
        (spool / f"act-{t0:010d}-load{seed:04d}-{window:06d}.log").write_text(
            "".join(out)
        )
    return lines


def collect_child(
    data: str, spool_root: str, retention: int, now: float
) -> dict[str, float]:
    code = (
        "import sys, time, json, resource\n"
        f"sys.path.insert(0, {str(ROOT / 'controlplane')!r})\n"
        "from zoneinfo import ZoneInfo\n"
        "from lmnsquid import activity\n"
        "sys.path.insert(0, " + repr(str(Path(__file__).parent)) + ")\n"
        "import activity_load as L\n"
        "t = time.monotonic()\n"
        f"c = activity.collect_instance(L.instance({retention}), {data!r}, {spool_root!r}, "
        f"ZoneInfo('Europe/Berlin'), now={now})\n"
        "print(json.dumps({'seconds': time.monotonic() - t, 'lines': c.lines, 'rows': c.rows, "
        "'files': c.files, 'maxrss_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024}))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def timed(fn, repeat: int = 3) -> tuple[float, object]:  # type: ignore[no-untyped-def]
    best = float("inf")
    result = None
    for _ in range(repeat):
        t = time.perf_counter()
        result = fn()
        best = min(best, time.perf_counter() - t)
    return best, result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--users", type=int, default=1000)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--rate", type=float, default=8.0)
    parser.add_argument("--work", default="")
    args = parser.parse_args()
    work = Path(args.work or tempfile.mkdtemp(prefix="activity-load-"))
    data, spool_root = str(work / "data"), str(work / "spool")
    spool = activity.ensure_spool(spool_root, NAME)
    os.chmod(spool, 0o700)  # the load script writes as the owner
    today = datetime.date(2026, 11, 27)
    now = datetime.datetime.combine(today, datetime.time(16, 5), ZONE).timestamp()
    report: dict[str, object] = {
        "users": args.users,
        "days": args.days,
        "rate": args.rate,
    }
    per_day = []
    for i in range(args.days):
        day = today - datetime.timedelta(days=args.days - 1 - i)
        t = time.monotonic()
        lines = generate_day(spool, day, args.users, args.rate, seed=i)
        gen = time.monotonic() - t
        if i < args.days - 1:
            res = collect_child(data, spool_root, 365, now)
        else:
            # the last day also as the timer sees it: single 30-second files around noon
            hold = work / "hold"
            hold.mkdir()
            for f in sorted(spool.iterdir()):
                f.rename(hold / f.name)
            single = []
            for f in sorted(hold.iterdir())[480:485]:
                f.rename(spool / f.name)
                single.append(collect_child(data, spool_root, 365, now))
            for f in hold.iterdir():
                f.rename(spool / f.name)
            hold.rmdir()
            res = collect_child(data, spool_root, 365, now)
            report["single_run"] = single
        path = Path(data) / NAME / activity.day_name(day)
        size = path.stat().st_size + (
            Path(f"{path}-wal").stat().st_size if Path(f"{path}-wal").exists() else 0
        )
        per_day.append(
            {
                "day": day.isoformat(),
                "lines": lines,
                "generate_s": round(gen, 1),
                **{
                    k: round(v, 2) if isinstance(v, float) else v
                    for k, v in res.items()
                },
                "file_mib": round(size / 1048576, 1),
            }
        )
        print(json.dumps(per_day[-1]), flush=True)
    report["per_day"] = per_day

    q = Query(data, ZONE, [Source(NAME, 365)], now=now)
    day_start = int(
        datetime.datetime.combine(today, datetime.time(0, 0), ZONE).timestamp()
    )
    week_start = int(
        datetime.datetime.combine(
            today - datetime.timedelta(days=6), datetime.time(0, 0), ZONE
        ).timestamp()
    )
    lesson = (
        int(datetime.datetime.combine(today, datetime.time(9, 0), ZONE).timestamp()),
        int(datetime.datetime.combine(today, datetime.time(10, 30), ZONE).timestamp()),
    )
    klass = [f"schueler{u:04d}" for u in range(30)]
    end = int(now) + 60
    queries = {
        "class_overview_today (30 users)": lambda: q.users(day_start, end, klass),
        "class_overview_lesson_90min (30 users)": lambda: q.users(*lesson, klass),
        "class_overview_7d (30 users)": lambda: q.users(week_start, end, klass),
        "timeline_student_7d_hour": lambda: q.timeline(
            "schueler0007", week_start, end, "hour"
        ),
        "timeline_student_1h_minute": lambda: q.timeline(
            "schueler0007", lesson[0], lesson[0] + 3600, "minute"
        ),
        "timeline_student_day_minute": lambda: q.timeline(
            "schueler0007", day_start, end, "minute", limit=5000
        ),
        "top_domains_class_today": lambda: q.domains(day_start, end, klass),
        "top_domains_class_lesson": lambda: q.domains(*lesson, klass),
        "search_domain_class_7d": lambda: q.search(
            "example3.org", week_start, end, klass
        ),
        "overview_all_users_today (school admin)": lambda: q.users(
            day_start, end, None
        ),
        "overview_all_users_7d (school admin)": lambda: q.users(week_start, end, None),
        "top_domains_all_today": lambda: q.domains(day_start, end, None),
        "search_domain_all_today": lambda: q.search(
            "h5.example5.org", day_start, end, None
        ),
        "export_class_day_rows": lambda: sum(
            1 for _ in q.export(day_start, end, klass)
        ),
    }
    times = {}
    for label, fn in queries.items():
        seconds, result = timed(fn)
        size = result if isinstance(result, int) else (result or {}).get("total")  # type: ignore[union-attr]
        times[label] = {"seconds": round(seconds, 3), "total": size}
        print(label, times[label], flush=True)
    report["queries"] = times
    total = sum(f.stat().st_size for f in (Path(data) / NAME).iterdir())
    report["data_mib"] = round(total / 1048576, 1)
    report["maxrss_self_mib"] = round(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
    )
    print(json.dumps(report, indent=1))
    if not args.work:
        shutil.rmtree(work)
    return 0


if __name__ == "__main__":
    sys.exit(main())

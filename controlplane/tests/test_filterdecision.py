# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The filter decision (ADR-022): order exam -> exceptions -> protected -> categories, schedules,
fail-closed, and that the image's copy is the control plane's module byte for byte."""

from __future__ import annotations

import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import make_catalog

from lmnsquid import filterdecision as fd

ROOT = Path(__file__).resolve().parents[2]


def test_image_copy_is_identical() -> None:
    # The helper in the container must decide exactly what "why is X blocked?" explains.
    assert (ROOT / "image" / "lmn_filterdecision.py").read_bytes() == (
        ROOT / "controlplane" / "lmnsquid" / "filterdecision.py"
    ).read_bytes()


@pytest.fixture
def catalog(tmp_path: Path) -> fd.Catalog:
    current = make_catalog(
        tmp_path / "catalog",
        {
            "porn": ["adult.example", "deep.sub.mixed.example"],
            "ads": ["ads.example", "adult.example"],
            "social": ["social.example"],
            "telemetry_microsoft": ["v10.events.data.microsoft.com"],
        },
    )
    (tmp_path / "catalog" / "protected.domains").write_text("microsoft.com\n")
    fd.PROTECTED_FILE = str(tmp_path / "catalog" / "protected.domains")
    cat = fd.Catalog(str(current))
    yield cat
    cat.close()
    fd.PROTECTED_FILE = None


def _policy(**kw: object) -> fd.Policy:
    data = {"format": 1, "categories": ["porn"], "fail_closed": ["porn"], "timezone": "UTC"}
    data.update(kw)
    return fd.Policy.from_dict(data, frozenset(kw.pop("_allowed", ())))  # type: ignore[arg-type]


NOW = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()  # Tue


def test_suffixes_and_host_normalisation() -> None:
    assert fd.suffixes("a.b.c") == ["a.b.c", "b.c", "c"]
    assert fd.host_of(" WWW.Example.ORG. ") == "www.example.org"
    assert fd.host_of("-") == ""
    assert fd.host_of("[2001:db8::1]") == "2001:db8::1"


def test_category_matches_domain_and_subdomains(catalog: fd.Catalog) -> None:
    policy = _policy()
    hit = fd.decide("www.adult.example", policy, catalog, NOW)
    assert (hit.decision, hit.category, hit.entry) == ("category", "porn", "adult.example")
    assert fd.decide("x.deep.sub.mixed.example", policy, catalog, NOW).blocked
    assert not fd.decide("sub.mixed.example", policy, catalog, NOW).blocked
    assert not fd.decide("notadult.example", policy, catalog, NOW).blocked
    # a category the instance does not use blocks nothing
    assert not fd.decide("social.example", policy, catalog, NOW).blocked


def test_first_active_category_in_the_instance_order_is_reported(catalog: fd.Catalog) -> None:
    policy = _policy(categories=["ads", "porn"])
    assert fd.decide("adult.example", policy, catalog, NOW).category == "ads"


def test_exception_beats_category_but_not_exam(catalog: fd.Catalog) -> None:
    policy = fd.Policy.from_dict(
        {"format": 1, "categories": ["porn"], "timezone": "UTC"}, frozenset({"adult.example"})
    )
    assert fd.decide("www.adult.example", policy, catalog, NOW).decision == "exception"
    exam = fd.Policy.from_dict(
        {
            "format": 1,
            "categories": ["porn"],
            "timezone": "UTC",
            "exam": {"until": NOW + 60, "allowed": ["school.lan"]},
        },
        frozenset({"adult.example", "wiki.example"}),
    )
    assert fd.decide("wiki.example", exam, catalog, NOW).decision == "exam"
    assert fd.decide("moodle.school.lan", exam, catalog, NOW).decision == "exam_allowed"


def test_exam_ends_by_itself(catalog: fd.Catalog) -> None:
    exam = _policy(exam={"until": NOW + 60, "allowed": []})
    assert fd.decide("example.org", exam, catalog, NOW).decision == "exam"
    assert not fd.decide("example.org", exam, catalog, NOW + 61).blocked


def test_protected_list_beats_categories(catalog: fd.Catalog) -> None:
    policy = _policy(categories=["telemetry_microsoft"], fail_closed=[])
    verdict = fd.decide("v10.events.data.microsoft.com", policy, catalog, NOW)
    assert (verdict.decision, verdict.entry) == ("protected", "microsoft.com")


def test_fail_closed_only_for_fail_closed_categories() -> None:
    closed = _policy(categories=["porn", "ads"])
    verdict = fd.decide("example.org", closed, None, NOW, "missing")
    assert (verdict.decision, verdict.category) == ("catalog_unavailable", "porn")
    opened = _policy(categories=["ads"], fail_closed=["porn"])
    assert not fd.decide("example.org", opened, None, NOW, "missing").blocked
    # exceptions still pass while closed
    allowed = fd.Policy.from_dict(
        {"format": 1, "categories": ["porn"], "fail_closed": ["porn"]}, frozenset({"ok.example"})
    )
    assert fd.decide("ok.example", allowed, None, NOW).decision == "exception"


def test_no_filter_json_means_no_filter(tmp_path: Path) -> None:
    policy = fd.Policy.load(str(tmp_path / "filter.json"), str(tmp_path / "allowed.domains"))
    assert not fd.decide("anything.example", policy, None, NOW).blocked


def test_broken_filter_json_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "filter.json").write_text("{not json")
    policy = fd.Policy.load(str(tmp_path / "filter.json"), str(tmp_path / "allowed.domains"))
    assert policy.broken
    assert fd.decide("anything.example", policy, None, NOW).blocked
    (tmp_path / "filter.json").write_text('{"format": 99}')
    assert fd.Policy.load(str(tmp_path / "filter.json"), "").broken


def test_schedule_windows_in_local_time(catalog: fd.Catalog) -> None:
    policy = _policy(
        categories=["social"],
        timezone="Europe/Berlin",
        schedules={"social": [{"days": ["mo", "tu"], "start": "07:45", "end": "13:15"}]},
    )
    tue = datetime.datetime(2026, 11, 24, tzinfo=ZoneInfo("Europe/Berlin"))
    at = lambda h, m: (tue + datetime.timedelta(hours=h, minutes=m)).timestamp()  # noqa: E731
    assert fd.decide("social.example", policy, catalog, at(7, 45)).blocked
    assert fd.decide("social.example", policy, catalog, at(13, 14)).blocked
    assert not fd.decide("social.example", policy, catalog, at(13, 15)).blocked
    assert not fd.decide("social.example", policy, catalog, at(7, 44)).blocked
    wed = at(24 + 9, 0)
    assert not fd.decide("social.example", policy, catalog, wed).blocked


def test_unknown_timezone_falls_back_to_utc(catalog: fd.Catalog) -> None:
    policy = _policy(
        categories=["social"],
        timezone="Mars/Olympus",
        schedules={"social": [{"days": list(fd.DAYS), "start": "00:00", "end": "24:00"}]},
    )
    assert fd.decide("social.example", policy, catalog, NOW).blocked


def test_catalog_refuses_another_format(tmp_path: Path) -> None:
    current = make_catalog(tmp_path / "c", {"ads": ["a.example"]})
    import sqlite3

    db = sqlite3.connect(current)
    db.execute("UPDATE meta SET v='2' WHERE k='format'")
    db.commit()
    db.close()
    with pytest.raises(ValueError):
        fd.Catalog(str(current))

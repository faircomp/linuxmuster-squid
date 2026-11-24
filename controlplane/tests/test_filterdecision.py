# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The filter decision (ADR-022): order exceptions -> protected -> categories (variants, own), schedules,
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


def test_exception_beats_category(catalog: fd.Catalog) -> None:
    policy = fd.Policy.from_dict(
        {"format": 1, "categories": ["porn"], "timezone": "UTC"}, frozenset({"adult.example"})
    )
    assert fd.decide("www.adult.example", policy, catalog, NOW).decision == "exception"


def test_exam_data_of_an_older_build_is_ignored(catalog: fd.Catalog) -> None:
    policy = _policy(exam={"until": NOW + 600, "allowed": ["school.lan"]})
    assert not fd.decide("wiki.example", policy, catalog, NOW).blocked
    assert fd.decide("adult.example", policy, catalog, NOW).blocked


def test_variants_choose_the_sources(tmp_path: Path) -> None:
    """A category with variants: the default uses its sources, another variant others; a
    source no variant names (the admin's own) counts in every variant."""
    from lmnsquid import catalog as cm

    config = cm.load_config()
    work = tmp_path / "w"
    work.mkdir()
    inputs = []
    for src_id, names in {
        "hagezi-light": ["light.example"],
        "hagezi-pro": ["pro.example"],
        "own-extra": ["own.example"],
    }.items():
        path = work / f"{src_id}.txt"
        path.write_text("".join(f"{n}\n" for n in names))
        src = {
            "id": src_id,
            "name": src_id,
            "license": "x",
            "format": "domains",
            "category": "ads",
            "path": str(path),
        }
        inputs.append((src, str(path)))
    target = work / "c.sqlite"
    cm.build_file(config, inputs, target, work)
    cat = fd.Catalog(str(target))
    try:
        light = fd.Policy.from_dict({"format": 1, "categories": ["ads"]}, frozenset())
        pro = fd.Policy.from_dict(
            {"format": 1, "categories": ["ads"], "variants": {"ads": "pro"}}, frozenset()
        )
        assert fd.decide("light.example", light, cat, NOW).blocked
        assert not fd.decide("pro.example", light, cat, NOW).blocked
        assert fd.decide("pro.example", pro, cat, NOW).blocked
        assert not fd.decide("light.example", pro, cat, NOW).blocked
        for policy in (light, pro):
            assert fd.decide("own.example", policy, cat, NOW).blocked
        unknown = fd.Policy.from_dict(
            {"format": 1, "categories": ["ads"], "variants": {"ads": "nope"}}, frozenset()
        )
        assert fd.decide("light.example", unknown, cat, NOW).blocked  # falls back to default
    finally:
        cat.close()


def test_own_categories_from_the_custom_lists(tmp_path: Path) -> None:
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "own_lessons.domains").write_text("game.example\n")
    (custom / "categories.json").write_text('{"own_lessons": "Unterrichtsstörer"}')
    lists, labels = fd.read_custom(str(custom))
    assert lists == {"own_lessons": frozenset({"game.example"})}
    assert labels["own_lessons"] == "Unterrichtsstörer"
    policy = _policy(categories=["own_lessons"], fail_closed=[])
    hit = fd.decide("www.game.example", policy, None, NOW, "no catalog", lists)
    assert (hit.decision, hit.category, hit.entry) == ("category", "own_lessons", "game.example")
    assert not fd.decide("other.example", policy, None, NOW, "no catalog", lists).blocked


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
    db.execute("UPDATE meta SET v='1' WHERE k='format'")
    db.commit()
    db.close()
    with pytest.raises(ValueError):
        fd.Catalog(str(current))


def test_schedules_follow_daylight_saving_time(catalog: fd.Catalog) -> None:
    """07:45-13:15 Berlin is 06:45 UTC in winter and 05:45 UTC in summer (2027-03-28)."""
    policy = _policy(
        categories=["social"],
        fail_closed=[],
        timezone="Europe/Berlin",
        schedules={"social": [{"days": list(fd.DAYS), "start": "07:45", "end": "13:15"}]},
    )
    utc = datetime.timezone.utc
    friday_winter = datetime.datetime(2027, 3, 26, 6, 50, tzinfo=utc).timestamp()  # 07:50 CET
    friday_early = datetime.datetime(2027, 3, 26, 5, 50, tzinfo=utc).timestamp()  # 06:50 CET
    monday_summer = datetime.datetime(2027, 3, 29, 5, 50, tzinfo=utc).timestamp()  # 07:50 CEST
    monday_late = datetime.datetime(2027, 3, 29, 11, 20, tzinfo=utc).timestamp()  # 13:20 CEST
    assert fd.decide("social.example", policy, catalog, friday_winter).blocked
    assert not fd.decide("social.example", policy, catalog, friday_early).blocked
    assert fd.decide("social.example", policy, catalog, monday_summer).blocked
    assert not fd.decide("social.example", policy, catalog, monday_late).blocked

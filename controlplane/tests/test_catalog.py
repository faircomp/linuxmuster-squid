# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Catalog builder (ADR-022): list formats, streaming build, size floors, atomic publish,
the update run with its fallbacks, status and the protected list."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tarfile
import time
import tracemalloc
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import make_catalog

from lmnsquid import catalog as cm
from lmnsquid import filterdecision as fd


# ---------------------------------------------------------------- formats / normalisation
@pytest.mark.parametrize(
    ("line", "fmt", "expected"),
    [
        ("example.org", "domains", "example.org"),
        ("  Example.ORG.  ", "domains", "example.org"),
        (".example.org", "domains", "example.org"),
        ("*.example.org", "domains", "example.org"),
        ("0.0.0.0 ads.example.org", "domains", "ads.example.org"),
        ("127.0.0.1 ads.example.org # comment", "domains", "ads.example.org"),
        ("||ads.example.org^", "domains", "ads.example.org"),
        ("# comment", "domains", None),
        ("", "domains", None),
        ("10.0.0.1", "domains", None),  # IP addresses are dropped
        ("com", "domains", None),  # a single label would block a whole TLD
        ("müller.de", "domains", "xn--mller-kva.de"),
        ("bad_name!.org", "domains", None),
        ("||tracker.example^", "adblock", "tracker.example"),
        ("||tracker.example^$third-party", "adblock", "tracker.example"),
        ("@@||allowed.example^", "adblock", None),
        ("||path.example/ads^", "adblock", None),
        ("example.org##.ad", "adblock", None),
        ("bad.example CNAME .", "rpz", "bad.example"),
        ("*.bad.example CNAME .", "rpz", "bad.example"),
        ("bad.example 300 CNAME .", "rpz", "bad.example"),
        ("$TTL 300", "rpz", None),
        ("ok.example CNAME rpz-passthru.", "rpz", None),
    ],
)
def test_parse_line(line: str, fmt: str, expected: str | None) -> None:
    assert cm.parse_line(line, fmt) == expected


def _ut1_tar(path: Path, categories: dict[str, list[str]]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for cat, names in categories.items():
            data = "".join(f"{n}\n" for n in names).encode()
            info = tarfile.TarInfo(f"blacklists/{cat}/domains")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            urls = tarfile.TarInfo(f"blacklists/{cat}/urls")
            urls.size = 4
            tar.addfile(urls, io.BytesIO(b"x/y\n"))
        link = tarfile.TarInfo("blacklists/porn")
        link.type = tarfile.SYMTYPE
        link.linkname = "adult"
        tar.addfile(link)


def test_ut1_archive_maps_categories_and_skips_symlinks_and_urls(tmp_path: Path) -> None:
    _ut1_tar(
        tmp_path / "ut1.tgz",
        {"adult": ["a.example", "b.example"], "games": ["g.example"], "jobsearch": ["j.example"]},
    )
    src = {"format": "ut1-tar", "map": {"adult": "porn", "games": "games"}}
    got = sorted(cm.iter_source(src, str(tmp_path / "ut1.tgz")))
    assert got == [("a.example", "porn"), ("b.example", "porn"), ("g.example", "games")]


# ---------------------------------------------------------------- configuration
def test_packaged_config_is_valid_and_complete() -> None:
    config = cm.load_config()
    ids = config.category_ids
    for wanted in (
        "porn",
        "gambling",
        "violence",
        "drugs",
        "dating",
        "security",
        "vpn_proxy",
        "doh",
        "nosafesearch",
        "ads",
        "telemetry_microsoft",
        "social",
        "games",
        "chat",
        "streaming",
        "warez",
        "ai",
        "cheating",
    ):
        assert wanted in ids
    assert config.fail_closed == {"porn", "gambling", "violence", "drugs", "dating"}
    # not offered: "DO NOT USE", allow lists and those whose block harms (research 2.1, 7)
    ut1 = next(s for s in config.sources if s["id"] == "ut1")
    for never in (
        "examen_pix",
        "tricheur_pix",
        "update",
        "liste_blanche",
        "liste_bu",
        "child",
        "educational_games",
        "jobsearch",
        "webmail",
        "remote-control",
        "shortener",
        "bank",
        "press",
        "radio",
        "translation",
        "sexual_education",
        "cleaning",
        "webhosting",
    ):
        assert never not in ut1["map"]
    # the remaining UT1 categories are offered as experts, with a warning where the research
    # sees false positives
    assert config.category("mixed_adult")["group"] == "expert"
    assert config.category("mixed_adult")["warning"]
    for profile in ("students", "primary", "teachers", "staff", "guests"):
        assert set(config.profiles[profile]["categories"]) <= set(ids)
        assert config.profiles[profile]["label"]
    licences = {s["license"] for s in config.sources}
    assert licences >= {"CC BY-SA 4.0", "GPL-3.0", "MIT", "Unlicense"}
    for cat in config.categories:
        assert cat.get("description") is not None, cat["id"]
        variants = cat.get("variants") or []
        if variants:
            assert sum(1 for v in variants if v.get("default")) == 1, cat["id"]
            for v in variants:
                assert set(v["sources"]) <= {s["id"] for s in config.sources}, (cat["id"], v)
    # strict levels carry a warning
    ads = {v["id"]: v for v in config.category("ads")["variants"]}
    assert ads["light"]["default"] and ads["pro"]["warning"] and ads["proplus"]["warning"]
    assert config.sources_for("ads") == ["hagezi-light"]
    assert config.sources_for("ads", "pro") == ["hagezi-pro"]


def test_only_needed_sources_are_downloaded() -> None:
    config = cm.load_config()
    base = set(cm.needed_sources(config, []))
    assert {"ut1", "hagezi-light", "hagezi-tif-medium", "hagezi-nsfw"} <= base
    # stricter variants and expert categories only once an instance uses them
    assert not {"hagezi-pro", "hagezi-tif-full", "hagezi-spam-tlds", "sw-adult"} & base
    used = set(
        cm.needed_sources(
            config,
            [
                {"categories": ["ads", "abused_tlds"], "variants": {"ads": "pro"}},
            ],
        )
    )
    assert {"hagezi-pro", "hagezi-spam-tlds"} <= used
    # an admin's own source is always fetched
    config.sources.append({"id": "own-x", "origin": "custom", "category": "ads"})
    assert "own-x" in cm.needed_sources(config, [])


def test_admin_config_adds_replaces_and_disables_sources(tmp_path: Path) -> None:
    admin = tmp_path / "catalog.yml"
    admin.write_text(
        yaml.safe_dump(
            {
                "disable_sources": ["hagezi-light"],
                "sources": [
                    {
                        "id": "own",
                        "name": "Own",
                        "license": "CC0",
                        "path": "/x.domains",
                        "format": "domains",
                        "category": "games",
                    }
                ],
                "categories": [{"id": "games", "label": "Computerspiele"}],
            }
        )
    )
    config = cm.load_config(str(admin))
    ids = [s["id"] for s in config.sources]
    assert "hagezi-light" not in ids and "own" in ids
    assert config.category("games")["label"] == "Computerspiele"


@pytest.mark.parametrize(
    "bad",
    [
        {
            "sources": [
                {
                    "id": "x",
                    "name": "X",
                    "license": "?",
                    "url": "http://plain.example/x",
                    "format": "domains",
                    "category": "ads",
                }
            ]
        },
        {
            "sources": [
                {
                    "id": "x",
                    "name": "X",
                    "license": "?",
                    "path": "/x",
                    "format": "domains",
                    "category": "nope",
                }
            ]
        },
        {
            "sources": [
                {
                    "id": "x",
                    "name": "X",
                    "license": "?",
                    "path": "/x",
                    "format": "csv",
                    "category": "ads",
                }
            ]
        },
        {
            "sources": [
                {
                    "id": "../x",
                    "name": "X",
                    "license": "?",
                    "path": "/x",
                    "format": "domains",
                    "category": "ads",
                }
            ]
        },
    ],
)
def test_admin_config_is_validated(tmp_path: Path, bad: dict[str, Any]) -> None:
    admin = tmp_path / "catalog.yml"
    admin.write_text(yaml.safe_dump(bad))
    with pytest.raises(cm.CatalogError):
        cm.load_config(str(admin))


# ---------------------------------------------------------------- building
def test_build_merges_sources_and_categories(tmp_path: Path) -> None:
    current = make_catalog(
        tmp_path / "cat",
        {"porn": ["a.example", "b.example", "a.example"], "ads": ["a.example", "c.example"]},
    )
    cat = fd.Catalog(str(current))
    try:
        fmask, hits = cat.lookup("www.a.example")
        assert fmask & cat.mask("porn") and fmask & cat.mask("ads")
        assert set(hits) == {"a.example"}
        feeds = {c: n for _s, c, n in cat.db.execute("SELECT source, category, count FROM feeds")}
        assert feeds == {"porn": 2, "ads": 2}
        assert cat.mask("games") == 0
        assert cat.db.execute("SELECT count(*) FROM d").fetchone()[0] == 3
    finally:
        cat.close()
    assert oct(os.stat(current).st_mode & 0o777) == "0o644"


def test_build_streams_instead_of_holding_the_lists(tmp_path: Path) -> None:
    # 300 000 entries: a dict of them alone needs ~40 MB; the streaming build stays far below.
    names = [f"host{i}.example{i % 1000}.org" for i in range(300_000)]
    tracemalloc.start()
    make_catalog(tmp_path / "cat", {"porn": names}, work=tmp_path / "work")
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 15 * 1024 * 1024, peak


def test_min_entries_refuses_a_short_source(tmp_path: Path) -> None:
    config = cm.load_config()
    path = tmp_path / "few.domains"
    path.write_text("a.example\n")
    src = {
        "id": "few",
        "name": "Few",
        "license": "?",
        "format": "domains",
        "category": "ads",
        "path": str(path),
        "min_entries": 5,
    }
    with pytest.raises(cm.CatalogError, match="min_entries"):
        cm.build_file(config, [(src, str(path))], tmp_path / "x.sqlite", tmp_path)


def test_shrink_check() -> None:
    cm.check_shrink({"ut1/porn": 600}, {"ut1/porn": 1000})
    cm.check_shrink({"ut1/ai": 10}, {"ut1/ai": 90})  # small feeds may move freely
    with pytest.raises(cm.CatalogError, match="shrink"):
        cm.check_shrink({"ut1/porn": 499}, {"ut1/porn": 1000})
    # a feed nobody uses any more is not built: that is no shrink
    cm.check_shrink({}, {"hagezi-pro/ads": 1000})


def test_publish_switches_atomically_and_keeps_one_previous(tmp_path: Path) -> None:
    catalog_dir = tmp_path / "cat"
    for i in range(3):
        make_catalog(catalog_dir, {"ads": [f"v{i}.example"]})
        time.sleep(1.05)  # file names carry the second
    versions = sorted(p.name for p in catalog_dir.glob("catalog-*.sqlite"))
    assert len(versions) == 2
    assert os.readlink(catalog_dir / cm.CURRENT) == versions[-1]
    cat = fd.Catalog(str(catalog_dir / cm.CURRENT))
    assert cat.lookup("v2.example")[0]
    cat.close()


# ---------------------------------------------------------------- the update run
def _paths(tmp_path: Path, admin: dict[str, Any] | None = None) -> cm.Paths:
    admin_file = tmp_path / "catalog.yml"
    if admin is not None:
        admin_file.write_text(yaml.safe_dump(admin))
    return cm.Paths(
        tmp_path / "catalog",
        tmp_path / "cache",
        str(admin_file),
        str(tmp_path / "protected.domains"),
    )


def _local_sources(tmp_path: Path, n: int) -> dict[str, Any]:
    """An admin config whose only sources are local files (no network in tests)."""
    from lmnsquid.catalog import load_config

    lists = tmp_path / "lists"
    lists.mkdir(exist_ok=True)
    (lists / "p.domains").write_text("".join(f"p{i}.example\n" for i in range(n)))
    return {
        "disable_sources": [s["id"] for s in load_config().sources],
        "sources": [
            {
                "id": "local-p",
                "name": "Local",
                "license": "CC0",
                "path": str(lists / "p.domains"),
                "format": "domains",
                "category": "porn",
            }
        ],
    }


def test_update_builds_publishes_and_reports(tmp_path: Path) -> None:
    paths = _paths(tmp_path, _local_sources(tmp_path, 300))
    (tmp_path / "protected.domains").write_text("own-school.example\n")
    result = cm.update(paths)
    assert result["state"] == "ok", result
    assert result["categories"]["porn"] == 300
    assert result["peak_rss_kib"] > 0
    info = cm.status(paths, cm.load_config(paths.admin_config))
    assert info["available"] and not info["old"] and info["domains"] == 300
    assert info["last_run"]["state"] == "ok"
    porn = next(c for c in info["categories"] if c["id"] == "porn")
    assert porn["count"] == 300
    variant = porn["variants"][0]
    assert variant["default"] and variant["sources"][-1]["license"] == "CC0"
    assert variant["sources"][-1]["in_catalog"] and variant["sources"][-1]["count"] == 300
    assert porn["description"] and porn["examples"] and porn["fail_closed"]
    expert = next(c for c in info["categories"] if c["id"] == "abused_tlds")
    assert expert["expert"] and expert["warning"]
    protected = (paths.catalog_dir / "protected.domains").read_text().split()
    assert "own-school.example" in protected and "windowsupdate.com" in protected


def test_failed_update_keeps_the_active_catalog(tmp_path: Path) -> None:
    paths = _paths(tmp_path, _local_sources(tmp_path, 300))
    assert cm.update(paths)["state"] == "ok"
    first = os.readlink(paths.catalog_dir / cm.CURRENT)
    _paths(tmp_path, _local_sources(tmp_path, 100))  # shrinks by two thirds
    result = cm.update(paths)
    assert result["state"] == "failed" and "shrink" in result["error"]
    assert os.readlink(paths.catalog_dir / cm.CURRENT) == first
    info = cm.status(paths)
    assert info["available"] and info["last_run"]["state"] == "failed"
    assert info["last_run"]["last_success"]


def test_one_build_at_a_time(tmp_path: Path) -> None:
    paths = _paths(tmp_path, _local_sources(tmp_path, 10))
    with cm.build_lock(paths.cache_dir):
        assert cm.is_building(paths.cache_dir)
        with pytest.raises(cm.Busy):
            cm.update(paths)
    assert not cm.is_building(paths.cache_dir)


def test_status_without_catalog_and_with_a_stale_run(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.cache_dir.mkdir()
    (paths.cache_dir / cm.STATUS).write_text(json.dumps({"state": "running"}))
    info = cm.status(paths, cm.load_config())
    assert not info["available"] and info["error"] == "no catalog yet"
    assert info["last_run"]["state"] == "failed"  # running, but nobody holds the lock
    assert info["sources"] and info["categories"]


def test_status_marks_an_old_catalog(tmp_path: Path) -> None:
    current = make_catalog(tmp_path / "catalog", {"ads": ["a.example"]})
    db = sqlite3.connect(os.path.realpath(current))
    db.execute("UPDATE meta SET v=? WHERE k='built'", (str(time.time() - 8 * 86400),))
    db.commit()
    db.close()
    info = cm.status(_paths(tmp_path))
    assert info["old"] and info["age_days"] > 7


def test_broken_catalog_is_reported(tmp_path: Path) -> None:
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "current.sqlite").write_text("garbage")
    info = cm.status(_paths(tmp_path))
    assert not info["available"] and "unusable" in info["error"]


def test_catalog_needed(tmp_path: Path) -> None:
    lists, catalog_dir = tmp_path / "lists", tmp_path / "catalog"
    (lists / "s-students").mkdir(parents=True)
    assert not cm.catalog_needed(lists, catalog_dir)
    (lists / "s-students" / "filter.json").write_text('{"categories": []}')
    assert not cm.catalog_needed(lists, catalog_dir)
    (lists / "s-students" / "filter.json").write_text('{"categories": ["porn"]}')
    assert cm.catalog_needed(lists, catalog_dir)


# ---------------------------------------------------------------- downloading
class _Resp(io.BytesIO):
    def __init__(self, data: bytes, headers: dict[str, str]) -> None:
        super().__init__(data)
        self.headers = headers

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *a: Any) -> None:
        self.close()


class _Opener:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float) -> Any:
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


SRC = {"id": "s", "url": "https://lists.example/s.txt"}


def test_fetch_conditional_get_and_fallbacks(tmp_path: Path, monkeypatch: Any) -> None:
    state: dict[str, Any] = {}
    opener = _Opener(_Resp(b"a.example\n", {"ETag": '"v1"', "Last-Modified": "Mon"}))
    monkeypatch.setattr(cm.urllib.request, "build_opener", lambda *_: opener)
    path, how = cm.fetch(SRC, tmp_path, state)
    assert how == "downloaded" and Path(path).read_bytes() == b"a.example\n"
    assert state["s"]["etag"] == '"v1"'
    # second run: conditional, 304 -> unchanged
    opener.outcome = urllib.error.HTTPError(SRC["url"], 304, "Not Modified", {}, None)  # type: ignore[arg-type]
    assert cm.fetch(SRC, tmp_path, state)[1] == "unchanged"
    sent = opener.requests[-1]
    assert sent.get_header("If-none-match") == '"v1"'
    assert sent.get_header("If-modified-since") == "Mon"
    # network down: the previous download is used, and said so
    opener.outcome = urllib.error.URLError("no route")
    assert cm.fetch(SRC, tmp_path, state)[1].startswith("cached:")
    # nothing downloaded before: the build stops
    with pytest.raises(cm.CatalogError):
        cm.fetch({"id": "other", "url": "https://x.example/o"}, tmp_path, {})


def test_redirect_away_from_https_is_refused() -> None:
    handler = cm._HttpsOnly()
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(None, None, 302, "Found", {}, "http://plain.example/")


def test_single_labels_only_for_a_tld_list(tmp_path: Path) -> None:
    assert cm.parse_line("zip", "domains") is None
    assert cm.parse_line("zip", "domains", allow_single_label=True) == "zip"
    path = tmp_path / "tlds.txt"
    path.write_text("# TLDs\nzip\nmov\n")
    src = {"id": "t", "format": "domains", "category": "abused_tlds", "allow_single_label": True}
    assert sorted(cm.iter_source(src, str(path))) == [
        ("mov", "abused_tlds"),
        ("zip", "abused_tlds"),
    ]


def test_unchanged_inputs_skip_the_rebuild(tmp_path: Path) -> None:
    paths = _paths(tmp_path, _local_sources(tmp_path, 300))
    first = cm.update(paths)
    assert first["state"] == "ok" and not first.get("unchanged")
    built = os.readlink(paths.catalog_dir / cm.CURRENT)
    second = cm.update(paths)
    assert second["state"] == "ok" and second["unchanged"] is True
    assert os.readlink(paths.catalog_dir / cm.CURRENT) == built
    info = cm.status(paths)
    assert info["checked"] >= info["built"] and not info["old"]
    # a changed source, a changed configuration: built again
    time.sleep(1.05)
    (tmp_path / "lists" / "p.domains").write_text("".join(f"p{i}.example\n" for i in range(301)))
    assert not cm.update(paths).get("unchanged")
    time.sleep(1.05)
    admin = yaml.safe_load(Path(paths.admin_config).read_text())
    admin["categories"] = [{"id": "porn", "label": "Porno (geändert)"}]
    Path(paths.admin_config).write_text(yaml.safe_dump(admin))
    assert not cm.update(paths).get("unchanged")


def test_a_confirmed_old_catalog_is_not_old(tmp_path: Path) -> None:
    current = make_catalog(tmp_path / "catalog", {"ads": ["a.example"]})
    db = sqlite3.connect(os.path.realpath(current))
    db.execute("UPDATE meta SET v=? WHERE k='built'", (str(time.time() - 8 * 86400),))
    db.commit()
    db.close()
    paths = _paths(tmp_path)
    paths.cache_dir.mkdir()
    (paths.cache_dir / cm.STATUS).write_text(
        json.dumps({"state": "ok", "last_success": time.time()})
    )
    assert not cm.status(paths)["old"]


# ---------------------------------------------------------------- one bad source, not all
def _url_world(tmp_path: Path, monkeypatch: Any, files: dict[str, list[str] | None]) -> cm.Paths:
    """Two URL sources (ads, porn) and a fake fetch: a list = a download of these names,
    None = the download fails. ``files`` is read at every update."""
    from lmnsquid.catalog import load_config

    admin = {
        "disable_sources": [s["id"] for s in load_config().sources],
        "sources": [
            {
                "id": "u-ads",
                "name": "U ads",
                "license": "CC0",
                "format": "domains",
                "category": "ads",
                "url": "https://l.example/ads",
                "min_entries": 3,
            },
            {
                "id": "u-porn",
                "name": "U porn",
                "license": "CC0",
                "format": "domains",
                "category": "porn",
                "url": "https://l.example/porn",
                "min_entries": 3,
            },
        ],
    }
    paths = _paths(tmp_path, admin)

    def fake_fetch(src: dict[str, Any], cache_dir: Path, state: dict[str, Any]) -> tuple[str, str]:
        names = files.get(src["id"])
        target = cache_dir / f"{src['id']}.download"
        if names is None:
            raise cm.CatalogError(
                f"{src['id']}: download failed (HTTP 503) and no earlier download"
            )
        target.write_text("".join(f"{n}\n" for n in names))
        state[src["id"]] = {"url": src["url"]}
        return str(target), "downloaded"

    monkeypatch.setattr(cm, "fetch", fake_fetch)
    return paths


def _names(paths: cm.Paths, host: str) -> set[str]:
    cat = fd.Catalog(str(paths.catalog_dir / cm.CURRENT))
    try:
        fmask, _hits = cat.lookup(host)
        return {c for b, (_s, c) in cat.feeds.items() if fmask & (1 << b)}
    finally:
        cat.close()


def test_a_bad_source_keeps_its_last_good_data_and_the_rest_is_built(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files: dict[str, list[str] | None] = {
        "u-ads": [f"ad{i}.example" for i in range(200)],
        "u-porn": [f"p{i}.example" for i in range(200)],
    }
    paths = _url_world(tmp_path, monkeypatch, files)
    assert cm.update(paths)["state"] == "ok"
    # porn's list collapses (shrink), ads gets a new entry: ads is rebuilt, porn stays as it was
    files["u-porn"] = ["p0.example"]
    files["u-ads"] = [*files["u-ads"], "new-ad.example"]  # type: ignore[misc]
    result = cm.update(paths)
    assert result["state"] == "ok", result
    assert [p["source"] for p in result["problems"]] == ["u-porn"]
    assert (
        result["problems"][0]["state"] == "stale"
        and "fewer than min_entries" in (result["problems"][0]["error"])
    )
    assert _names(paths, "new-ad.example") == {"ads"}
    assert _names(paths, "p150.example") == {"porn"}  # the last good porn list
    # the refused download is forgotten (no 304 for it), the good copy stays
    assert not (paths.cache_dir / "u-porn.download").exists()
    assert (paths.cache_dir / "u-porn.good").exists()
    # status names it with its age; the next failing run keeps "since"
    info = cm.status(paths)
    assert info["problems"][0]["source"] == "u-porn" and not info["problems_old"]
    since = info["problems"][0]["since"]
    files["u-porn"] = None  # now the download fails as well
    result = cm.update(paths)
    assert result["problems"][0]["since"] == since
    assert result["problems"][0]["state"] == "stale"
    assert _names(paths, "p150.example") == {"porn"}
    # a week later it is an old problem
    health = json.loads((paths.cache_dir / "feeds-state.json").read_text())
    health["u-porn"]["since"] -= 8 * 86400
    (paths.cache_dir / "feeds-state.json").write_text(json.dumps(health))
    cm.update(paths)
    assert cm.status(paths)["problems_old"]
    # fixed: the problem disappears
    files["u-porn"] = [f"p{i}.example" for i in range(200)]
    assert cm.update(paths)["problems"] == []
    assert cm.status(paths)["problems"] == []


def test_a_source_that_never_had_data_is_left_out(tmp_path: Path, monkeypatch: Any) -> None:
    files: dict[str, list[str] | None] = {
        "u-ads": [f"ad{i}.example" for i in range(10)],
        "u-porn": ["only-one.example"],
    }
    paths = _url_world(tmp_path, monkeypatch, files)
    result = cm.update(paths)
    assert result["state"] == "ok"
    assert result["problems"][0]["source"] == "u-porn"
    assert result["problems"][0]["state"] == "missing"
    cat = fd.Catalog(str(paths.catalog_dir / cm.CURRENT))
    try:
        assert cat.mask("porn") == 0 and cat.mask("ads")
        # youth protection without any list: closed, like without a catalog
        policy = fd.Policy.from_dict(
            {"format": 1, "categories": ["porn"], "fail_closed": ["porn"]}, frozenset()
        )
        verdict = fd.decide("anything.example", policy, cat, time.time())
        assert verdict.decision == "catalog_unavailable" and "no list" in verdict.detail
        ads_only = fd.Policy.from_dict({"format": 1, "categories": ["ads"]}, frozenset())
        assert not fd.decide("anything.example", ads_only, cat, time.time()).blocked
    finally:
        cat.close()


def test_every_source_failing_keeps_the_active_catalog(tmp_path: Path, monkeypatch: Any) -> None:
    files: dict[str, list[str] | None] = {"u-ads": None, "u-porn": None}
    paths = _url_world(tmp_path, monkeypatch, files)
    result = cm.update(paths)
    assert result["state"] == "failed" and not (paths.catalog_dir / cm.CURRENT).exists()


def test_unused_sources_leave_catalog_and_cache(tmp_path: Path, monkeypatch: Any) -> None:
    """Point 5 of the lab retest: no instance uses an expert list any more -> the next run
    builds without it and drops its downloads."""
    config = cm.load_config()
    lists = tmp_path / "lists"
    (lists / "s-students").mkdir(parents=True)
    selection = lists / "s-students" / "filter.json"
    selection.write_text(json.dumps({"categories": ["ads"], "variants": {"ads": "pro"}}))
    assert "hagezi-pro" in cm.needed_sources(config, cm.selections_of(lists))
    sizes = {"hagezi-light": 10_000, "hagezi-pro": 50_000}  # their min_entries
    files = {s: [f"{s}-{i}.example" for i in range(n)] for s, n in sizes.items()}

    def fake_fetch(src: dict[str, Any], cache_dir: Path, state: dict[str, Any]) -> tuple[str, str]:
        target = cache_dir / f"{src['id']}.download"
        target.write_text("".join(f"{n}\n" for n in files.get(src["id"], [])))
        state[src["id"]] = {"url": src.get("url")}
        return str(target), "downloaded"

    monkeypatch.setattr(cm, "fetch", fake_fetch)
    monkeypatch.setattr(
        cm,
        "needed_sources",
        lambda c, sel: [
            s
            for s in ("hagezi-light", "hagezi-pro")
            if s == "hagezi-light"
            or any((x.get("variants") or {}).get("ads") == "pro" for x in sel)
        ],
    )
    paths = cm.Paths(tmp_path / "catalog", tmp_path / "cache", blocklists_dir=lists)
    assert cm.update(paths)["state"] == "ok"
    assert _names(paths, "hagezi-pro-1.example") == {"ads"}
    assert (paths.cache_dir / "hagezi-pro.good").exists()
    selection.write_text(json.dumps({"categories": ["ads"]}))
    result = cm.update(paths)
    assert result["state"] == "ok" and not result.get("unchanged")
    assert _names(paths, "hagezi-pro-1.example") == set()
    assert not any(p.name.startswith("hagezi-pro.") for p in paths.cache_dir.iterdir())
    state = json.loads((paths.cache_dir / "sources-state.json").read_text())
    assert "hagezi-pro" not in state


def test_a_source_refused_again_with_the_same_bytes_builds_nothing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files: dict[str, list[str] | None] = {
        "u-ads": [f"ad{i}.example" for i in range(10)],
        "u-porn": ["only-one.example"],
    }
    paths = _url_world(tmp_path, monkeypatch, files)
    assert cm.update(paths)["problems"][0]["source"] == "u-porn"
    built = os.readlink(paths.catalog_dir / cm.CURRENT)
    time.sleep(1.05)  # a new download gets a new mtime; only the content counts
    again = cm.update(paths)
    assert again["unchanged"] is True and again["problems"][0]["source"] == "u-porn"
    assert os.readlink(paths.catalog_dir / cm.CURRENT) == built


def test_search_engines_without_safesearch_are_completed() -> None:
    config = cm.load_config()
    assert "lmn-nosafesearch" in config.sources_for("nosafesearch")
    path = cm.DATA_DIR / "nosafesearch-extra.domains"
    names = set(fd.read_domains(str(path)))
    assert {"startpage.com", "qwant.com", "mojeek.com"} <= names
    # forced through SafeSearch instead of blocked
    assert not names & {"ecosia.org", "search.brave.com", "bing.com", "duckduckgo.com"}
    assert config.profiles["students"]["safesearch"]["ecosia"] is True

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Category filter through the API (ADR-022): settings, variants, own lists, apply/reload, exceptions,
lookup, statistics, catalog endpoints; plus the filter store (SafeSearch hosts, models)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import make_catalog
from pydantic import ValidationError

from lmnsquid import filterdecision as fd
from lmnsquid import filters as fm

NAME = "default-school-teachers"


@pytest.fixture
def created(client: Any, auth_headers: dict[str, str], instance_data: dict[str, Any]) -> str:
    assert client.post("/v1/instances", json=instance_data, headers=auth_headers).status_code == 201
    return NAME


def _put(client: Any, headers: dict[str, str], **body: Any) -> Any:
    return client.put(f"/v1/instances/{NAME}/filter", json=body, headers=headers)


def _filter_file(settings: Any) -> dict[str, Any]:
    return json.loads((Path(settings.blocklists_dir) / NAME / "filter.json").read_text())


# ---------------------------------------------------------------- auth
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v1/catalog"),
        ("post", "/v1/catalog/update"),
        ("get", "/v1/catalog/lookup?domain=a.example"),
        ("get", f"/v1/instances/{NAME}/filter"),
        ("put", f"/v1/instances/{NAME}/filter"),
        ("get", "/v1/catalog/custom"),
        ("post", "/v1/catalog/custom/categories"),
        ("delete", "/v1/catalog/custom/categories/own_x"),
        ("put", "/v1/catalog/custom/categories/own_x/domains"),
        ("post", "/v1/catalog/custom/sources"),
        ("delete", "/v1/catalog/custom/sources/own-x"),
        ("get", f"/v1/instances/{NAME}/filter/lookup?domain=a.example"),
        ("get", f"/v1/instances/{NAME}/filter/stats"),
        ("get", f"/v1/instances/{NAME}/allowlist"),
        ("post", f"/v1/instances/{NAME}/allowlist/reload"),
    ],
)
def test_new_endpoints_need_the_token(client: Any, method: str, path: str) -> None:
    assert getattr(client, method)(path).status_code == 401


# ---------------------------------------------------------------- settings
def test_unconfigured_instance_has_no_filter(
    client: Any, auth_headers: Any, created: str, settings: Any
) -> None:
    view = client.get(f"/v1/instances/{NAME}/filter", headers=auth_headers).json()
    assert view["configured"] is False and view["settings"]["categories"] == []
    assert not (Path(settings.blocklists_dir) / NAME / "filter.json").exists()
    state = client.get("/v1/status", headers=auth_headers).json()[0]
    assert state["filter"]["configured"] is False and state["filter"]["active"] == []


def test_set_categories_writes_and_reloads(
    client: Any, auth_headers: Any, created: str, settings: Any, docker: Any
) -> None:
    resp = _put(
        client,
        auth_headers,
        categories=["porn", "ads", "porn"],
        safesearch={"google": True, "youtube": "strict"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] is True and docker.reloaded == [NAME]
    data = _filter_file(settings)
    assert data["categories"] == ["porn", "ads"]
    assert data["fail_closed"] == ["porn"]
    assert data["timezone"] == "Europe/Berlin" and "exam" not in data
    # the protected list is put next to the catalog for the helper
    assert (Path(settings.catalog_dir) / "protected.domains").is_file()
    # no catalog yet: the status says requests are refused
    state = client.get("/v1/status", headers=auth_headers).json()[0]
    assert state["filter"]["problem"] == "catalog_missing_fail_closed"


def test_unknown_category_and_bad_schedule_are_422(
    client: Any, auth_headers: Any, created: str
) -> None:
    assert _put(client, auth_headers, categories=["nope"]).status_code == 422
    bad = {"social": [{"days": ["mo"], "start": "13:00", "end": "08:00"}]}
    assert _put(client, auth_headers, categories=["social"], schedules=bad).status_code == 422
    other = {"games": [{"days": ["mo"], "start": "08:00", "end": "13:00"}]}
    assert _put(client, auth_headers, categories=["social"], schedules=other).status_code == 422
    assert _put(client, auth_headers, safesearch={"youtube": "loose"}).status_code == 422


def test_old_image_stores_but_does_not_apply(
    client: Any, auth_headers: Any, instance_data: dict[str, Any], docker: Any
) -> None:
    client.post(
        "/v1/instances", json={**instance_data, "image": "ghcr.io/x/old:1"}, headers=auth_headers
    )
    body = _put(client, auth_headers, categories=["ads"]).json()
    assert body["applied"] is False and body["reason"] == "image"
    assert body["settings"]["categories"] == ["ads"] and docker.reloaded == []


def test_stopped_instance_stores_for_the_next_start(
    client: Any, auth_headers: Any, created: str
) -> None:
    client.post(f"/v1/instances/{NAME}/stop", headers=auth_headers)
    body = _put(client, auth_headers, categories=["ads"]).json()
    assert body["applied"] is False and body["reason"] == "not_running"


# ---------------------------------------------------------------- variants, missing sources
def test_variants_are_validated_stored_and_summarised(
    client: Any, auth_headers: Any, created: str, settings: Any
) -> None:
    resp = _put(client, auth_headers, categories=["ads"], variants={"ads": "pro"})
    assert resp.status_code == 200, resp.text
    assert _filter_file(settings)["variants"] == {"ads": "pro"}
    assert resp.json()["settings"]["variants"] == {"ads": "pro"}
    assert _put(client, auth_headers, categories=["ads"], variants={"ads": "x"}).status_code == 422
    assert _put(client, auth_headers, categories=["ads"], variants={"zz": "x"}).status_code == 422
    sched = {"ads": [{"days": ["mo"], "start": "08:00", "end": "09:00"}]}
    _put(client, auth_headers, categories=["ads", "porn"], variants={"ads": "pro"}, schedules=sched)
    flt = client.get("/v1/status", headers=auth_headers).json()[0]["filter"]
    assert flt["active"] == ["ads", "porn"] and flt["variants"] == {"ads": "pro"}
    assert flt["scheduled"] == ["ads"]


def test_a_source_the_catalog_lacks_starts_an_update(
    client: Any, auth_headers: Any, created: str, settings: Any, app: Any
) -> None:
    make_catalog(settings.catalog_dir, {"ads": ["a.example"]})
    started: list[int] = []
    app.state.spawn_catalog_update = lambda: started.append(1)
    body = _put(client, auth_headers, categories=["ads"], variants={"ads": "pro"}).json()
    assert "hagezi-pro" in body["missing_sources"] and body["catalog_update_started"]
    assert started == [1]


def test_exam_data_of_an_older_build_is_dropped(tmp_path: Path) -> None:
    store = fm.FilterStore(str(tmp_path), "UTC", resolver=lambda _n: None)
    store.lists.ensure("s-students")
    (tmp_path / "s-students" / "filter.json").write_text(
        json.dumps({"format": 1, "categories": ["porn"], "exam": {"until": 9e9, "allowed": []}})
    )
    assert store.settings("s-students").categories == ["porn"]
    assert "exam" not in store.write("s-students", store.settings("s-students"), set())


# ---------------------------------------------------------------- own sources and categories
def test_own_categories_and_sources(
    client: Any, auth_headers: Any, created: str, settings: Any, app: Any
) -> None:
    app.state.spawn_catalog_update = lambda: None
    base = "/v1/catalog/custom"
    resp = client.post(
        f"{base}/categories",
        json={"id": "own_lessons", "label": "Unterrichtsstörer", "description": "von der IT"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    assert (
        client.post(
            f"{base}/categories", json={"id": "lessons", "label": "x"}, headers=auth_headers
        ).status_code
        == 422
    )
    resp = client.put(
        f"{base}/categories/own_lessons/domains",
        json={"domains": ["Game.Example", "b.example"]},
        headers=auth_headers,
    )
    assert resp.json()["domains"] == ["b.example", "game.example"]
    assert (
        client.put(
            f"{base}/categories/own_lessons/domains",
            json={"domains": ["a b"]},
            headers=auth_headers,
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"{base}/categories/own_nope/domains", json={"domains": []}, headers=auth_headers
        ).status_code
        == 404
    )
    custom_dir = Path(settings.catalog_dir) / "custom"
    assert (custom_dir / "own_lessons.domains").read_text() == "b.example\ngame.example\n"
    assert json.loads((custom_dir / "categories.json").read_text()) == {
        "own_lessons": "Unterrichtsstörer"
    }
    # usable like a catalog category, and explained
    assert _put(client, auth_headers, categories=["own_lessons"]).status_code == 200
    hit = client.get(
        f"/v1/instances/{NAME}/filter/lookup",
        params={"domain": "www.game.example"},
        headers=auth_headers,
    ).json()
    assert hit["blocked"] and hit["category_label"] == "Unterrichtsstörer"
    info = client.get("/v1/catalog", headers=auth_headers).json()
    own = next(c for c in info["categories"] if c["id"] == "own_lessons")
    assert own["own"] and own["own_entries"] == 2
    # own sources: https only, known category, size limits
    src = {
        "id": "own-list",
        "name": "Liste",
        "url": "https://lists.example/x.txt",
        "category": "own_lessons",
        "license": "CC0",
        "format": "hosts",
        "min_entries": 5,
    }
    resp = client.post(f"{base}/sources", json=src, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["format"] == "domains"
    for bad in (
        {"url": "http://lists.example/x"},
        {"category": "nope"},
        {"max_mb": 500},
        {"id": "list"},
        {"format": "csv"},
    ):
        assert (
            client.post(f"{base}/sources", json={**src, **bad}, headers=auth_headers).status_code
            == 422
        ), bad
    data = client.get(base, headers=auth_headers).json()
    assert [s["id"] for s in data["sources"]] == ["own-list"]
    assert data["categories"][0]["domains"] == 2
    assert client.delete(f"{base}/sources/own-list", headers=auth_headers).status_code == 204
    assert client.delete(f"{base}/sources/own-list", headers=auth_headers).status_code == 404
    assert client.delete(f"{base}/categories/own_lessons", headers=auth_headers).status_code == 204
    assert not (custom_dir / "own_lessons.domains").exists()


# ---------------------------------------------------------------- exceptions
def test_allowlist_crud_and_reload(
    client: Any, auth_headers: Any, created: str, settings: Any, docker: Any
) -> None:
    base = f"/v1/instances/{NAME}/allowlist"
    assert client.get(base, headers=auth_headers).json()["domains"] == []
    resp = client.post(base, json={"domain": "Wiki.Example.ORG"}, headers=auth_headers)
    assert resp.json()["domains"] == [".wiki.example.org"]
    assert (Path(settings.blocklists_dir) / NAME / "allowed.domains").read_text() == (
        ".wiki.example.org\n"
    )
    assert client.post(base + "/reload", headers=auth_headers).status_code == 200
    assert client.delete(base + "/wiki.example.org", headers=auth_headers).json()["domains"] == []
    assert client.delete(base + "/wiki.example.org", headers=auth_headers).status_code == 404
    assert client.post(base, json={"domain": "../etc"}, headers=auth_headers).status_code == 422


def test_allowlist_reload_refused_on_an_old_image(
    client: Any, auth_headers: Any, instance_data: dict[str, Any]
) -> None:
    client.post(
        "/v1/instances", json={**instance_data, "image": "ghcr.io/x/old:1"}, headers=auth_headers
    )
    resp = client.post(f"/v1/instances/{NAME}/allowlist/reload", headers=auth_headers)
    assert resp.status_code == 409


# ---------------------------------------------------------------- lookup, stats, catalog
def test_lookup_explains_the_rule(
    client: Any, auth_headers: Any, created: str, settings: Any
) -> None:
    make_catalog(settings.catalog_dir, {"porn": ["adult.example"], "ads": ["adult.example"]})
    _put(client, auth_headers, categories=["porn"])
    client.post(
        f"/v1/instances/{NAME}/blocklist", json={"domain": "own.example"}, headers=auth_headers
    )
    url = f"/v1/instances/{NAME}/filter/lookup"
    hit = client.get(url, params={"domain": "www.adult.example"}, headers=auth_headers).json()
    assert hit["blocked"] and hit["rule"] == "category" and hit["category_label"] == "Pornografie"
    assert {c["category"] for c in hit["listed_in"]} == {"porn", "ads"}
    assert [c["active"] for c in hit["listed_in"] if c["category"] == "ads"] == [False]
    assert hit["sources"] and hit["sources"][0]["license"] == "CC0"
    own = client.get(url, params={"domain": "x.own.example"}, headers=auth_headers).json()
    assert own["blocked"] and own["rule"] == "blocklist"
    client.post(
        f"/v1/instances/{NAME}/allowlist", json={"domain": "own.example"}, headers=auth_headers
    )
    own = client.get(url, params={"domain": "x.own.example"}, headers=auth_headers).json()
    assert not own["blocked"] and own["rule"] == "exception"
    free = client.get(url, params={"domain": "free.example"}, headers=auth_headers).json()
    assert not free["blocked"] and free["rule"] == "none"
    bad = client.get(url, params={"domain": "not a domain"}, headers=auth_headers)
    assert bad.status_code == 422
    host = client.get(
        "/v1/catalog/lookup", params={"domain": "adult.example"}, headers=auth_headers
    ).json()
    assert {c["category"] for c in host["listed_in"]} == {"porn", "ads"}


def test_stats(client: Any, auth_headers: Any, created: str, docker: Any) -> None:
    today = time.strftime("%Y-%m-%d")
    docker.containers[NAME]["filter_stats"] = (
        f"{today} porn 5\n{today} ads 2\n2001-01-01 porn 9\ngarbage\n"
    )
    body = client.get(
        f"/v1/instances/{NAME}/filter/stats", params={"days": 7}, headers=auth_headers
    ).json()
    assert body["total"] == {"porn": 5, "ads": 2}
    assert body["days"] == [{"date": today, "categories": {"porn": 5, "ads": 2}}]
    assert (
        client.get(
            f"/v1/instances/{NAME}/filter/stats", params={"days": 0}, headers=auth_headers
        ).status_code
        == 422
    )


def test_catalog_endpoints(client: Any, auth_headers: Any, app: Any, settings: Any) -> None:
    info = client.get("/v1/catalog", headers=auth_headers).json()
    assert info["available"] is False
    assert set(info["profiles"]) == {"students", "primary", "teachers", "staff", "guests"}
    assert any(g["id"] == "youth" for g in info["groups"])
    started: list[int] = []
    app.state.spawn_catalog_update = lambda: started.append(1)
    assert client.post("/v1/catalog/update", headers=auth_headers).status_code == 202
    assert started == [1]
    from lmnsquid import catalog as cm

    with cm.build_lock(Path(settings.catalog_cache_dir)):
        assert client.post("/v1/catalog/update", headers=auth_headers).status_code == 409
    schema = client.get("/v1/schema", headers=auth_headers).json()
    assert "filter_settings" in schema and "own_source" in schema


# ---------------------------------------------------------------- store details
def test_safesearch_hosts(tmp_path: Path) -> None:
    answers = {
        "forcesafesearch.google.com": "216.239.38.120",
        "restrictmoderate.youtube.com": "216.239.38.119",
        "strict.bing.com": None,
    }
    store = fm.FilterStore(str(tmp_path), "UTC", resolver=lambda n: answers.get(n))
    settings = fm.FilterSettings(
        safesearch=fm.SafeSearch(google=True, youtube="moderate", bing=True)
    )
    data = store.write("s-students", settings, set())
    hosts = (tmp_path / "s-students" / "safesearch.hosts").read_text().splitlines()
    assert "216.239.38.120 www.google.de" in hosts and "216.239.38.120 google.co.uk" in hosts
    assert "216.239.38.119 www.youtube.com" in hosts
    assert not any("bing" in h for h in hosts)  # no address known for Bing: not redirected
    assert len({h.split()[1] for h in hosts}) == len(hosts)  # one address per name
    assert data["resolved"]["forcesafesearch.google.com"] == "216.239.38.120"
    # the next lookup fails: the last known address stays
    store.resolver = lambda _n: None
    answers["forcesafesearch.google.com"] = None
    store.write("s-students", settings, set())
    assert (
        "216.239.38.120 www.google.de" in (tmp_path / "s-students" / "safesearch.hosts").read_text()
    )
    # off: the file is empty
    store.write("s-students", fm.FilterSettings(), set())
    assert (tmp_path / "s-students" / "safesearch.hosts").read_text() == ""


def test_refresh_safesearch_on_container_creation(tmp_path: Path) -> None:
    store = fm.FilterStore(str(tmp_path), "UTC", resolver=lambda _n: "1.2.3.4")
    assert store.refresh_safesearch("s-students") is False  # nothing configured
    store.write("s-students", fm.FilterSettings(safesearch=fm.SafeSearch(google=True)), set())
    assert store.refresh_safesearch("s-students") is False  # same address
    store.resolver = lambda _n: "5.6.7.8"
    assert store.refresh_safesearch("s-students") is True
    assert "5.6.7.8 www.google.com" in (tmp_path / "s-students" / "safesearch.hosts").read_text()


def test_window_model() -> None:
    w = fm.Window(days=["fr", "mo"], start="07:45", end="24:00")
    assert w.days == ["mo", "fr"]
    for bad in (
        {"days": [], "start": "07:00", "end": "08:00"},
        {"days": ["mo"], "start": "7:00", "end": "08:00"},
        {"days": ["xx"], "start": "07:00", "end": "08:00"},
        {"days": ["mo"], "start": "09:00", "end": "09:00"},
    ):
        with pytest.raises(ValidationError):
            fm.Window(**bad)


def test_schedule_time_zone_is_configured_not_the_hosts(tmp_path: Path) -> None:
    assert fm.FilterStore(str(tmp_path)).timezone == "Europe/Berlin"
    assert fm.FilterStore(str(tmp_path), "America/New_York").timezone == "America/New_York"
    assert fm.FilterStore(str(tmp_path), "Mars/Olympus").timezone == "Europe/Berlin"
    store = fm.FilterStore(str(tmp_path), None, resolver=lambda _n: None)
    assert store.write("s-students", fm.FilterSettings(), set())["timezone"] == "Europe/Berlin"


def test_catalog_answer_names_the_time_zone(client: Any, auth_headers: Any) -> None:
    assert client.get("/v1/catalog", headers=auth_headers).json()["timezone"] == "Europe/Berlin"


def test_warnings_for_expert_categories_and_strict_variants(
    client: Any, auth_headers: Any, created: str
) -> None:
    body = _put(
        client, auth_headers, categories=["ads", "abused_tlds", "porn"], variants={"ads": "proplus"}
    ).json()
    found = {w["category"]: w for w in body["warnings"]}
    assert set(found) == {"ads", "abused_tlds"}  # porn in its recommended variant: none
    assert "Pro++" in found["ads"]["label"] and "aggressiv" in found["ads"]["warning"]
    assert "Ausnahmeliste" in found["abused_tlds"]["warning"]
    assert _put(client, auth_headers, categories=["ads"]).json()["warnings"] == []


def test_settings_carry_the_effective_time_zone(
    client: Any, auth_headers: Any, created: str
) -> None:
    sched = {"social": [{"days": ["mo"], "start": "08:00", "end": "09:00"}]}
    body = _put(client, auth_headers, categories=["social"], schedules=sched).json()
    assert body["settings"]["timezone"] == "Europe/Berlin" == body["timezone"]
    # sent back as is (the WebUI and the CLI do): ignored, not an error
    settings = {**body["settings"], "timezone": "UTC"}
    assert _put(client, auth_headers, **settings).status_code == 200


def test_lookup_names_the_variant_a_domain_is_in(
    client: Any, auth_headers: Any, created: str, settings: Any
) -> None:
    from lmnsquid import catalog as cm

    work = Path(settings.catalog_dir).parent / "w"
    work.mkdir()
    inputs = []
    for src_id, names in {"hagezi-light": ["l.example"], "hagezi-pro": ["p.example"]}.items():
        path = work / f"{src_id}.txt"
        path.write_text("".join(f"{n}\n" for n in names))
        inputs.append(
            (
                {
                    "id": src_id,
                    "name": src_id,
                    "license": "GPL-3.0",
                    "format": "domains",
                    "category": "ads",
                    "path": str(path),
                },
                str(path),
            )
        )
    Path(settings.catalog_dir).mkdir(parents=True, exist_ok=True)
    cm.build_file(cm.load_config(), inputs, work / "c.sqlite", work)
    cm.publish(Path(settings.catalog_dir), work / "c.sqlite")
    _put(client, auth_headers, categories=["ads"])
    hit = client.get(
        f"/v1/instances/{NAME}/filter/lookup", params={"domain": "p.example"}, headers=auth_headers
    ).json()
    assert hit["rule"] == "none"
    row = hit["listed_in"][0]
    assert row["active"] and not row["in_variant"]
    assert "pro" in row["variants"] and "light" not in row["variants"]


def test_summary_names_why_the_catalog_is_unusable(
    client: Any, auth_headers: Any, created: str, settings: Any
) -> None:
    _put(client, auth_headers, categories=["porn"])
    Path(settings.catalog_dir).mkdir(parents=True, exist_ok=True)
    (Path(settings.catalog_dir) / "current.sqlite").write_text("garbage")
    flt = client.get("/v1/status", headers=auth_headers).json()[0]["filter"]
    assert flt["problem"] == "catalog_missing_fail_closed"
    assert "unusable" in flt["problem_detail"]


def test_summary_warns_about_lists_stale_for_a_week(
    client: Any, auth_headers: Any, created: str, settings: Any
) -> None:
    make_catalog(settings.catalog_dir, {"porn": ["a.example"]})
    _put(client, auth_headers, categories=["porn"])
    cache = Path(settings.catalog_cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "status.json").write_text(
        json.dumps(
            {
                "state": "ok",
                "problems": [
                    {
                        "source": "ut1",
                        "state": "stale",
                        "error": "HTTP 503",
                        "since": time.time() - 9 * 86400,
                    }
                ],
            }
        )
    )
    flt = client.get("/v1/status", headers=auth_headers).json()[0]["filter"]
    assert flt["problem"] == "catalog_lists_old"
    info = client.get("/v1/catalog", headers=auth_headers).json()
    assert info["problems"][0]["age_days"] > 8 and info["problems_old"]


# ---------------------------------------------------------------- cold check 2026-11-24
def test_safesearch_without_address_blocks_the_engine_and_says_so(tmp_path: Path) -> None:
    answers: dict[str, str | None] = {"forcesafesearch.google.com": "216.239.38.120"}
    store = fm.FilterStore(str(tmp_path), "UTC", resolver=lambda n: answers.get(n))
    settings = fm.FilterSettings(
        safesearch=fm.SafeSearch(google=True, bing=True, ecosia=True, brave=True)
    )
    data = store.write("s-students", settings, set())
    # Ecosia has a documented address, Bing and Brave none: blocked, not unfiltered
    assert data["safesearch_unresolved"] == ["bing", "brave"]
    assert (
        "www.bing.com" in data["safesearch_block"]
        and "search.brave.com" in data["safesearch_block"]
    )
    hosts = (tmp_path / "s-students" / "safesearch.hosts").read_text()
    assert "77.73.113.2 www.ecosia.org" in hosts
    policy = fd.Policy.from_dict(data, frozenset())
    verdict = fd.decide("www.bing.com", policy, None, time.time())
    assert verdict.blocked and verdict.decision == "safesearch_unavailable"
    assert not fd.decide("www.google.de", policy, None, time.time()).blocked
    summary = fm.summary(data, {"available": True}, time.time())
    assert (
        summary["problem"] == "safesearch_unresolved" and summary["problem_detail"] == "bing, brave"
    )
    # Bing resolves once: its address is kept host-wide and used when DNS fails again,
    # also for another instance
    answers["strict.bing.com"] = "150.171.28.16"
    store.write("s-students", settings, set())
    answers["strict.bing.com"] = None
    other = store.write("t-students", settings, set())
    assert other["safesearch_unresolved"] == ["brave"]
    assert (
        "150.171.28.16 www.bing.com" in (tmp_path / "t-students" / "safesearch.hosts").read_text()
    )


def test_noop_filter_change_triggers_nothing(
    client: Any, auth_headers: Any, created: str, docker: Any, app: Any, settings: Any
) -> None:
    make_catalog(settings.catalog_dir, {"ads": ["a.example"]})
    started: list[int] = []
    app.state.spawn_catalog_update = lambda: started.append(1)
    _put(client, auth_headers, categories=["ads"], safesearch={"youtube": "strict"})
    reloads, spawned = len(docker.reloaded), len(started)
    body = _put(client, auth_headers, categories=["ads"], safesearch={"youtube": "strict"}).json()
    assert body["unchanged"] is True and body["applied"] is True
    assert len(docker.reloaded) == reloads and len(started) == spawned


def test_a_failing_source_does_not_start_an_update_per_change(
    client: Any, auth_headers: Any, created: str, app: Any, settings: Any
) -> None:
    make_catalog(settings.catalog_dir, {"ads": ["a.example"]})
    cache = Path(settings.catalog_cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "status.json").write_text(
        json.dumps(
            {
                "state": "ok",
                "problems": [
                    {
                        "source": "hagezi-pro",
                        "state": "missing",
                        "error": "0 entries",
                        "since": time.time(),
                    }
                ],
            }
        )
    )
    started: list[int] = []
    app.state.spawn_catalog_update = lambda: started.append(1)
    body = _put(client, auth_headers, categories=["ads"], variants={"ads": "pro"}).json()
    assert body["missing_sources"] == [] and not body["catalog_update_started"] and started == []


def test_removed_own_source_leaves_the_problems_at_once(
    client: Any, auth_headers: Any, app: Any, settings: Any
) -> None:
    app.state.spawn_catalog_update = lambda: None
    src = {
        "id": "own-l",
        "name": "L",
        "url": "https://l.example/x",
        "category": "ads",
        "license": "CC0",
    }
    assert (
        client.post("/v1/catalog/custom/sources", json=src, headers=auth_headers).status_code == 200
    )
    cache = Path(settings.catalog_cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "status.json").write_text(
        json.dumps(
            {
                "state": "ok",
                "problems": [
                    {
                        "source": "own-l",
                        "state": "missing",
                        "error": "0 entries",
                        "since": time.time(),
                    },
                    {"source": "ut1", "state": "stale", "error": "HTTP 503", "since": time.time()},
                ],
                "sources": {"own-l": "unchanged", "ut1": "stale"},
            }
        )
    )
    (cache / "own-l.download").write_text("x")
    assert (
        client.delete("/v1/catalog/custom/sources/own-l", headers=auth_headers).status_code == 204
    )
    problems = client.get("/v1/catalog", headers=auth_headers).json()["problems"]
    assert [p["source"] for p in problems] == ["ut1"]
    assert json.loads((cache / "status.json").read_text())["sources"] == {"ut1": "stale"}
    assert not (cache / "own-l.download").exists()


def test_status_names_an_image_that_cannot_filter(
    client: Any, auth_headers: Any, instance_data: dict[str, Any]
) -> None:
    client.post(
        "/v1/instances", json={**instance_data, "image": "ghcr.io/x/old:1"}, headers=auth_headers
    )
    _put(client, auth_headers, categories=["porn", "ads"])
    flt = client.get("/v1/status", headers=auth_headers).json()[0]["filter"]
    assert flt["problem"] == "image_without_filter" and flt["problem_detail"] == "ghcr.io/x/old:1"
    single = client.get(f"/v1/instances/{NAME}/status", headers=auth_headers).json()
    assert single["filter"]["problem"] == "image_without_filter"

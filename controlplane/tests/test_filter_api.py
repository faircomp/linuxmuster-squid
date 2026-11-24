# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Category filter through the API (ADR-022): settings, apply/reload, exam mode, exceptions,
lookup, statistics, catalog endpoints; plus the filter store (SafeSearch hosts, models)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import make_catalog
from pydantic import ValidationError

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
        ("post", f"/v1/instances/{NAME}/exam"),
        ("delete", f"/v1/instances/{NAME}/exam"),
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
    assert state["filter"] == {
        "configured": False,
        "categories": 0,
        "exam_until": None,
        "problem": None,
    }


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
    assert data["timezone"] == "Europe/Berlin" and data["exam"] is None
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


# ---------------------------------------------------------------- exam mode
def test_exam_start_and_stop(
    client: Any, auth_headers: Any, created: str, settings: Any, docker: Any
) -> None:
    _put(client, auth_headers, categories=["porn"])
    resp = client.post(
        f"/v1/instances/{NAME}/exam",
        json={"minutes": 45, "allowed": ["Moodle.School.LAN", "example.lan"]},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    exam = resp.json()["exam"]
    assert exam["active"] and exam["allowed"] == ["example.lan", "moodle.school.lan"]
    assert 44 * 60 < exam["until"] - time.time() <= 45 * 60
    assert _filter_file(settings)["categories"] == ["porn"]  # settings kept
    # a later settings change keeps the running exam
    _put(client, auth_headers, categories=["porn", "ads"])
    assert _filter_file(settings)["exam"]["allowed"] == ["example.lan", "moodle.school.lan"]
    state = client.get("/v1/status", headers=auth_headers).json()[0]
    assert state["filter"]["exam_until"]
    resp = client.delete(f"/v1/instances/{NAME}/exam", headers=auth_headers)
    assert resp.status_code == 200 and resp.json()["exam"] is None
    assert docker.reloaded.count(NAME) == 4


def test_exam_refused_without_a_running_filter_image(
    client: Any, auth_headers: Any, instance_data: dict[str, Any], settings: Any
) -> None:
    client.post(
        "/v1/instances", json={**instance_data, "image": "ghcr.io/x/old:1"}, headers=auth_headers
    )
    resp = client.post(f"/v1/instances/{NAME}/exam", json={"minutes": 10}, headers=auth_headers)
    assert resp.status_code == 409
    client.post(f"/v1/instances/{NAME}/stop", headers=auth_headers)
    resp = client.post(f"/v1/instances/{NAME}/exam", json={"minutes": 10}, headers=auth_headers)
    assert resp.status_code == 409
    assert not (Path(settings.blocklists_dir) / NAME / "filter.json").exists()


@pytest.mark.parametrize(
    "body", [{"minutes": 0}, {"minutes": 721}, {"minutes": 5, "allowed": ["bad domain"]}]
)
def test_exam_body_validation(
    client: Any, auth_headers: Any, created: str, body: dict[str, Any]
) -> None:
    assert (
        client.post(f"/v1/instances/{NAME}/exam", json=body, headers=auth_headers).status_code
        == 422
    )


def test_expired_exam_is_cleared_on_the_next_write(tmp_path: Path) -> None:
    store = fm.FilterStore(str(tmp_path), "UTC", resolver=lambda _n: None)
    store.write("s-students", fm.FilterSettings(), set(), {"until": time.time() - 1, "allowed": []})
    assert store.read("s-students")["exam"] is None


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
    assert info["available"] is False and info["profiles"]["students"]["label"] == "Schüler"
    assert any(g["id"] == "youth" for g in info["groups"])
    started: list[int] = []
    app.state.spawn_catalog_update = lambda: started.append(1)
    assert client.post("/v1/catalog/update", headers=auth_headers).status_code == 202
    assert started == [1]
    from lmnsquid import catalog as cm

    with cm.build_lock(Path(settings.catalog_cache_dir)):
        assert client.post("/v1/catalog/update", headers=auth_headers).status_code == 409
    schema = client.get("/v1/schema", headers=auth_headers).json()
    assert "filter_settings" in schema and "exam_start" in schema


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

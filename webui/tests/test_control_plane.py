# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Plugin against real control planes (lmnsquid app, fake Docker) on a TLS listener.

Two connections, one of them down; fingerprint pinning; errors of the control plane as the
browser sees them; every API function through the plugin.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from conftest import WebUI, control_plane, free_port, needs_openssl

pytestmark = needs_openssl

TOKEN = "cp-token-0123456789abcdef0123456789"
INSTANCE = {
    "school": "default-school",
    "role": "teachers",
    "ad_group": "role-teacher",
    "realm": "DEV.LMSCHULE.DE",
    "visible_hostname": "proxy.dev.lmschule.de",
    "keytab_secret": "proxy.keytab",
    "image": "ghcr.io/faircomp/linuxmuster-squid:test",
}


@pytest.fixture
def cp(tmp_path: Path) -> Iterator[dict[str, Any]]:
    with control_plane(tmp_path / "cp", TOKEN) as info:
        yield info


def add(webui: WebUI, name: str, url: str, fingerprint: str, token: str = TOKEN) -> None:
    body = {"name": name, "url": url, "token": token, "fingerprint": fingerprint}
    status, data = webui.call("POST", "/api/lmn/squid/connections", body)
    assert status == 200, data


def test_two_servers_one_down(webui: WebUI, cp: dict[str, Any]) -> None:
    add(webui, "up", cp["url"], cp["fingerprint"])
    add(webui, "down", f"https://127.0.0.1:{free_port()}", cp["fingerprint"])
    assert webui.call("POST", "/api/lmn/squid/up/instances", INSTANCE)[0] == 200
    started = time.monotonic()
    status, body = webui.call("GET", "/api/lmn/squid/down/overview")
    assert time.monotonic() - started < 5
    assert (status, body["error"]) == (502, "unreachable")
    status, body = webui.call("GET", "/api/lmn/squid/up/overview")
    assert status == 200
    assert [i["name"] for i in body["instances"]] == ["default-school-teachers"]
    assert body["instances"][0]["state"]["running"] is True
    assert body["version"]


def test_wrong_fingerprint_sends_nothing(webui: WebUI, cp: dict[str, Any]) -> None:
    add(webui, "pinned", cp["url"], "00" * 32)
    before = len(cp["recorder"].seen)
    status, body = webui.call("GET", "/api/lmn/squid/pinned/overview")
    assert (status, body["error"]) == (502, "fingerprint")
    assert body["detail"]["seen"] == cp["fingerprint"]
    assert len(cp["recorder"].seen) == before  # not even a request without the token


def test_without_pin_the_self_signed_certificate_is_not_trusted(
    webui: WebUI, cp: dict[str, Any]
) -> None:
    add(webui, "nopin", cp["url"], "")
    status, body = webui.call("GET", "/api/lmn/squid/nopin/test")
    assert (status, body["error"]) == (502, "tls")
    assert cp["recorder"].seen == []


def test_wrong_token_is_502_not_401(webui: WebUI, cp: dict[str, Any]) -> None:
    """A 401/403 of the control plane must not look like an expired WebUI session."""
    add(webui, "badtoken", cp["url"], cp["fingerprint"], token="x" * 40)
    status, body = webui.call("GET", "/api/lmn/squid/badtoken/overview")
    assert (status, body["error"], body["status"]) == (502, "auth", 403)


def test_test_connection(webui: WebUI, cp: dict[str, Any]) -> None:
    add(webui, "a", cp["url"], cp["fingerprint"])
    status, body = webui.call("GET", "/api/lmn/squid/a/test")
    assert status == 200 and body["health"] == {"status": "ok"} and body["version"]
    # every request but /v1/health carried the token
    assert ("GET", "/v1/health", False) in cp["recorder"].seen
    assert ("GET", "/v1/version", True) in cp["recorder"].seen


def test_full_instance_lifecycle_through_the_plugin(webui: WebUI, cp: dict[str, Any]) -> None:
    add(webui, "a", cp["url"], cp["fingerprint"])
    base = "/api/lmn/squid/a/instances"
    name = "default-school-teachers"

    # create: field errors of the API come back per field
    status, body = webui.call("POST", base, {**INSTANCE, "realm": "lower.case"})
    assert status == 422
    assert body["detail"][0]["loc"][-1] == "realm"
    assert webui.call("POST", base, INSTANCE)[0] == 200
    assert webui.call("POST", base, INSTANCE)[0] == 200  # idempotent apply, like the API

    schema = webui.call("GET", "/api/lmn/squid/a/schema")[1]
    assert schema["instance"]["properties"]["http_port"]["default"] == 3128

    assert webui.call("GET", f"{base}/{name}")[1]["realm"] == "DEV.LMSCHULE.DE"
    status, body = webui.call("PATCH", f"{base}/{name}", {"http_port": 3130})
    assert status == 200 and body["instance"]["http_port"] == 3130
    status, body = webui.call("PATCH", f"{base}/{name}", {"krb5_clockskew_seconds": 1})
    assert status == 422

    for action in ("stop", "start", "restart"):
        assert webui.call("POST", f"{base}/{name}/{action}")[0] == 200, action
    assert webui.call("GET", f"{base}/{name}/status")[1]["running"] is True
    assert "started" in webui.call("GET", f"{base}/{name}/logs", query={"tail": "10"})[1]["logs"]
    status, body = webui.call("GET", f"{base}/{name}/logs/access", query={"grep": "teacher1"})
    assert status == 200 and "teacher1" in body["logs"]
    status, body = webui.call("GET", f"{base}/{name}/logs", query={"tail": "abc"})
    assert (status, body["field"]) == (422, "tail")
    assert webui.call("GET", f"{base}/{name}/logs", query={"tail": "0"})[0] == 422  # API rule

    # update / rollback
    status, body = webui.call(
        "POST", f"{base}/{name}/update", {"image": "ghcr.io/faircomp/linuxmuster-squid:new"}
    )
    assert status == 200 and body["updated"] is True
    assert webui.call("POST", f"{base}/{name}/rollback")[0] == 200
    assert webui.call("POST", "/api/lmn/squid/a/update-all")[0] == 200
    status, body = webui.call("POST", "/api/lmn/squid/a/reconcile")
    assert status == 200 and body["failed"] == []

    # delete keeping the logs
    status, _ = webui.call("DELETE", f"{base}/{name}", query={"keep_logs": "true"})
    assert status == 200
    assert f"lmnsquid-logs-{name}" in cp["docker"].volumes
    assert webui.call("GET", f"{base}/{name}")[0] == 404


@pytest.mark.parametrize("kind", ["blocklist", "noauth"])
def test_lists_through_the_plugin(webui: WebUI, cp: dict[str, Any], kind: str) -> None:
    add(webui, "a", cp["url"], cp["fingerprint"])
    base = "/api/lmn/squid/a/instances"
    name = "default-school-students"
    assert webui.call("POST", base, {**INSTANCE, "role": "students"})[0] == 200
    lst = f"{base}/{name}/{kind}"
    assert webui.call("GET", lst) == (200, {"name": name, "domains": []})
    assert webui.call("POST", lst, {"domain": "Example.ORG"})[1]["domains"] == [".example.org"]
    status, body = webui.call("POST", lst, {"domain": "10.0.0.1" if kind == "noauth" else "a b"})
    assert status == 422
    assert webui.call("POST", f"{lst}/reload")[0] == 200
    assert webui.call("DELETE", f"{lst}/.example.org")[1]["domains"] == []
    assert webui.call("DELETE", f"{lst}/.example.org")[0] == 404
    # a domain that could leave its path segment is refused before anything is sent
    seen = len(cp["recorder"].seen)
    status, body = webui.call("DELETE", f"{lst}/..")
    assert (status, body["error"]) == (422, "invalid")
    assert len(cp["recorder"].seen) == seen


def test_bad_instance_names_never_reach_the_api(webui: WebUI, cp: dict[str, Any]) -> None:
    add(webui, "a", cp["url"], cp["fingerprint"])
    seen = len(cp["recorder"].seen)
    for bad in ("..", "a%2F..", "x", "-lead", "a" * 70):
        status, body = webui.call("GET", f"/api/lmn/squid/a/instances/{bad}/status")
        assert (status, body["error"]) == (422, "invalid"), bad
    assert len(cp["recorder"].seen) == seen


def test_unknown_instance_is_404(webui: WebUI, cp: dict[str, Any]) -> None:
    add(webui, "a", cp["url"], cp["fingerprint"])
    status, body = webui.call("GET", "/api/lmn/squid/a/instances/nope-teachers")
    assert (status, body["error"], body["status"]) == (404, "http", 404)


def test_filter_through_the_plugin(webui: WebUI, cp: dict[str, Any]) -> None:
    """Category filter (ADR-022): catalog, settings, variants, own lists, lookup, stats, bulk."""
    add(webui, "a", cp["url"], cp["fingerprint"])
    base = "/api/lmn/squid/a/instances"
    for role in ("students", "teachers"):
        assert webui.call("POST", base, {**INSTANCE, "role": role})[0] == 200
    status, catalog = webui.call("GET", "/api/lmn/squid/a/catalog")
    assert status == 200 and catalog["profiles"]["students"]["categories"]
    assert catalog["available"] is False
    flt = f"{base}/default-school-students/filter"
    status, view = webui.call("GET", flt)
    assert (status, view["configured"]) == (200, False)
    status, body = webui.call(
        "PUT", flt, {"categories": ["porn"], "safesearch": {"google": True}, "junk": 1}
    )
    assert status == 200 and body["applied"] is True, body
    assert body["settings"]["categories"] == ["porn"]
    status, body = webui.call("PUT", flt, {"categories": ["nope"]})
    assert status == 422
    # variants pass through; an unknown one is the API's 422
    status, body = webui.call(
        "PUT", flt, {"categories": ["porn", "ads"], "variants": {"ads": "pro"}}
    )
    assert status == 200 and body["settings"]["variants"] == {"ads": "pro"}, body
    assert webui.call("PUT", flt, {"categories": ["ads"], "variants": {"ads": "x"}})[0] == 422
    # own categories and sources through the plugin
    own = "/api/lmn/squid/a/catalog/custom"
    status, body = webui.call("POST", f"{own}/categories", {"id": "own_x", "label": "Eigene"})
    assert status == 200, body
    status, body = webui.call("PUT", f"{own}/categories/own_x/domains", {"domains": ["a.example"]})
    assert (status, body["domains"]) == (200, ["a.example"])
    assert webui.call("GET", f"{own}/categories/own_x/domains")[1]["domains"] == ["a.example"]
    status, body = webui.call(
        "POST",
        f"{own}/sources",
        {
            "id": "own-l",
            "name": "L",
            "url": "http://plain.example/l",
            "category": "own_x",
            "license": "CC0",
            "junk": 1,
        },
    )
    assert status == 422
    seen = len(cp["recorder"].seen)
    assert webui.call("DELETE", f"{own}/categories/../x")[0] in (404, 422)
    assert webui.call("DELETE", f"{own}/categories/evil")[0] == 422
    assert len(cp["recorder"].seen) == seen
    assert webui.call("DELETE", f"{own}/categories/own_x")[0] == 200
    # lookup and statistics
    status, body = webui.call("GET", f"{flt}/lookup", query={"domain": "example.org"})
    # porn is active and there is no catalog yet: fail-closed, and the lookup says so
    assert status == 200 and body["rule"] == "catalog_unavailable" and body["blocked"]
    seen = len(cp["recorder"].seen)
    assert webui.call("GET", f"{flt}/lookup", query={"domain": "a b"})[0] == 422
    assert len(cp["recorder"].seen) == seen
    status, body = webui.call("GET", f"{flt}/stats", query={"days": "7"})
    assert status == 200 and body["total"] == {}
    # exceptions use the list endpoints
    lst = f"{base}/default-school-students/allowlist"
    assert webui.call("POST", lst, {"domain": "wiki.example"})[1]["domains"] == [".wiki.example"]
    assert webui.call("POST", f"{lst}/reload")[0] == 200
    # bulk: both instances plus one on an unknown connection, each with its own result
    targets = [
        {"conn": "a", "name": "default-school-students"},
        {"conn": "a", "name": "default-school-teachers"},
        {"conn": "zz", "name": "default-school-teachers"},
        {"conn": "a", "name": ".."},
    ]
    status, body = webui.call(
        "POST",
        "/api/lmn/squid/filter/bulk",
        {"targets": targets, "settings": {"categories": ["security", "doh"]}},
    )
    assert status == 200
    assert [r["ok"] for r in body["results"]] == [True, True, False, False]
    status, view = webui.call("GET", f"{base}/default-school-teachers/filter")
    assert view["settings"]["categories"] == ["security", "doh"]
    assert webui.call("POST", "/api/lmn/squid/filter/bulk", {"targets": []})[0] == 422
    assert (
        webui.call("POST", "/api/lmn/squid/filter/bulk", {"targets": targets, "settings": "x"})[0]
        == 422
    )


def test_an_old_control_plane_is_named_too_old(webui: WebUI, cp: dict[str, Any]) -> None:
    """An endpoint the control plane lacks (FastAPI's bare 404) is "zu alt", not "Not Found";
    an unknown instance on a current one stays a 404 with its own sentence."""
    from lmn_squid.client import ControlPlaneClient, ControlPlaneError

    add(webui, "a", cp["url"], cp["fingerprint"])
    conn = webui.handler.store.get("a")
    try:
        ControlPlaneClient(conn).request("GET", "/v1/no-such-endpoint")
    except ControlPlaneError as exc:
        assert exc.kind == "too_old" and "zu alt" in exc.message and exc.http_status() == 409
        assert exc.detail is None  # no trailing "Not Found" after the sentence
    else:
        raise AssertionError("no error")
    status, body = webui.call(
        "POST",
        "/api/lmn/squid/filter/bulk",
        {"targets": [{"conn": "a", "name": "nope-students"}], "settings": {"categories": []}},
    )
    assert body["results"][0]["error"] == "http" and body["results"][0]["status"] == 404

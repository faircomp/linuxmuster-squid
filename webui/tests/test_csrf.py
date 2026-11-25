# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-site requests: aj has no CSRF token, its session cookie no SameSite, and it parses
any body as JSON. Every state-changing endpoint requires Content-Type application/json and,
when the browser names one, an Origin (else Referer) of this WebUI."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest
from conftest import SAME_ORIGIN, WebUI

from lmn_squid import views

CONN = {
    "name": "schule-a",
    "url": "https://10.0.0.5:8443",
    "token": "s3cret-token-0123456789abcdef",
}


def env(**kw: Any) -> dict[str, Any]:
    data = dict(SAME_ORIGIN)
    for key, value in kw.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def test_every_state_changing_endpoint_is_guarded() -> None:
    handlers = [
        fn for fn in views.Handler.__dict__.values() if getattr(fn, "method", "") in
        ("post", "put", "patch", "delete")
    ]  # fmt: skip
    assert len(handlers) >= 15
    for fn in handlers:
        inner = fn
        while not getattr(inner, "global_admin_only", False) and hasattr(inner, "__wrapped__"):
            inner = inner.__wrapped__
        assert getattr(inner, "global_admin_only", False), fn.__name__


@pytest.mark.parametrize(
    ("headers", "status", "error"),
    [
        # the cross-site "simple request": form or fetch with text/plain, cookie included
        ({"CONTENT_TYPE": "text/plain"}, 415, "content_type"),
        ({"CONTENT_TYPE": "application/x-www-form-urlencoded"}, 415, "content_type"),
        ({"CONTENT_TYPE": "multipart/form-data; boundary=x"}, 415, "content_type"),
        ({"CONTENT_TYPE": None}, 415, "content_type"),
        ({"HTTP_ORIGIN": "https://evil.example"}, 403, "origin"),
        ({"HTTP_ORIGIN": "https://server.lmn.lan.evil.example"}, 403, "origin"),
        ({"HTTP_ORIGIN": "http://server.lmn.lan"}, 403, "origin"),  # other scheme
        ({"HTTP_ORIGIN": "https://server.lmn.lan:8443"}, 403, "origin"),  # other port
        ({"HTTP_ORIGIN": "null"}, 403, "origin"),
        ({"HTTP_ORIGIN": None, "HTTP_REFERER": "https://evil.example/page"}, 403, "origin"),
        # neither Origin nor Referer (cold check m4): the WebUI's own pages always send one
        ({"HTTP_ORIGIN": None}, 403, "origin"),
        ({"HTTP_ORIGIN": "", "HTTP_REFERER": ""}, 403, "origin"),
    ],
)
def test_cross_site_requests_are_refused_before_anything_happens(
    webui: WebUI, tmp_path: Path, headers: dict[str, Any], status: int, error: str
) -> None:
    got, body = webui.call("POST", "/api/lmn/squid/connections", CONN, env=env(**headers))
    assert (got, body["error"]) == (status, error)
    assert not (tmp_path / "etc" / "config.yml").exists()
    assert webui.call("POST", "/api/lmn/squid/connections", CONN)[0] == 200
    for method, path in (
        ("PUT", "/api/lmn/squid/connections/schule-a"),
        ("DELETE", "/api/lmn/squid/connections/schule-a"),
        ("POST", "/api/lmn/squid/schule-a/instances/s-teachers/restart"),
        ("PATCH", "/api/lmn/squid/schule-a/instances/s-teachers"),
        ("POST", "/api/lmn/squid/setup/start"),
    ):
        got, body = webui.call(method, path, CONN, env=env(**headers))
        assert (got, body["error"]) == (status, error), (method, path)
    assert webui.call("GET", "/api/lmn/squid/connections")[1][0]["name"] == "schule-a"


@pytest.mark.parametrize(
    "headers",
    [
        {},  # what the plugin's page sends
        {"HTTP_ORIGIN": "https://server.lmn.lan:443"},
        {"HTTP_ORIGIN": "https://SERVER.lmn.lan", "HTTP_HOST": "server.lmn.lan:443"},
        {"HTTP_ORIGIN": None, "HTTP_REFERER": "https://server.lmn.lan/view/lmn/squid"},
        {"CONTENT_TYPE": "Application/JSON"},
    ],
)
def test_own_page_is_accepted(webui: WebUI, headers: dict[str, Any]) -> None:
    assert webui.call("POST", "/api/lmn/squid/connections", CONN, env=env(**headers))[0] == 200


def test_reading_is_not_affected(webui: WebUI) -> None:
    got, _ = webui.call(
        "GET", "/api/lmn/squid/connections", env=env(CONTENT_TYPE=None, HTTP_ORIGIN="https://x")
    )
    assert got == 200


def test_trusted_domains_of_aj_are_accepted(webui: WebUI, monkeypatch: pytest.MonkeyPatch) -> None:
    aj = sys.modules["aj"]
    monkeypatch.setattr(
        aj, "config", types.SimpleNamespace(data={"trusted_domains": ["https://portal.lmn.lan"]}),
        raising=False,
    )  # fmt: skip
    ok = env(HTTP_ORIGIN="https://portal.lmn.lan")
    assert webui.call("POST", "/api/lmn/squid/connections", CONN, env=ok)[0] == 200
    bad = env(HTTP_ORIGIN="https://other.lmn.lan")
    assert webui.call("DELETE", "/api/lmn/squid/connections/schule-a", env=bad)[0] == 403

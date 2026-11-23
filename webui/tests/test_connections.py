# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Connection list: validation, storage (0600, atomic) and the token that never comes back."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from conftest import WebUI

from lmn_squid.connections import ConnectionConfigError, normalize_fingerprint, normalize_url

TOKEN = "s3cret-token-0123456789abcdef"
FP = "AB:" * 31 + "CD"


def conn(**kw: object) -> dict[str, object]:
    data: dict[str, object] = {
        "name": "schule-a",
        "display_name": "Schule A",
        "url": "https://10.0.0.5:8443",
        "token": TOKEN,
        "fingerprint": FP,
        "schools": "default-school, one",
    }
    data.update(kw)
    return data


def test_add_list_update_remove(webui: WebUI, tmp_path: Path) -> None:
    status, body = webui.call("POST", "/api/lmn/squid/connections", conn())
    assert status == 200
    assert body == {
        "name": "schule-a",
        "display_name": "Schule A",
        "url": "https://10.0.0.5:8443",
        "fingerprint": "ab" * 31 + "cd",
        "schools": ["default-school", "one"],
        "fqdn": "",
        "token_set": True,
    }
    path = tmp_path / "etc" / "config.yml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    # update without a token keeps the stored one
    status, body = webui.call(
        "PUT", "/api/lmn/squid/connections/schule-a", conn(token="", display_name="A")
    )
    assert status == 200 and body["display_name"] == "A" and body["token_set"]
    assert TOKEN in path.read_text()
    # the name is the identity: an update cannot rename
    status, body = webui.call(
        "PUT", "/api/lmn/squid/connections/schule-a", conn(name="other", token="")
    )
    assert body["name"] == "schule-a"
    assert webui.call("PUT", "/api/lmn/squid/connections/nope", conn())[0] == 404
    assert webui.call("DELETE", "/api/lmn/squid/connections/schule-a") == (
        200,
        {"removed": "schule-a"},
    )
    assert webui.call("DELETE", "/api/lmn/squid/connections/schule-a")[0] == 404
    assert webui.call("GET", "/api/lmn/squid/connections") == (200, [])
    assert not list(path.parent.glob(".config.*.tmp"))


def test_the_token_never_reaches_the_browser(webui: WebUI) -> None:
    answers = [
        webui.call("POST", "/api/lmn/squid/connections", conn()),
        webui.call("GET", "/api/lmn/squid/connections"),
        webui.call("PUT", "/api/lmn/squid/connections/schule-a", conn(token="")),
        webui.call("POST", "/api/lmn/squid/connections", conn()),  # duplicate -> 422
        webui.call("GET", "/api/lmn/squid/schule-a/test"),  # unreachable -> 502
    ]
    for status, body in answers:
        assert TOKEN not in json.dumps(body), (status, body)


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"name": "Bad Name"}, "name"),
        ({"name": "connections"}, "name"),
        ({"url": "http://10.0.0.5:8080"}, "url"),
        ({"url": "https://user:pw@10.0.0.5"}, "url"),
        ({"url": "https://10.0.0.5/v1"}, "url"),
        ({"url": "ftp://10.0.0.5"}, "url"),
        ({"token": "short"}, "token"),
        ({"token": "with space in the token"}, "token"),
        ({"fingerprint": "abc"}, "fingerprint"),
        ({"schools": ["../etc"]}, "schools"),
        ({"display_name": "x" * 65}, "display_name"),
    ],
)
def test_invalid_connection_is_422_with_field(
    webui: WebUI, override: dict[str, object], field: str
) -> None:
    status, body = webui.call("POST", "/api/lmn/squid/connections", conn(**override))
    assert status == 422
    assert body["field"] == field


def test_duplicate_name_is_refused(webui: WebUI) -> None:
    assert webui.call("POST", "/api/lmn/squid/connections", conn())[0] == 200
    status, body = webui.call("POST", "/api/lmn/squid/connections", conn())
    assert (status, body["field"]) == (422, "name")


def test_url_and_fingerprint_normalization() -> None:
    assert normalize_url("https://Proxy.Example:8443/") == "https://proxy.example:8443"
    assert normalize_url("https://[fd00::5]:8443") == "https://[fd00::5]:8443"
    assert normalize_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert normalize_fingerprint(FP) == "ab" * 31 + "cd"
    assert normalize_fingerprint("") == ""
    with pytest.raises(ConnectionConfigError):
        normalize_fingerprint("zz" * 32)


def test_unknown_connection_is_404_never_another_server(webui: WebUI) -> None:
    assert webui.call("POST", "/api/lmn/squid/connections", conn())[0] == 200
    for path in (
        "/api/lmn/squid/schule-b/overview",
        "/api/lmn/squid/SCHULE-A/overview",
        "/api/lmn/squid/connections/instances",
        "/api/lmn/squid/schule-b/instances/s-teachers",
    ):
        status, body = webui.call("GET", path)
        assert status == 404, path
        if body:
            assert body["error"] == "unknown_connection"


def test_hand_broken_file_is_reported_not_crashing(webui: WebUI, tmp_path: Path) -> None:
    path = tmp_path / "etc" / "config.yml"
    path.parent.mkdir(parents=True)
    path.write_text("connections: {}\n")
    status, body = webui.call("GET", "/api/lmn/squid/connections")
    assert status == 422 and "connections" in body["message"]

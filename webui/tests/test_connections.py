# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Connection list: validation, storage (0600, atomic) and the token that never comes back."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from conftest import WebUI

import yaml

from lmn_squid import connections
from lmn_squid.connections import (
    ConnectionConfigError,
    ConnectionStore,
    normalize_fingerprint,
    normalize_url,
)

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
    assert (status, body["error"]) == (409, "config")
    assert "'connections' muss eine Liste sein" in body["message"] and str(path) in body["message"]


# ------------------------------------------- M1: the token follows only its own server
def test_changing_url_or_pin_needs_the_token_again(webui: WebUI, tmp_path: Path) -> None:
    assert webui.call("POST", "/api/lmn/squid/connections", conn())[0] == 200
    for change in (
        {"url": "https://evil.example.org"},
        {"fingerprint": ""},
        {"fingerprint": "ee" * 32},
    ):
        status, body = webui.call(
            "PUT", "/api/lmn/squid/connections/schule-a", conn(token="", **change)
        )
        assert (status, body["field"], body["code"]) == (422, "token", "token_reentry"), change
        assert "Token erneut eingeben" in body["message"]
    stored = ConnectionStore(str(tmp_path / "etc" / "config.yml")).get("schule-a")
    assert (
        stored and stored.url == "https://10.0.0.5:8443" and stored.fingerprint == "ab" * 31 + "cd"
    )
    # with the token entered again the change is taken
    status, body = webui.call(
        "PUT",
        "/api/lmn/squid/connections/schule-a",
        conn(token="another-token-0123456789", url="https://10.0.0.6:8443"),
    )
    assert status == 200 and body["url"] == "https://10.0.0.6:8443"
    # unchanged address and pin: an empty token still keeps the stored one
    status, _ = webui.call(
        "PUT",
        "/api/lmn/squid/connections/schule-a",
        conn(token="", url="https://10.0.0.6:8443", display_name="B"),
    )
    assert status == 200


# --------------------------------------------- M5: a damaged file, one bad entry, version
def test_yaml_syntax_error_names_file_and_line(webui: WebUI, tmp_path: Path) -> None:
    path = tmp_path / "etc" / "config.yml"
    path.parent.mkdir(parents=True)
    path.write_text("connections:\n  - name: a\n    url: [unclosed\n")
    for method, url, body in (
        ("GET", "/api/lmn/squid/connections", None),
        ("POST", "/api/lmn/squid/connections", conn()),
        ("DELETE", "/api/lmn/squid/connections/a", None),
    ):
        status, answer = webui.call(method, url, body)
        assert (status, answer["error"]) == (409, "config"), (method, answer)
        assert (
            "kein gültiges YAML in Zeile" in answer["message"]
            and "Traceback" not in answer["message"]
        )


def test_one_bad_entry_does_not_block_the_others(webui: WebUI, tmp_path: Path) -> None:
    assert webui.call("POST", "/api/lmn/squid/connections", conn())[0] == 200
    assert webui.call("POST", "/api/lmn/squid/connections", conn(name="schule-b"))[0] == 200
    path = tmp_path / "etc" / "config.yml"
    data = yaml.safe_load(path.read_text())
    data["connections"].insert(1, {"name": "Bad_Name", "url": "https://x", "token": TOKEN})
    data["connections"].append(dict(data["connections"][0]))  # duplicate of schule-a
    path.write_text(yaml.safe_dump(data))
    status, body = webui.call("GET", "/api/lmn/squid/connections")
    assert status == 200
    assert [c["name"] for c in body] == ["schule-a", "_1", "schule-b", "_3"]
    broken = body[1]
    assert broken["broken"] is True and broken["display_name"] == "Bad_Name" and broken["problem"]
    assert "doppelter Name" in body[3]["problem"]
    assert TOKEN not in json.dumps(body)
    # the valid ones work: edit, delete; the broken entries stay untouched in the file
    status, _ = webui.call(
        "PUT",
        "/api/lmn/squid/connections/schule-b",
        conn(name="schule-b", token="", display_name="B"),
    )
    assert status == 200
    assert webui.call("DELETE", "/api/lmn/squid/connections/schule-b")[0] == 200
    assert "Bad_Name" in path.read_text()
    # the broken entry can be removed by its key
    assert webui.call("DELETE", "/api/lmn/squid/connections/_1") == (200, {"removed": "_1"})
    names = [c["name"] for c in webui.call("GET", "/api/lmn/squid/connections")[1]]
    assert names == ["schule-a", "_1"]  # the duplicate is entry 1 now
    assert "Bad_Name" not in path.read_text()


def test_format_version_and_migration_hook(webui: WebUI, tmp_path: Path) -> None:
    assert webui.call("POST", "/api/lmn/squid/connections", conn())[0] == 200
    path = tmp_path / "etc" / "config.yml"
    data = yaml.safe_load(path.read_text())
    assert data["version"] == connections.FORMAT_VERSION
    # a file of the 7.3.11 pre-releases (built as 7.3.10) (no version) is version 1
    del data["version"]
    path.write_text(yaml.safe_dump(data))
    assert [c["name"] for c in webui.call("GET", "/api/lmn/squid/connections")[1]] == ["schule-a"]
    # a newer format is refused with a sentence, never half-read
    data["version"] = connections.FORMAT_VERSION + 1
    path.write_text(yaml.safe_dump(data))
    status, body = webui.call("GET", "/api/lmn/squid/connections")
    assert status == 409 and "neueren Plugin" in body["message"]


def test_migrate_runs_on_every_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []

    def migrate(data: dict, version: int) -> dict:
        seen.append(version)
        return data

    monkeypatch.setattr(connections, "migrate", migrate)
    path = tmp_path / "c.yml"
    path.write_text("connections: []\n")
    ConnectionStore(str(path)).load()
    assert seen == [1]


# ----------------------------------------------- M6: a job changes only its own field
def test_set_fields_keeps_a_concurrent_edit(tmp_path: Path) -> None:
    store = ConnectionStore(str(tmp_path / "c.yml"))
    store.add(conn())
    stale = store.get("schule-a")  # what a job read at its start
    assert stale is not None
    store.update(
        "schule-a",
        conn(token="new-token-0123456789abcd", url="https://10.0.0.9:8443", display_name=""),
    )
    store.set_fields("schule-a", fqdn="proxy.lmn.lan")
    now = store.get("schule-a")
    assert now is not None
    assert (now.url, now.token, now.fqdn, now.display_name) == (
        "https://10.0.0.9:8443",
        "new-token-0123456789abcd",
        "proxy.lmn.lan",
        "",
    )
    assert store.set_fields("nope", fqdn="x.lmn.lan") is None


# --------------------------------------- lab 2026-11-24, B1: an edit keeps what it does not name
def test_update_keeps_fields_the_form_does_not_send(webui: WebUI, tmp_path: Path) -> None:
    data = conn(fqdn="proxy.lmn.lan")
    assert webui.call("POST", "/api/lmn/squid/connections", data)[0] == 200
    # the edit dialog of the 7.3.11 pre-releases sent no fqdn
    edit = {k: v for k, v in conn(token="", display_name="Neu").items() if k != "fqdn"}
    status, body = webui.call("PUT", "/api/lmn/squid/connections/schule-a", edit)
    assert status == 200 and body["fqdn"] == "proxy.lmn.lan" and body["display_name"] == "Neu"
    # every field works the same way: only display_name sent, the rest stays
    status, body = webui.call("PUT", "/api/lmn/squid/connections/schule-a", {"display_name": "X"})
    assert status == 200
    assert (body["url"], body["fingerprint"], body["schools"], body["fqdn"], body["token_set"]) == (
        "https://10.0.0.5:8443", "ab" * 31 + "cd", ["default-school", "one"], "proxy.lmn.lan", True,
    )  # fmt: skip
    # sent explicitly empty, a field is cleared
    status, body = webui.call(
        "PUT", "/api/lmn/squid/connections/schule-a", {"fqdn": "", "schools": []}
    )
    assert status == 200 and body["fqdn"] == "" and body["schools"] == []

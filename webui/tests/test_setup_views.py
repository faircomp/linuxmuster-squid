# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The setup endpoints: host key confirmation, precheck gate, no secret in any answer."""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import WebUI

from lmn_squid import jobs, precheck, sshsetup, views
from lmn_squid import sitefacts as site_mod

PASSWORD = "S3cret-ssh-pass!"
SCAN = {"keytype": "ssh-ed25519", "key": "AAAAC3Nz", "fingerprint": "SHA256:abcdef"}


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"spawned": []}
    views._HOSTKEYS.clear()
    result = precheck.Result()
    result.add("devices", "ok", "fine")
    seen["precheck"] = result
    monkeypatch.setattr(views.precheck, "run", lambda *a, **k: seen["precheck"])
    monkeypatch.setattr(views.jobs, "scan_host_key", lambda ip: dict(SCAN))
    monkeypatch.setattr(
        views.site_mod,
        "read_site",
        lambda: site_mod.Site("10.0.0.1", "lmn.lan", "LMN.LAN", "server"),
    )

    def spawn(
        kind: str, target: str, steps: Any, payload: dict[str, Any], locks: Any = None
    ) -> str:
        seen["spawned"].append((kind, target, dict(payload)))
        seen["locks"] = locks
        return "0123456789abcdef"

    monkeypatch.setattr(views.jobs, "spawn", spawn)
    return seen


def start_body(**kw: Any) -> dict[str, Any]:
    body = {
        "school": "default-school",
        "fqdn": "proxy.lmn.lan",
        "ip": "10.0.0.5",
        "user": "admin",
        "password": PASSWORD,
        "name": "proxy",
        "fingerprint": SCAN["fingerprint"],
    }
    body.update(kw)
    return body


def test_start_needs_a_confirmed_host_key(webui: WebUI, setup: dict[str, Any]) -> None:
    status, body = webui.call("POST", "/api/lmn/squid/setup/start", start_body())
    assert (status, body["error"]) == (409, "hostkey")
    assert webui.call("POST", "/api/lmn/squid/setup/hostkey", {"ip": "10.0.0.5"}) == (
        200,
        {"ip": "10.0.0.5", "keytype": "ssh-ed25519", "fingerprint": "SHA256:abcdef"},
    )
    status, body = webui.call(
        "POST", "/api/lmn/squid/setup/start", start_body(fingerprint="SHA256:other")
    )
    assert (status, body["error"]) == (409, "hostkey")
    assert setup["spawned"] == []
    status, body = webui.call("POST", "/api/lmn/squid/setup/start", start_body())
    assert (status, body) == (200, {"job": "0123456789abcdef"})
    kind, target, payload = setup["spawned"][0]
    assert (kind, target) == ("setup", "10.0.0.5")
    assert setup["locks"] == ["10.0.0.5", "proxy.lmn.lan"]  # shared with keytab jobs (M8)
    # the key the WebUI fetched, not one from the browser; the password only to the job
    assert (payload["keytype"], payload["key"]) == ("ssh-ed25519", "AAAAC3Nz")
    assert payload["password"] == PASSWORD and payload["serverip"] == "10.0.0.1"
    # a confirmed key is used once
    status, _ = webui.call("POST", "/api/lmn/squid/setup/start", start_body())
    assert status == 409


def test_failed_precheck_blocks_the_start(webui: WebUI, setup: dict[str, Any]) -> None:
    webui.call("POST", "/api/lmn/squid/setup/hostkey", {"ip": "10.0.0.5"})
    setup["precheck"].add("role", "error", "Rolle server bekommt ein Computerkonto")
    status, body = webui.call("POST", "/api/lmn/squid/setup/start", start_body())
    assert (status, body["error"]) == (409, "precheck")
    assert body["precheck"]["ok"] is False
    assert setup["spawned"] == []


def test_no_secret_in_any_answer(webui: WebUI, setup: dict[str, Any]) -> None:
    webui.call("POST", "/api/lmn/squid/setup/hostkey", {"ip": "10.0.0.5"})
    answers = [
        webui.call("POST", "/api/lmn/squid/setup/start", start_body(user="bad user")),
        webui.call("POST", "/api/lmn/squid/setup/start", start_body(name="Bad Name")),
        webui.call("POST", "/api/lmn/squid/setup/start", start_body()),
    ]
    for _, body in answers:
        assert PASSWORD not in json.dumps(body)


def test_hostkey_input_and_unreachable(webui: WebUI, monkeypatch: pytest.MonkeyPatch) -> None:
    assert webui.call("POST", "/api/lmn/squid/setup/hostkey", {"ip": "a;b"})[0] == 422

    def down(ip: str) -> dict[str, str]:
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(views.jobs, "scan_host_key", down)
    status, body = webui.call("POST", "/api/lmn/squid/setup/hostkey", {"ip": "10.0.0.5"})
    assert (status, body["error"]) == (502, "unreachable")


def test_job_state_is_read_from_the_job_dir(
    webui: WebUI, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = jobs.create("setup", "10.0.0.5", sshsetup.STEPS, str(tmp_path))
    original = jobs.status
    monkeypatch.setattr(views.jobs, "status", lambda j: original(j, str(tmp_path)))
    status, body = webui.call("GET", f"/api/lmn/squid/jobs/{job}")
    assert status == 200 and body["steps"][0]["id"] == "ssh"
    assert webui.call("GET", "/api/lmn/squid/jobs/0000000000000000")[0] == 404

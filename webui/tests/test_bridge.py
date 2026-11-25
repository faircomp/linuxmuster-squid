# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The activity bridge (ADR-023 addendum 2): the caller's identity comes from the kernel
(SO_PEERCRED), never from the request (except for root, the administrators' workers); limits;
the real unix socket; proxies of other schools and old control planes never fail a request.

Different UIDs on one socket need root: ``scripts/tests/webui_ajenti_it.sh`` runs that in a
container (teacher, student, nobody and root clients against one bridge), and
``scripts/tests/webui_bridge_systemd.sh`` with the built package under real systemd."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import WEBUI

from lmn_squid import activity_core, activity_scope, activity_views, bridge
from lmn_squid.client import ControlPlaneClient, ControlPlaneError
from lmn_squid.connections import ConnectionStore

USERS = [
    {
        "sAMAccountName": "dslehr01",
        "sophomorixRole": "teacher",
        "sophomorixSchoolname": "default-school",
        "schoolclasses": ["5a"],
        "projects": [],
    },
    {
        "sAMAccountName": "s5a1",
        "sophomorixRole": "student",
        "sophomorixSchoolname": "default-school",
        "schoolclasses": ["5a"],
        "projects": [],
    },
    {
        "sAMAccountName": "pgmadmin",
        "sophomorixRole": "schooladministrator",
        "sophomorixSchoolname": "default-school",
        "schoolclasses": [],
        "projects": [],
    },
]


class Dir:
    def person(self, name: str) -> Any:
        return next((u for u in USERS if u["sAMAccountName"] == name), None)

    def school_users(self, school: str) -> Any:
        return [u for u in USERS if u["sophomorixSchoolname"] == school]

    def project_groups(self, school: str, project: str) -> Any:
        return []


@pytest.fixture
def br(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    activity_scope.CACHE.clear()
    activity_core.forget_instances()
    lines: list[str] = []
    store = ConnectionStore(str(tmp_path / "config.yml"))
    service = activity_core.ActivityService(store, Dir, lines.append)
    b = bridge.Bridge(service)
    b.lines = lines  # type: ignore[attr-defined]
    b.store = store  # type: ignore[attr-defined]
    names = {2001: "dslehr01", 3001: "s5a1"}
    monkeypatch.setattr(bridge, "account_name", lambda uid: names.get(uid))
    yield b
    activity_scope.CACHE.clear()


def ask(
    b: Any,
    uid: int,
    path: str = "scope",
    identity: Any = None,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    raw = json.dumps(
        {
            "v": 1,
            "identity": identity,
            "method": method,
            "path": path,
            "query": {},
            "body": body or {},
        }
    ).encode()
    return b.handle(uid, raw)


def test_the_identity_comes_from_the_uid(br: Any) -> None:
    status, data = ask(br, 2001)
    assert status == 200 and data["role"] == "teacher" and data["user"] == "dslehr01"
    # a teacher's worker cannot claim to be someone else
    status, data = ask(br, 2001, identity="pgmadmin")
    assert status == 403 and data["error"] == "identity"
    assert any("uid=2001 refused" in ln for ln in br.lines)
    # the student gets nothing; an unknown UID neither
    assert ask(br, 3001)[0] == 403
    assert ask(br, 4242)[0] == 403
    # root (an administrator's worker) names the person, and must name one
    status, data = ask(br, 0, identity="pgmadmin")
    assert status == 200 and data["role"] == "schooladministrator"
    assert ask(br, 0)[0] == 403
    assert ask(br, 0, identity="../x")[0] == 403


def test_a_users_list_from_the_caller_is_never_trusted(br: Any) -> None:
    """The teacher's own students only, whatever list the request carries."""
    body = {
        "since": int(time.time()) - 60,
        "until": int(time.time()),
        "users": ["pgmadmin", "dslehr01"],
    }
    status, data = ask(br, 2001, path="query/users", method="POST", body=body)
    assert status == 200 and data["users"] == []
    assert any("all visible users" in ln and "dslehr01" in ln for ln in br.lines)


def test_only_root_drops_the_cache(br: Any) -> None:
    assert ask(br, 2001, path="admin/forget", method="POST")[0] == 403
    assert ask(br, 0, path="admin/forget", method="POST")[0] == 200


def test_rate_limit_per_uid(br: Any) -> None:
    statuses = [ask(br, 2001)[0] for _ in range(bridge.RATE_USER + 3)]
    assert statuses[: bridge.RATE_USER] == [200] * bridge.RATE_USER
    assert statuses[-1] == 429
    assert ask(br, 0, identity="pgmadmin")[0] == 200, "another UID is not limited by it"


def test_bad_requests(br: Any) -> None:
    assert br.handle(2001, b"not json")[0] == 400
    assert br.handle(2001, json.dumps({"v": 2}).encode())[0] == 400
    assert ask(br, 2001, method="DELETE")[0] == 400
    assert ask(br, 2001, path="nothing/here")[0] == 404
    assert ask(br, 2001, path="group/class/../../etc/members")[0] == 404


def test_other_schools_and_old_servers_never_fail_an_export(
    br: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lab A8: an old proxy (no activity log) or one tagged for another school blocked every
    export. Only a proxy that may hold data of the school counts."""
    store = br.store
    store.add({"name": "old", "url": "https://127.0.0.1:1", "token": "t" * 32})
    store.add({"name": "one", "url": "https://127.0.0.1:2", "token": "t" * 32, "schools": ["one"]})
    asked: list[str] = []

    def request(self: ControlPlaneClient, method: str, path: str, *a: Any, **k: Any) -> Any:
        asked.append(self.conn.name)
        if self.conn.name == "old":
            raise ControlPlaneError("too_old", "control plane too old", 404)
        raise ControlPlaneError("unreachable", "down")

    monkeypatch.setattr(ControlPlaneClient, "request", request)
    body = {"since": int(time.time()) - 3600, "until": int(time.time())}
    status, data = ask(br, 0, identity="pgmadmin", path="export", method="POST", body=body)
    assert status == 200, data
    assert data["csv"].startswith("time,user,domain")
    assert "one" not in asked, "a proxy of another school is not asked"
    # a proxy of this school that is down still refuses the export
    store.add(
        {
            "name": "here",
            "url": "https://127.0.0.1:3",
            "token": "t" * 32,
            "schools": ["default-school"],
        }
    )
    status, data = ask(br, 0, identity="pgmadmin", path="export", method="POST", body=body)
    assert status == 409 and [f["connection"] for f in data["unreachable"]] == ["here"]


def test_bridge_down_is_a_readable_503(tmp_path: Path) -> None:
    status, data = activity_views.bridge_call(
        "x", "GET", "scope", {}, {}, socket_path=str(tmp_path / "none.sock")
    )
    assert (status, data["error"]) == (503, "bridge_down")


def test_the_real_socket(tmp_path: Path) -> None:
    """bridge.py as a process on a unix socket, asked from this process (its own UID)."""
    users = [
        *USERS,
        {
            "sAMAccountName": os.environ.get("USER", "x"),
            "sophomorixRole": "student",
            "sophomorixSchoolname": "default-school",
            "schoolclasses": [],
            "projects": [],
        },
    ]
    directory = tmp_path / "ad.json"
    directory.write_text(json.dumps({"users": users}))
    sock = tmp_path / "activity.sock"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(WEBUI / "lmn_squid" / "bridge.py"),
            "--socket",
            str(sock),
            "--config",
            str(tmp_path / "config.yml"),
            "--directory-json",
            str(directory),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(100):
            if sock.exists():
                break
            time.sleep(0.05)
        assert oct(sock.stat().st_mode & 0o777) == "0o666"
        status, data = activity_views.bridge_call("", "GET", "scope", {}, {}, socket_path=str(sock))
        # this process's UID maps to a student (or to no AD user at all): nothing
        assert status == 403, data
        status, data = activity_views.bridge_call(
            "pgmadmin", "GET", "scope", {}, {}, socket_path=str(sock)
        )
        assert os.getuid() == 0 or (status == 403 and data["error"] == "identity")
        # an oversized request is cut off, the bridge stays up
        big = socket.socket(socket.AF_UNIX)
        big.connect(str(sock))
        try:
            big.sendall(b"x" * (bridge.MAX_REQUEST + 10))
        except OSError:
            pass
        big.shutdown(socket.SHUT_WR)
        answer = json.loads(big.recv(65536) or b"{}")
        big.close()
        assert answer.get("status") == 413
        assert (
            activity_views.bridge_call("", "GET", "scope", {}, {}, socket_path=str(sock))[0] == 403
        )
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_failing_ad_import_is_a_german_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lab B1: importing linuxmusterTools ran `net conf list`, which failed in the unit's
    sandbox; the CalledProcessError reached the page as a 500 with the class name."""
    import builtins
    import subprocess as sp

    real_import = builtins.__import__

    def failing(name: str, *a: Any, **k: Any) -> Any:
        if name.startswith("linuxmusterTools"):
            raise sp.CalledProcessError(1, ["/usr/bin/net", "conf", "list"])
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", failing)
    with pytest.raises(activity_scope.DirectoryError) as err:
        activity_scope.LdapDirectory()
    assert "CalledProcessError" not in str(err.value)
    assert str(err.value).startswith("Das Benutzerverzeichnis (AD) konnte nicht gelesen werden")


def test_an_unexpected_error_is_logged_with_uid_and_never_shown(
    br: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(activity_core.ActivityService, "handle_scope", boom)
    caplog.set_level("INFO")
    status, data = ask(br, 2001)
    assert status == 502 and data["error"] == "bridge"
    assert "RuntimeError" not in json.dumps(data) and "secret" not in json.dumps(data)
    assert data["message"].startswith("Interner Fehler des Dienstes der Internetnutzung")
    assert "uid=2001 identity=dslehr01 GET scope -> 502" in caplog.text
    assert "RuntimeError: secret detail" in caplog.text, "the detail goes to the journal"


def test_the_worker_never_passes_a_500_on(webui: Any) -> None:
    """Ajenti answers a 500 with its English 'Server error occured' dialog (lab B1)."""
    webui.activity.call = lambda *a, **k: (500, {"error": "bridge", "message": "x"})
    webui.as_role("teacher", granted={activity_views.PERM_ACTIVITY}, user="dslehr01")
    status, data = webui.call("GET", "/api/lmn/squid-activity/scope")
    assert status == 502 and data["error"] == "bridge"


def test_a_proxy_answer_too_large_is_export_too_large(
    br: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lab round 4: the proxies' size limit read 'a proxy cannot deliver its part'."""
    br.store.add({"name": "big", "url": "https://127.0.0.1:1", "token": "t" * 32})

    def request(self: ControlPlaneClient, method: str, path: str, *a: Any, **k: Any) -> Any:
        raise ControlPlaneError("too_large", "answer too large")

    monkeypatch.setattr(ControlPlaneClient, "request", request)
    body = {"since": int(time.time()) - 3600, "until": int(time.time())}
    status, data = ask(br, 0, identity="pgmadmin", path="export", method="POST", body=body)
    assert (status, data["error"]) == (409, "export_too_large")

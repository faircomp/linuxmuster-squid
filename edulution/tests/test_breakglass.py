# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cold check M1: when the AD cannot be read (a renewed DC certificate, a changed bind password,
the DC down), the settings that repair it must stay reachable for global administrators, and
nothing else may open up. The directory is the real LdapsDirectory against real sockets."""

from __future__ import annotations

import socket
import ssl
import threading
from pathlib import Path
from typing import Any, Iterator

import pytest
from conftest import Client, Probe, configure, free_port, make_cert, needs_openssl

from lmn_squid.activity_scope import CACHE
from lmn_squid.connections import ConnectionStore
from lmnsquid_edu import auth, server, settings as settings_mod
from lmnsquid_edu.ldapdir import LdapsDirectory

API = "/api/lmn/squid"


class LdapsStub:
    """A TLS server that answers every LDAP bind with invalidCredentials (49)."""

    def __init__(self, tmp: Path) -> None:
        crt, key = make_cert(tmp / "ldaps", cn="dc.example")
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(crt), str(key))
        self.fingerprint = settings_mod.cert_fingerprint(ssl.PEM_cert_to_DER_cert(crt.read_text()))
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            try:
                with self.ctx.wrap_socket(raw, server_side=True) as tls:
                    tls.settimeout(3)
                    data = tls.recv(4096)
                    # LDAPMessage: 30 len 02 01 <id> 60 ... (bindRequest) -> bindResponse 49
                    if len(data) > 5 and data[2] == 0x02 and data[3] == 0x01:
                        msg_id = data[4]
                        tls.sendall(bytes([0x30, 0x0C, 0x02, 0x01, msg_id, 0x61, 0x07,
                                           0x0A, 0x01, 0x31, 0x04, 0x00, 0x04, 0x00]))  # fmt: skip
                        tls.settimeout(0.2)
                        tls.recv(4096)
            except (OSError, ssl.SSLError):
                pass


@pytest.fixture
def broken(tmp_path: Path, request: Any) -> Iterator[dict[str, Any]]:
    """The plugin with the real LDAPS directory, broken in the way the test names."""
    CACHE.clear()
    sstore = settings_mod.SettingsStore(str(tmp_path / "data" / "settings.json"))
    configure(sstore)
    stub = LdapsStub(tmp_path)
    mode = request.param
    if mode == "pin":  # the DC's certificate was renewed: the pin no longer matches
        sstore.update({"ldap_url": f"ldaps://127.0.0.1:{stub.port}", "ldap_fingerprint": "0" * 64})
    elif mode == "bind":  # the bind password was changed
        sstore.update(
            {"ldap_url": f"ldaps://127.0.0.1:{stub.port}", "ldap_fingerprint": stub.fingerprint}
        )
    else:  # the DC does not answer
        sstore.update(
            {"ldap_url": f"ldaps://127.0.0.1:{free_port()}", "ldap_fingerprint": "ab" * 32}
        )
    app = server.App(
        store=ConnectionStore(str(tmp_path / "data" / "connections.yml")),
        settings_store=sstore,
        verify=auth.Verifier(Probe()),
        directory_factory=lambda: LdapsDirectory(sstore.load()),
        job_dir=str(tmp_path / "jobs"),
    )
    handler = type("H", (server.Handler,), {"app": app})
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield {
            "client": Client(httpd.server_address[1]),
            "settings": sstore,
            "stub": stub,
            "mode": mode,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()


@needs_openssl
@pytest.mark.parametrize("broken", ["pin", "bind", "unreachable"], indirect=True)
def test_the_settings_repair_the_directory_and_nothing_else_opens(broken: dict[str, Any]) -> None:
    c = broken["client"]
    # the page learns why, and that the settings are the way out
    status, me = c.call("GET", API + "/whoami")
    assert status == 200 and me["manage"] is True
    assert "Schulserver und Verzeichnis" in me["directory_error"]
    # the settings answer: read, test (a German result, no 503), fetch a certificate, save
    status, data = c.call("GET", API + "/settings")
    assert status == 200 and data["configured"] is True
    status, data = c.call("POST", API + "/settings/test", {})
    assert status == 200 and data["ok"] is False and data["message"]
    repaired = {"ldap_url": f"ldaps://127.0.0.1:{broken['stub'].port}",
                "ldap_fingerprint": broken["stub"].fingerprint, "password": "new-bind-pw"}  # fmt: skip
    if broken["mode"] != "unreachable":
        status, data = c.call(
            "POST", API + "/settings/ldap-cert", {"ldap_url": repaired["ldap_url"]}
        )
        assert status == 200 and data["fingerprint"] == settings_mod.colon(
            broken["stub"].fingerprint
        )
    status, data = c.call("PUT", API + "/settings", repaired)
    assert status == 200 and data["ldap_fingerprint"] == settings_mod.colon(
        broken["stub"].fingerprint
    )
    stored = broken["settings"].load()
    assert (
        stored.bind_password == "new-bind-pw"
        and stored.ldap_fingerprint == broken["stub"].fingerprint
    )
    # nothing else opens up while the AD cannot be read
    for method, path in (("GET", "/connections"), ("POST", "/connections"), ("GET", "/jobs"),
                         ("POST", "/dc/hostkey"), ("GET", "/site"), ("POST", "/filter/bulk")):  # fmt: skip
        status, data = c.call(method, API + path, {} if method != "GET" else None)
        assert status == 503 and data["error"] == "directory", (method, path, status, data)
        assert "Schulserver und Verzeichnis" in data["message"]
    # the break-glass is for global administrators of the verified session only
    for token in ("tok-pgm", "tok-lehr01", "tok-student"):
        status, data = c.call("PUT", API + "/settings", repaired, token=token)
        assert status == 403 and data["error"] == "role", token
    status, _ = c.call("PUT", API + "/settings", repaired, token=None, user="global-admin")
    assert status == 401  # a header without the session's token
    status, _ = c.call("PUT", API + "/settings", repaired, token="tok-student", user="global-admin")
    assert status == 401  # another person's token
    status, _ = c.call(
        "PUT", API + "/settings", repaired, headers={"Origin": "https://evil.example"}
    )
    assert status == 403  # CSRF as always
    # the activity view is closed as before (no role from the AD: 503, never a fallback)
    status, data = c.call("GET", "/api/lmn/squid-activity/scope", token="tok-lehr01")
    assert status == 503 and data["error"] == "directory"


@needs_openssl
@pytest.mark.parametrize("broken", ["pin"], indirect=True)
def test_breakglass_repairs_only_the_configured_host(broken: dict[str, Any]) -> None:
    """Recheck finding 1: while the AD cannot be read, a session that is (still) in
    role-globaladministrator must not move the directory to a server of its own."""
    c = broken["client"]
    before = broken["settings"].load()
    for change in (
        {"ldap_url": "ldaps://10.9.9.9", "ldap_fingerprint": "cd" * 32},
        {"ldap_url": "ldaps://evil.example:636"},
        {"dc_host": "10.9.9.9"},
        {"base_dn": "DC=evil,DC=example"},
        {"bind_dn": "CN=x,DC=dev,DC=lmschule,DC=de"},
    ):
        status, data = c.call("PUT", API + "/settings", change)
        assert status == 403 and data["error"] == "breakglass", (change, status, data)
    status, data = c.call("POST", API + "/settings/ldap-cert", {"ldap_url": "ldaps://10.9.9.9"})
    assert status == 403 and data["error"] == "breakglass"
    assert broken["settings"].load() == before
    # unchanged values may be sent along (the form sends all fields); same host, other port: ok
    status, data = c.call(
        "PUT",
        API + "/settings",
        {"dc_host": before.dc_host, "base_dn": before.base_dn, "bind_dn": before.bind_dn,
         "ldap_url": f"ldaps://127.0.0.1:{broken['stub'].port}",
         "ldap_fingerprint": broken["stub"].fingerprint},
    )  # fmt: skip
    assert status == 200, data

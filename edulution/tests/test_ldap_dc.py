# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""LDAPS pinning, the memberOf rules of linuxmusterTools, the DC login and the DC agent."""

from __future__ import annotations

import base64
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import APP_ROOT, configure, make_cert, needs_openssl

from lmn_squid.activity_scope import DirectoryError
from lmnsquid_edu import dc, ldapdir, settings as settings_mod

S = "OU=default-school,OU=SCHOOLS,DC=dev,DC=lmschule,DC=de"


def test_classes_and_projects_from_member_of_like_linuxmustertools() -> None:
    member_of = [
        f"CN=5a,OU=5a,OU=Students,{S}",
        f"CN=10b,OU=10b,OU=Students,{S}",
        f"CN=students,OU=Students,{S}",  # no '-students,' marker in default-school
        f"CN=one-students,OU=Students,{S}",
        f"CN=5a-parents,OU=5a,OU=Students,{S}",
        f"CN=p_robotik,OU=Projects,{S}",
        f"CN=teachers,OU=Teachers,{S}",
    ]
    assert ldapdir.projects(member_of) == ["p_robotik"]
    # role groups that slip through the DN rule are dropped later by activity_scope
    assert "5a" in ldapdir.schoolclasses(member_of)
    assert "one-students" not in ldapdir.schoolclasses(member_of)
    assert "5a-parents" not in ldapdir.schoolclasses(member_of)


class TlsRecorder:
    """A TLS server that records what a client sends after the handshake."""

    def __init__(self, tmp: Path) -> None:
        crt, key = make_cert(tmp / "ldaps", cn="dc.example")
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(crt), str(key))
        der = ssl.PEM_cert_to_DER_cert(crt.read_text())
        self.fingerprint = settings_mod.cert_fingerprint(der)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.received = b""
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            try:
                with self.ctx.wrap_socket(raw, server_side=True) as tls:
                    tls.settimeout(2)
                    try:
                        while chunk := tls.recv(4096):
                            self.received += chunk
                    except (OSError, ssl.SSLError):
                        pass
            except (OSError, ssl.SSLError):
                pass


@needs_openssl
def test_ldaps_pin_mismatch_sends_no_bind(tmp_path: Path) -> None:
    srv = TlsRecorder(tmp_path)
    store = settings_mod.SettingsStore(str(tmp_path / "s.json"))
    configure(store, password="the-bind-password")
    store.update({"ldap_url": f"ldaps://127.0.0.1:{srv.port}", "ldap_fingerprint": "cd" * 32})
    directory = ldapdir.LdapsDirectory(store.load())
    with pytest.raises(DirectoryError, match="passt nicht"):
        directory.person("dslehr01")
    time.sleep(0.3)
    # nothing but an unbind (LDAP tag 0x42): neither the bind DN nor the password
    assert b"the-bind-password" not in srv.received and b"binduser" not in srv.received
    # an unbind request carries only its message id (ldap3 counts them per process)
    assert srv.received == b"" or (
        len(srv.received) == 7
        and srv.received[:4] == b"0\x05\x02\x01"
        and srv.received[5:] == b"B\x00"
    )
    # with the right pin the bind (with the password) is sent; the stub never answers it
    store.update({"ldap_fingerprint": srv.fingerprint})
    with pytest.raises(DirectoryError):
        ldapdir.LdapsDirectory(store.load()).person("dslehr01")
    time.sleep(0.3)
    assert b"the-bind-password" in srv.received
    cert = ldapdir.fetch_certificate(f"ldaps://127.0.0.1:{srv.port}")
    assert cert["fingerprint"] == settings_mod.colon(srv.fingerprint)
    assert "dc.example" in cert["subject"]


def test_unconfigured_directory_says_so(tmp_path: Path) -> None:
    with pytest.raises(DirectoryError, match="noch nicht eingerichtet"):
        ldapdir.LdapsDirectory(settings_mod.Settings())


# ------------------------------------------------------------------ DC login
def test_dc_login_needs_the_confirmed_key_and_is_used_once() -> None:
    dc._HOSTKEYS["10.0.0.1"] = (time.monotonic(), {"keytype": "ssh-ed25519", "key": "AAAA",
                                                   "fingerprint": "SHA256:abc"})  # fmt: skip
    body = {"user": "root", "password": "pw", "fingerprint": "SHA256:abc"}
    with pytest.raises(dc.DcError) as err:
        dc.login_from_body("10.0.0.1", {**body, "fingerprint": "SHA256:other"}, consume=False)
    assert err.value.code == "dc_hostkey"
    with pytest.raises(dc.DcError) as err:
        dc.login_from_body("10.0.0.1", {**body, "user": "bad user"}, consume=False)
    assert err.value.code == "dc_auth"
    login = dc.login_from_body("10.0.0.1", body, consume=False)  # a precheck keeps it
    assert login.sudo_password == "pw" and login.key == "AAAA"
    dc.login_from_body("10.0.0.1", body, consume=True)
    with pytest.raises(dc.DcError):
        dc.login_from_body("10.0.0.1", body, consume=True)
    dc._HOSTKEYS["10.0.0.1"] = (time.monotonic() - dc.HOSTKEY_TTL - 1, {"fingerprint": "x"})
    with pytest.raises(dc.DcError):
        dc.login_from_body("10.0.0.1", {**body, "fingerprint": "x"}, consume=False)


# ------------------------------------------------------------------ DC agent
def agent(
    action: str, args: dict[str, Any], tmp_path: Path, stubs: dict[str, str]
) -> dict[str, Any]:
    """dc_agent.py with stubbed samba-tool/ldbsearch and site files, as a subprocess (main()
    without the root check, which the stubs make unnecessary)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in stubs.items():
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bindir / name).chmod(0o755)
    code = (
        "import sys, json; sys.path.insert(0, sys.argv[1]);"
        "from lmn_squid import sitefacts, precheck, keytab;"
        f"sitefacts.read_site.__defaults__=({str(tmp_path / 'setup.ini')!r},);"
        f"sitefacts.schools.__defaults__=({str(tmp_path / 'conf')!r},);"
        "import dc_agent; print(dc_agent.MARK + json.dumps(dc_agent.main(sys.argv[1:])))"
    )
    (tmp_path / "setup.ini").write_text(
        "[setup]\nserverip = 10.0.0.1\ndomainname = dev.lmschule.de\nrealm = DEV.LMSCHULE.DE\n"
        "servername = server\n"
    )
    (tmp_path / "conf" / "default-school").mkdir(parents=True, exist_ok=True)
    encoded = base64.b64encode(json.dumps(args).encode()).decode()
    res = subprocess.run(
        [sys.executable, "-c", code, str(APP_ROOT / "app" / "lmnsquid_edu"), action, encoded],
        capture_output=True,
        text=True,
        env={"PATH": f"{bindir}:/usr/bin:/bin", "PYTHONPATH": str(APP_ROOT / "app")},
        timeout=60,
    )
    line = [x for x in res.stdout.splitlines() if x.startswith(dc.MARK)]
    assert line, res.stdout + res.stderr
    return json.loads(line[-1][len(dc.MARK) :])


def test_agent_site_and_refusals(tmp_path: Path) -> None:
    out = agent("site", {}, tmp_path, {})
    assert out["site"]["serverip"] == "10.0.0.1" and out["site"]["schools"] == ["default-school"]
    out = agent("keytab", {"fqdn": "p.dev.lmschule.de", "account": "squid-other"}, tmp_path, {})
    assert "passt nicht" in out["error"]
    out = agent("disable", {"account": "Administrator"}, tmp_path, {})
    assert out["ok"] is False
    assert "unknown action" in agent("rm", {}, tmp_path, {})["error"]


def test_agent_refuses_a_foreign_account(tmp_path: Path) -> None:
    """The same KeytabError text as on the WebUI: a foreign account is never reused."""
    show = "echo 'dn: CN=squid-p,CN=Users,DC=x'; echo 'description: something else'"
    out = agent(
        "keytab",
        {"fqdn": "p.dev.lmschule.de", "account": "squid-p", "drop_old": False},
        tmp_path,
        {"samba-tool": f'case "$2" in show) {show};; *) exit 9;; esac'},
    )
    assert "wird nicht verwendet" in out["error"]


def test_agent_is_root_only(tmp_path: Path) -> None:
    res = subprocess.run(
        [sys.executable, str(APP_ROOT / "app" / "lmnsquid_edu" / "dc_agent.py"), "site"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 1 and "nicht als root" in res.stdout


def test_bundle_holds_what_the_agent_imports() -> None:
    names = {name for _, name in dc._bundle()}
    for module in ("keytab", "precheck", "sitefacts", "runtime", "client", "connections"):
        assert f"lmn_squid/{module}.py" in names
    assert {"dc_agent.py", "provision-keytab.sh"} <= names


def test_a_keytab_job_uses_one_ssh_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """G5: the target check and the key of one keytab job share one SSH session to the DC;
    it is closed (upload removed, sudo dropped) once, at the end."""
    connects: list[str] = []
    runs: list[str] = []

    class Client:
        def close(self) -> None:
            runs.append("close")

    class Remote:
        def __init__(self, client: Any, user: str, sudo: str) -> None:
            pass

        def run(self, script: str, **kw: Any) -> tuple[int, str]:
            runs.append(script)
            return 0, ""

    def agent(remote: Any, action: str, args: dict[str, Any], made: list[str]) -> dict[str, Any]:
        made[:] = ["/tmp/lmn-squid-dc.AbCdEf12"]
        runs.append(action)
        if action == "keytab_target":
            return {"precheck": {"checks": [{"id": "dns_a", "status": "ok", "message": "ok"}]}}
        return {"keytab": base64.b64encode(b"\x05\x02").decode(), "state": "vorhanden",
                "rotate": "keep", "was_disabled": False}  # fmt: skip

    monkeypatch.setattr(dc.sshsetup, "Remote", Remote)
    monkeypatch.setattr(dc, "_agent", agent)
    login = dc.DcLogin("10.0.0.1", "root", "pw", "pw", "ssh-ed25519", "AAAA")
    session = dc.DcSession(login, lambda *a: connects.append(a[0]) or Client())
    assert dc.keytab_check(session)("p.x.de", "10.0.0.5", "", "squid-p").ok
    assert dc.keytab_maker(session)("p.x.de", "squid-p", False)[1] == "vorhanden"
    session.close()
    session.close()
    assert connects == ["10.0.0.1"]
    assert runs == [
        "keytab_target",
        "keytab",
        "rm -rf /tmp/lmn-squid-dc.AbCdEf12",
        "sudo -K",
        "close",
    ]


def test_login_check_uses_the_session_of_the_action(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recheck finding 3: the login check (SSH + sudo) runs in the session the keytab then
    uses; a refused sudo or SSH login is dc_auth."""
    connects: list[str] = []
    status = {"true": 1}

    class Remote:
        def __init__(self, *a: Any) -> None:
            pass

        def run(self, script: str, **kw: Any) -> tuple[int, str]:
            return status.get(script, 0), ""

    monkeypatch.setattr(dc.sshsetup, "Remote", Remote)
    monkeypatch.setattr(dc, "_agent", lambda *a: {"precheck": {"checks": []}})
    login = dc.DcLogin("10.0.0.1", "admin", "pw", "pw", "ssh-ed25519", "AAAA")

    class Client:
        def close(self) -> None:
            pass

    session = dc.DcSession(login, lambda *a: connects.append(a[0]) or Client())
    with pytest.raises(dc.DcError) as err:
        session.login_check()
    assert err.value.code == "dc_auth" and "sudo" in err.value.message
    status["true"] = 0
    session.login_check()
    session.agent("keytab_target", {})
    assert connects == ["10.0.0.1"]

    def refuse(*a: Any) -> Any:
        raise RuntimeError("Authentication failed.")

    with pytest.raises(dc.DcError) as err:
        dc.DcSession(login, refuse).login_check()
    assert err.value.code == "dc_auth"

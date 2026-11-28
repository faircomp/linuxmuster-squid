# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""D0: every abort condition of the precheck, against a fake DC (devices.csv is only read)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lmn_squid import precheck
from lmn_squid import sitefacts as site_mod

INI_EXCERPT = """
[computerrole.iponly]
	DEVICE_SHORT = ip
        COMPUTER_ACCOUNT = FALSE
[computerrole.server]
	DEVICE_SHORT = srv
        COMPUTER_ACCOUNT = TRUE   # comment
[computerrole.router]
        COMPUTER_ACCOUNT = FALSE
[WEBUI]
	COMPUTER_ACCOUNT = TRUE
"""

DEVICES = """# room;hostname;group;mac;ip;;;;role;;pxe
server;server;nopxe;00:00:00:00:00:01;10.0.0.1;;;;addc;;0
server;proxy;nopxe;00:00:00:00:00:02;10.0.0.5;;;;iponly;;0
r100;pc01;win11;00:00:00:00:00:03;10.0.100.1;;;;classroom-studentcomputer;;1
"""


class FakeEnv(precheck.Environment):
    def __init__(self) -> None:
        self.devices = DEVICES
        self.a = {"proxy.lmn.lan": ["10.0.0.5"]}
        self.ptr = {"10.0.0.5": ["proxy.lmn.lan"]}
        self.ldap: dict[str, list[str]] = {}
        self.ips = ["10.0.0.1", "127.0.0.1"]
        self.reads: list[str] = []

    def site(self) -> site_mod.Site:
        return site_mod.Site("10.0.0.1", "lmn.lan", "LMN.LAN", "server")

    def devices_text(self, school: str) -> str:
        self.reads.append(school)
        return self.devices

    def roles(self) -> dict[str, bool]:
        return {"iponly": False, "server": True, "router": False, "addc": True}

    def resolve_a(self, fqdn: str) -> list[str]:
        return self.a.get(fqdn, [])

    def resolve_ptr(self, ip: str) -> list[str]:
        return self.ptr.get(ip, [])

    def accounts_with(self, filter_: str) -> list[str]:
        return self.ldap.get(filter_, [])

    def local_ips(self) -> list[str]:
        return self.ips


def run(env: FakeEnv, **kw: Any) -> precheck.Result:
    args: dict[str, Any] = {
        "school": "default-school",
        "fqdn": "proxy.lmn.lan",
        "ip": "10.0.0.5",
        "account": "squid-proxy",
    }
    args.update(kw)
    return precheck.run(env=env, **args)


def statuses(res: precheck.Result) -> dict[str, str]:
    return {c.id: c.status for c in res.checks}


def errors(res: precheck.Result) -> dict[str, str]:
    return {c.id: c.message for c in res.checks if c.status == "error"}


def test_all_good() -> None:
    env = FakeEnv()
    res = run(env)
    assert res.ok, errors(res)
    assert statuses(res) == {
        "domain": "ok",
        "not_dc": "ok",
        "connection": "ok",
        "devices": "ok",
        "role": "ok",
        "dns_a": "ok",
        "dns_ptr": "ok",
        "computer_account": "ok",
        "spn": "ok",
        "client_net": "hint",
    }
    assert res.facts["realm"] == "LMN.LAN"
    assert env.reads == ["default-school"]  # read, never written


@pytest.mark.parametrize(
    ("change", "check", "words"),
    [
        (
            lambda e: setattr(
                e,
                "devices",
                DEVICES.replace("server;proxy;", "server;other;").replace("10.0.0.5", "10.0.0.6"),
            ),
            "devices",
            ["Kein Eintrag", "iponly", "linuxmuster-import-devices"],
        ),
        (
            lambda e: setattr(
                e, "devices", DEVICES + "server;proxy2;nopxe;x;10.0.0.5;;;;iponly;;0\n"
            ),
            "devices",
            ["Mehrere Einträge"],
        ),
        (
            lambda e: setattr(e, "devices", DEVICES.replace("10.0.0.5", "10.0.0.6")),
            "devices",
            ["passen nicht"],
        ),
        (
            lambda e: setattr(e, "devices", DEVICES.replace(";iponly;", ";server;")),
            "role",
            ["Computerkonto", "iponly"],
        ),
        (
            lambda e: setattr(e, "devices", DEVICES.replace(";iponly;", ";mystery;")),
            "role",
            ["unbekannt"],
        ),
        (lambda e: e.a.clear(), "dns_a", ["A-Eintrag", "linuxmuster-import-devices"]),
        (lambda e: e.ptr.clear(), "dns_ptr", ["PTR", "linuxmuster-import-devices"]),
        (
            lambda e: e.ldap.update({"(sAMAccountName=proxy$)": ["PROXY$"]}),
            "computer_account",
            ["PROXY$", "iponly"],
        ),
        (
            lambda e: e.ldap.update({"(servicePrincipalName=host/proxy.lmn.lan)": ["PROXY$"]}),
            "spn",
            ["host/proxy.lmn.lan auf PROXY$"],
        ),
        (
            lambda e: e.ldap.update({"(servicePrincipalName=HTTP/proxy.lmn.lan)": ["other"]}),
            "spn",
            ["HTTP/proxy.lmn.lan auf other"],
        ),
    ],
)
def test_each_abort_names_the_fix(change: Any, check: str, words: list[str]) -> None:
    env = FakeEnv()
    change(env)
    res = run(env)
    assert not res.ok
    message = errors(res)[check]
    for word in words:
        assert word in message, message


def test_own_service_account_is_no_conflict() -> None:
    env = FakeEnv()
    env.ldap["(servicePrincipalName=HTTP/proxy.lmn.lan)"] = ["squid-proxy"]
    assert run(env).ok


@pytest.mark.parametrize(
    ("kw", "check"),
    [
        ({"ip": "10.0.0.1"}, "not_dc"),
        ({"fqdn": "server.lmn.lan"}, "not_dc"),
        ({"fqdn": "proxy.other.lan"}, "domain"),
        ({"fqdn": "proxy"}, "input"),
        ({"fqdn": "proxy.lmn.lan;rm"}, "input"),
        ({"ip": "10.0.0.256"}, "input"),
        ({"ip": "fe80::1"}, "input"),
        ({"school": "../etc"}, "input"),
    ],
)
def test_input_and_target_aborts(kw: dict[str, str], check: str) -> None:
    res = run(FakeEnv(), **kw)
    assert check in errors(res)


def test_local_address_of_the_dc_is_refused() -> None:
    env = FakeEnv()
    env.ips.append("10.0.0.5")
    assert "not_dc" in errors(run(env))


def test_known_connection_is_refused() -> None:
    res = precheck.run(
        "default-school", "proxy.lmn.lan", "10.0.0.5", "squid-proxy", ["10.0.0.5"], FakeEnv()
    )
    assert "connection" in errors(res)


def test_setting_up_the_same_connection_again() -> None:
    """Lab 2026-11-24, point 1: a re-setup of the same host under the same name is said so."""
    for same in (("proxy", "10.0.0.5", ""), ("proxy", "proxy.lmn.lan", "proxy.lmn.lan")):
        res = run(FakeEnv(), same_name=same)
        check = next(c for c in res.checks if c.id == "connection")
        assert check.status == "ok" and "besteht schon" in check.message, same
    res = run(FakeEnv(), same_name=("proxy", "10.0.0.9", "other.lmn.lan"))
    assert "anderen Namen" in errors(res)["connection"]


def test_unreadable_devices_csv() -> None:
    class Broken(FakeEnv):
        def devices_text(self, school: str) -> str:
            raise PermissionError(13, "Permission denied")

    assert "nicht lesbar" in errors(run(Broken()))["devices"]


def test_ldbsearch_output_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    out = (
        "# record 1\ndn: CN=PROXY,OU=Devices,DC=lmn,DC=lan\nsAMAccountName: PROXY$\n\n"
        "# record 2\ndn: CN=x\nsAMAccountName: other\n\n# returned 2 records\n"
    )

    class Done:
        stdout = out

    calls: list[list[str]] = []
    monkeypatch.setattr(precheck.subprocess, "run", lambda argv, **kw: calls.append(argv) or Done())
    records = precheck.ldbsearch("(sAMAccountName=proxy$)", ["sAMAccountName"])
    assert [r["sAMAccountName"] for r in records] == [["PROXY$"], ["other"]]
    assert calls[0][:3] == ["ldbsearch", "-H", precheck.SAM_LDB]  # an argument list, no shell


def test_site_facts(tmp_path: Path) -> None:
    ini = tmp_path / "setup.ini"
    ini.write_text(
        "[setup]\nserverip = 10.0.0.1\ndomainname = LMN.lan\nrealm = LMN.LAN\nservername = server\n"
    )
    site = site_mod.read_site(str(ini))
    assert (site.serverip, site.domain, site.realm, site.server_fqdn) == (
        "10.0.0.1",
        "lmn.lan",
        "LMN.LAN",
        "server.lmn.lan",
    )
    with pytest.raises(site_mod.SiteError):
        site_mod.read_site(str(tmp_path / "missing.ini"))
    roles = tmp_path / "sophomorix.ini"
    roles.write_text(INI_EXCERPT)
    assert site_mod.computer_account_roles(str(roles)) == {
        "iponly": False,
        "server": True,
        "router": False,
    }
    conf = tmp_path / "sophomorix"
    for school in ("one", "default-school", "Bad Name"):
        (conf / school).mkdir(parents=True)
    assert site_mod.schools(str(conf)) == ["default-school", "one"]
    assert str(site_mod.devices_csv("default-school", str(conf))).endswith(
        "default-school/devices.csv"
    )
    assert str(site_mod.devices_csv("one", str(conf))).endswith("one/one.devices.csv")

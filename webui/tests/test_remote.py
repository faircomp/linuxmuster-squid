# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The setup on the target, hardened: the remote scripts run for real under /bin/sh with
stubbed system commands (apt, dpkg, docker, systemctl, ...); detached steps, SSH timeouts,
version comparison, allowlist message; the keytab rotation, account checks and health-gated
restarts."""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from conftest import WebUI
from test_setup import OURS, SUDO, FakeChannel, FakeHost, FakeSamba, run_failing

from lmn_squid import jobs, keytab, sshsetup, views
from lmn_squid.client import ControlPlaneClient, ControlPlaneError
from lmn_squid.connections import Connection, ConnectionStore


# --------------------------------------------------------- scripts under /bin/sh, stubbed
def stub_env(tmp_path: Path, stubs: dict[str, str]) -> tuple[dict[str, str], Path]:
    """A PATH whose first directory holds ``stubs`` (name -> sh body); calls are logged."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.write_text("")
    for name, body in {"sleep": "exit 0", **stubs}.items():
        path = bindir / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> {calls}\n{body}\n')
        path.chmod(0o755)
    return {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)}, calls


def run_sh(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-c", script], env=env, capture_output=True, text=True, timeout=60
    )


def test_docker_already_working_is_left_alone(tmp_path: Path) -> None:
    """M3: a host with docker-ce: nothing is installed or removed."""
    env, calls = stub_env(tmp_path, {
        "docker": 'case "$1" in info) exit 0;; --version) echo "Docker version 27.3 (docker-ce)";; esac',
        "apt-get": "exit 99",
    })  # fmt: skip
    res = run_sh(sshsetup.DOCKER, env)
    assert res.returncode == 0 and "Docker vorhanden: Docker version 27.3" in res.stdout
    assert "apt-get" not in calls.read_text()


def test_docker_installed_but_stopped_is_started_not_replaced(tmp_path: Path) -> None:
    state = tmp_path / "started"
    env, calls = stub_env(tmp_path, {
        "docker": f'case "$1" in info) [ -e {state} ];; --version) echo "Docker version 27";; esac',
        "dpkg-query": "echo 'install ok installed'",
        "systemctl": f"touch {state}",
        "apt-get": "exit 99",
    })  # fmt: skip
    res = run_sh(sshsetup.DOCKER, env)
    assert res.returncode == 0, res.stdout
    assert "systemctl enable --now docker" in calls.read_text()
    assert "apt-get" not in calls.read_text()


def test_docker_install_retries_apt_update_and_never_removes(tmp_path: Path) -> None:
    """H2: the apt lists lock of a still running cloud-init/unattended-upgrades."""
    count = tmp_path / "count"
    env, calls = stub_env(tmp_path, {
        "docker": 'case "$1" in --version) echo "Docker version 24 (docker.io)";; *) exit 1;; esac',
        "dpkg-query": "exit 1",
        "apt-get": (
            f'case "$*" in *" update") n=$(cat {count} 2>/dev/null || echo 0); '
            f"echo $((n+1)) > {count}; [ $n -ge 2 ] || "
            "{ echo 'E: Could not get lock /var/lib/apt/lists/lock'; exit 100; };; esac"
        ),
    })  # fmt: skip
    res = run_sh(sshsetup.DOCKER, env)
    assert res.returncode == 0, res.stdout
    log = calls.read_text().splitlines()
    updates = [c for c in log if c.startswith("apt-get") and c.endswith(" update")]
    installs = [c for c in log if " install " in c]
    assert len(updates) == 3 and len(installs) == 1
    assert "--no-remove docker.io" in installs[0]
    for flag in ("--force-confdef", "--force-confold", "DPkg::Lock::Timeout=600"):
        assert flag in installs[0]


def test_settle_finishes_an_interrupted_dpkg_and_waits_for_its_lock(tmp_path: Path) -> None:
    count = tmp_path / "count"
    env, calls = stub_env(tmp_path, {
        "cloud-init": 'case "$1" in status) echo "status: done";; esac',
        "timeout": 'shift; "$@"',
        "dpkg": (
            f"n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}; "
            "[ $n -ge 1 ] || { echo 'dpkg: error: dpkg frontend lock was locked by another "
            "process'; exit 2; }"
        ),
    })  # fmt: skip
    res = run_sh(sshsetup.SETTLE, env)
    assert res.returncode == 0, res.stdout
    assert "cloud-init: status: done" in res.stdout and "dpkg: in Ordnung" in res.stdout
    text = calls.read_text()
    assert "cloud-init status --wait" in text
    assert text.count("dpkg --force-confdef --force-confold --configure -a") == 2


def test_settle_reports_another_dpkg_error(tmp_path: Path) -> None:
    env, _ = stub_env(tmp_path, {"dpkg": "echo 'dpkg: error processing package foo'; exit 1"})
    res = run_sh(sshsetup.SETTLE, env)
    assert res.returncode == 1 and "error processing package foo" in res.stdout


def test_tls_step_says_why_the_listener_is_missing(tmp_path: Path) -> None:
    """L9 / M1: the API answers (loopback) but nothing listens on the TLS address."""
    env, calls = stub_env(tmp_path, {
        "lmnsquid": "exit 0",
        "systemctl": "exit 0",
        "ss": "exit 0",
        "journalctl": "echo 'ERROR TLS listener 10.0.0.5:8443 not started: [Errno 99]'",
    })  # fmt: skip
    res = run_sh(sshsetup.tls_script("10.0.0.5", "10.0.0.1"), env)
    assert res.returncode == 1
    assert "TLS-Listener 10.0.0.5:8443 nicht" in res.stdout and "Errno 99" in res.stdout
    env, _ = stub_env(tmp_path, {
        "lmnsquid": "exit 0", "systemctl": "exit 0",
        "ss": "echo 'LISTEN 0 2048 10.0.0.5:8443 0.0.0.0:*'",
    })  # fmt: skip
    res = run_sh(sshsetup.tls_script("10.0.0.5", "10.0.0.1"), env)
    assert res.returncode == 0 and "TLS-Listener auf 10.0.0.5:8443" in res.stdout


def test_package_is_checked_and_installed_from_a_root_only_copy() -> None:
    """Security L1: the SSH user cannot swap the file between the check and the install."""
    script = sshsetup.package_script("/tmp/lmn-squid-setup.AbCdEf12/x_1_amd64.deb", "ab" * 32)
    staged = f"{sshsetup.STAGE_DIR}/x_1_amd64.deb"
    assert f"install -d -m 0700 -o root -g root {sshsetup.STAGE_DIR}" in script
    copy = script.index(
        f"install -m 0600 -o root -g root /tmp/lmn-squid-setup.AbCdEf12/x_1_amd64.deb {staged}"
    )
    check = script.index(f"{'ab' * 32}  {staged}' | sha256sum -c")
    install = script.index(f"install -y --no-remove {staged}")
    assert copy < check < install
    assert script.count("/tmp/lmn-squid-setup.AbCdEf12") == 1  # read once, by the copy


def test_hosts_step_keeps_the_hostname_against_cloud_init() -> None:
    assert "preserve_hostname: true" in sshsetup.hosts_script("10.0.0.5", "p.lmn.lan", "p")


def test_preflight_refuses_an_address_the_target_does_not_have(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32, ipok="no")
    state = run_failing(tmp_path, host)
    steps = {s["id"]: s for s in state["steps"]}
    assert steps["preflight"]["status"] == "failed"
    assert "nicht eingerichtet" in steps["preflight"]["detail"]
    assert not host.units  # nothing changed on the target


def test_preflight_script_checks_the_address(tmp_path: Path) -> None:
    env, _ = stub_env(tmp_path, {
        "ip": "echo '2: eth0    inet 10.0.0.5/24 brd 10.0.0.255 scope global eth0'",
        "dpkg": "echo amd64",
    })  # fmt: skip
    for ip, ok in (("10.0.0.5", "yes"), ("10.0.0.50", "no")):
        facts = sshsetup.parse_preflight(run_sh(sshsetup.preflight_script(ip), env).stdout)
        assert (facts["ip"], facts["ipok"]) == (ip, ok)


# -------------------------------------------------------------- detached steps (H2)
def remote(host: FakeHost) -> sshsetup.Remote:
    return sshsetup.Remote(host, "admin", SUDO)


def test_detached_step_waits_for_its_unit_and_reports_its_output() -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    host.busy_polls["docker"] = 3
    host.unit_out["docker"] = "Docker vorhanden"
    sleeps: list[float] = []
    out = remote(host).detached("docker", "true", timeout=600, sleep=sleeps.append)
    assert out == "Docker vorhanden\n" and host.units == ["docker"] and len(sleeps) == 3
    start = next(c for c, _ in host.log if "systemd-run --unit=lmn-squid-setup-docker" in c)
    assert start.startswith("sudo -S -k -p '' -- ")
    polls = [c for c, _ in host.log if "rc=$(cat" in c]
    assert polls and all(c.startswith("sudo ") for c in polls)  # the status dir is root-only


def test_detached_step_failure_and_lost_unit() -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    host.unit_rc["package"] = 100
    host.unit_out["package"] = "E: Packages were downgraded and -y was used"
    with pytest.raises(sshsetup.StepFailed, match="Exit 100\nE: Packages were downgraded"):
        remote(host).detached("package", "true", timeout=600, sleep=lambda s: None)

    class Lost(FakeHost):
        def answer(self, command: str, stdin: bytes) -> tuple[int, str]:
            if "rc=$(cat" in command:
                return 0, "state=failed\n"
            return super().answer(command, stdin)

    with pytest.raises(sshsetup.StepFailed, match="ohne Ergebnis"):
        remote(Lost("7.3.10", "AA")).detached("docker", "true", timeout=600, sleep=lambda s: None)


def test_detached_step_waits_for_a_unit_of_an_earlier_run() -> None:
    class Earlier(FakeHost):
        busy = 2

        def answer(self, command: str, stdin: bytes) -> tuple[int, str]:
            if "is-active lmn-squid-setup-docker.service || true" in command and self.busy:
                self.busy -= 1
                return 0, "active\n"
            return super().answer(command, stdin)

    host = Earlier("7.3.10", "AA")
    sleeps: list[float] = []
    remote(host).detached("docker", "true", timeout=600, sleep=sleeps.append)
    starts = [i for i, (c, _) in enumerate(host.log) if "systemd-run" in c]
    checks = [i for i, (c, _) in enumerate(host.log) if "|| true" in c and "is-active" in c]
    assert len(checks) == 3 and checks[-1] < starts[0] and len(sleeps) == 2


def test_detached_step_timeout_says_it_keeps_running() -> None:
    host = FakeHost("7.3.10", "AA")
    host.busy_polls["docker"] = 1000
    ticks = iter(range(0, 10000, 100))
    with pytest.raises(sshsetup.StepFailed, match="arbeitet auf dem Ziel weiter"):
        remote(host).detached(
            "docker", "true", timeout=300, sleep=lambda s: None, clock=lambda: next(ticks)
        )


# ---------------------------------------------------------------- SSH channel (M2, L3)
def test_sudo_password_cannot_reach_the_script_stdin() -> None:
    """The command as Remote.run builds it, run for real with the password on stdin
    (as with NOPASSWD sudo, which does not read it): the script reads nothing."""
    host = FakeHost("7.3.10", "AA")
    remote(host).run("cat", root=False)
    command = host.log[-1][0]
    res = subprocess.run(command, shell=True, input=SUDO + "\n", capture_output=True, text=True)
    assert res.returncode == 0 and SUDO not in res.stdout


def test_missing_exit_status_fails_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stuck(FakeChannel):
        def __init__(self, host: FakeHost) -> None:
            super().__init__(host)
            self.status_event.clear()

    class Host(FakeHost):
        def open_session(self, timeout: float = 0) -> FakeChannel:
            return Stuck(self)

    monkeypatch.setattr(sshsetup, "EXIT_STATUS_WAIT", 0.05)
    with pytest.raises(sshsetup.StepFailed, match="kein Exit-Status"):
        remote(Host("7.3.10", "AA")).run("true")


def test_sftp_upload_has_a_timeout(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    class Channel:
        def settimeout(self, t: float) -> None:
            seen["timeout"] = t

    class Sftp:
        def get_channel(self) -> Channel:
            return Channel()

        def put(self, local: str, remote_path: str) -> None:
            seen["put"] = remote_path

        def close(self) -> None:
            seen["closed"] = True

    class Host(FakeHost):
        def open_sftp(self) -> Any:
            return Sftp()

    remote(Host("7.3.10", "AA")).put(str(tmp_path), "/tmp/x")
    assert seen == {"timeout": sshsetup.SFTP_TIMEOUT, "put": "/tmp/x", "closed": True}


def test_keepalive_is_set_on_the_transport() -> None:
    host = FakeHost("7.3.10", "AA")
    remote(host)
    assert host.keepalive == sshsetup.KEEPALIVE


# ------------------------------------------------------------- versions (M4), M9
@pytest.mark.parametrize(
    ("deb", "api", "ok"),
    [
        ("7.3.10", "7.3.10", True),
        ("7.3.11~rc1", "7.3.11rc1", True),
        ("7.3.11~rc1", "7.3.11", False),
        ("7.3.11", "7.3.10", False),
        ("7.3.11", None, False),
    ],
)
def test_api_version_matches_the_debian_version(deb: str, api: Any, ok: bool) -> None:
    assert sshsetup.api_version_matches(deb, api) is ok


@pytest.fixture
def refusing_server() -> Any:
    answers: dict[str, Any] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"detail": answers["detail"]}).encode()
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield answers, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_allowlist_403_is_not_reported_as_a_bad_token(refusing_server: Any) -> None:
    answers, url = refusing_server
    client = ControlPlaneClient(Connection("p", url, "t" * 20))
    answers["detail"] = "client address not allowed"
    with pytest.raises(ControlPlaneError) as err:
        client.request("GET", "/v1/version")
    assert err.value.kind == "allowlist" and "tls_allowed_clients" in err.value.message
    answers["detail"] = "Not authenticated"
    with pytest.raises(ControlPlaneError) as err:
        client.request("GET", "/v1/version")
    assert err.value.kind == "auth"


# ------------------------------------------------------- keytab: account checks (L2)
FOLDED = (
    f"dn: CN=squid-proxy,CN=Users,DC=lmn,DC=lan\ndescription: {keytab.MARKER}\n"
    "memberOf: CN=Domain Admins,CN=Users,DC=linuxmuster,DC=lan,DC=example,DC=org,DC=lo\n"
    " ng\n"
)


@pytest.mark.parametrize(
    ("show", "reason"),
    [
        ("dn: CN=squid-proxy\ndescription: Hausmeister\n", "Beschreibung"),
        ("dn: CN=squid-proxy\n", "Beschreibung"),
        (OURS + "adminCount: 1\n", "adminCount"),
        (FOLDED, "domain admins"),
        (OURS + "memberOf: CN=global-admins,OU=Groups,DC=lmn,DC=lan\n", "global-admins"),
        (OURS + "memberOf: CN=Backup Operators,CN=Builtin,DC=lmn,DC=lan\n", "backup operators"),
    ],
)
def test_foreign_or_privileged_account_is_not_reused(show: str, reason: str) -> None:
    samba = FakeSamba(show=show)
    with pytest.raises(keytab.KeytabError, match=reason):
        keytab.ensure_account("squid-proxy", samba)
    assert not any(c[:3] in (["samba-tool", "user", "setexpiry"],) for c in samba.calls)


def test_our_account_is_reused() -> None:
    show = OURS + "memberOf: CN=proxy-users,OU=Groups,DC=lmn,DC=lan\nadminCount: 0\n"
    assert keytab.ensure_account("squid-proxy", FakeSamba(show=show)) == "vorhanden"


def test_ldif_base64_description() -> None:
    import base64

    enc = base64.b64encode(keytab.MARKER.encode()).decode()
    attrs = keytab.parse_ldif(f"dn: x\ndescription:: {enc}\n")
    assert keytab.refuse_reason(attrs) == ""


# ------------------------------------------- keytab: rotation and restarts (M2 sec, M7)
class FakeCP:
    """The control-plane calls of provision_and_deliver; status answers per instance."""

    def __init__(self, instances: list[str], states: dict[str, list[dict[str, Any]]]) -> None:
        self.instances = [{"name": n, "keytab_secret": "proxy.keytab"} for n in instances]
        self.states = states
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path: str, **kw: Any) -> Any:
        self.calls.append((method, path))
        if path == "/v1/instances":
            return self.instances
        if path.endswith("/status"):
            name = path.split("/")[3]
            queue = self.states[name]
            return queue.pop(0) if len(queue) > 1 else queue[0]
        return None


HEALTHY = {"running": True, "health": "healthy"}


@pytest.mark.parametrize(
    ("show", "drop", "flag"),
    [
        (None, False, None),  # new account: fresh random password, nothing to rotate
        (OURS, False, "--rotate-keep-previous"),
        (OURS, True, "--rotate"),
    ],
)
def test_keytab_button_rotates_an_existing_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, show: Any, drop: bool, flag: Any
) -> None:
    monkeypatch.setattr(keytab, "RUN_DIR", str(tmp_path))
    samba = FakeSamba(show=show)
    cp = FakeCP(["aa"], {"aa": [HEALTHY]})
    text = sshsetup.provision_and_deliver(cp, "proxy.lmn.lan", samba, drop_old=drop,  # type: ignore[arg-type]
                                          sleep=lambda s: None)  # fmt: skip
    script = next(c for c in samba.calls if c[:2] == ["/bin/bash", keytab.PROVISION_SCRIPT])
    assert script[5:] == ([flag] if flag else [])
    assert "1/1 Instanzen neu gestartet und gesund" in text
    assert ("PUT", "/v1/secrets/proxy.keytab") in cp.calls


def test_restarts_are_one_by_one_and_health_gated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keytab, "RUN_DIR", str(tmp_path))
    starting = {"running": True, "health": "starting"}
    cp = FakeCP(
        ["aa", "bb", "cc"],
        {
            "aa": [starting, starting, HEALTHY],
            "bb": [{"running": True, "health": "unhealthy"}],
            "cc": [starting],  # never healthy: the time limit
        },
    )
    ticks = iter(range(0, 100000, 10))
    failed = keytab.restart_instances(
        cp,
        cp.instances,
        timeout=60,
        sleep=lambda s: None,
        clock=lambda: next(ticks),  # type: ignore[arg-type]
    )
    assert [f.split(":")[0] for f in failed] == ["bb", "cc"]
    assert "unhealthy" in failed[0] and "nach 60s nicht gesund" in failed[1]
    restarts = [p for m, p in cp.calls if m == "POST"]
    assert restarts == [f"/v1/instances/{n}/restart" for n in ("aa", "bb", "cc")]
    # a restart is followed by its status polls before the next instance is touched
    order = [p.split("/")[3] for _, p in cp.calls if p.startswith("/v1/instances/")]
    assert order == sorted(order)
    with pytest.raises(sshsetup.StepFailed, match="nicht gesund: bb"):
        sshsetup.provision_and_deliver(
            cp, "proxy.lmn.lan", FakeSamba(), sleep=lambda s: None,  # type: ignore[arg-type]
            clock=lambda: next(ticks),
        )  # fmt: skip


def test_keytab_job_does_not_undo_a_concurrent_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M6: the admin re-pins the certificate while the job runs; the job sets only fqdn."""
    store = ConnectionStore(str(tmp_path / "c.yml"))
    store.add({"name": "proxy", "url": "https://10.0.0.5:8443", "token": "t" * 20})

    def deliver(cp: Any, fqdn: str, run: Any, **kw: Any) -> str:
        store.update("proxy", {"url": "https://10.0.0.5:8443", "token": "n" * 20,
                               "fingerprint": "cd" * 32, "display_name": ""})  # fmt: skip
        return "ok"

    monkeypatch.setattr(sshsetup, "provision_and_deliver", deliver)
    job = jobs.create("keytab", "proxy", sshsetup.KEYTAB_STEPS, str(tmp_path / "j"))
    rep = jobs.Reporter(job, str(tmp_path / "j"))
    sshsetup.run_keytab({"connection": "proxy", "fqdn": "proxy.lmn.lan"}, rep, store=store)
    conn = store.get("proxy")
    assert conn is not None
    assert (conn.fingerprint, conn.token, conn.fqdn, conn.display_name) == (
        "cd" * 32, "n" * 20, "proxy.lmn.lan", "",
    )  # fmt: skip


# ----------------------------------------- removing a connection: AD account (decision 4)
def test_disable_account_only_for_our_account() -> None:
    samba = FakeSamba(show=OURS)
    assert "deaktiviert" in keytab.disable_account("squid-proxy", samba)
    assert ["samba-tool", "user", "disable", "squid-proxy"] in samba.calls
    samba = FakeSamba(show="dn: CN=squid-proxy\n")
    with pytest.raises(keytab.KeytabError, match="nicht deaktiviert"):
        keytab.disable_account("squid-proxy", samba)
    assert not any(c[:3] == ["samba-tool", "user", "disable"] for c in samba.calls)
    assert "gibt es nicht" in keytab.disable_account("squid-proxy", FakeSamba())


def test_remove_connection_with_and_without_disabling(
    webui: WebUI, monkeypatch: pytest.MonkeyPatch
) -> None:
    disabled: list[str] = []

    def disable(account: str) -> str:
        disabled.append(account)
        return f"Dienstkonto {account} deaktiviert"

    monkeypatch.setattr(views.keytab_mod, "disable_account", disable)
    base = {"url": "https://10.0.0.5:8443", "token": "t" * 20, "fqdn": "proxy.lmn.lan"}
    webui.call("POST", "/api/lmn/squid/connections", {"name": "a", **base})
    webui.call("POST", "/api/lmn/squid/connections", {"name": "b", **base})
    assert webui.call("DELETE", "/api/lmn/squid/connections/a") == (200, {"removed": "a"})
    assert disabled == []  # default: the account stays
    status, body = webui.call(
        "DELETE", "/api/lmn/squid/connections/b", query={"disable_account": "1"}
    )
    assert status == 200 and body["account"]["ok"] and disabled == ["squid-proxy"]


def test_too_old_paramiko_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """L6: webui7 does not pin paramiko; PKey.from_type_string needs 3.2."""
    import sys
    import types

    old = types.ModuleType("paramiko")
    old.__version__ = "2.12.0"  # type: ignore[attr-defined]
    old.PKey = type("PKey", (), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "paramiko", old)
    with pytest.raises(RuntimeError, match="paramiko 2.12.0 .* zu alt"):
        sshsetup.connect("10.0.0.5", "admin", "pw", "ssh-ed25519", "AAAA")


# ------------------------------------------------------------- lab 2026-11-24, points 2-8
def test_aborted_job_does_not_blame_a_webui_restart() -> None:
    assert "WebUI neu gestartet" not in jobs.ABORTED and "wiederholbar" in jobs.ABORTED


def test_dropped_ssh_session_is_explained_in_german(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    host.lose_session_at = "lmn-squid-setup-package.service || true"
    state = run_failing(tmp_path, host)
    step = next(s for s in state["steps"] if s["id"] == "package")
    assert step["status"] == "failed"
    assert "SSH-Verbindung zur VM ist abgerissen" in step["detail"]
    assert "alle Schritte sind wiederholbar" in step["detail"]
    assert "SSH-Verbindung abgerissen" in state["error"]


def test_downgrade_is_refused_before_apt(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    host.installed, host.newer = "7.3.11", "yes"
    state = run_failing(tmp_path, host)
    step = next(s for s in state["steps"] if s["id"] == "package")
    assert step["status"] == "failed" and "7.3.11 installiert, neuer als 7.3.10" in step["detail"]
    assert "package" not in host.units and not host.files  # nothing uploaded or installed


def test_downgrade_by_apt_gets_a_german_line_and_keeps_the_apt_text(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    host.unit_rc["package"] = 100
    host.unit_out["package"] = (
        "The following packages will be DOWNGRADED:\n  linuxmuster-squid\nE: x"
    )
    state = run_failing(tmp_path, host)
    detail = next(s for s in state["steps"] if s["id"] == "package")["detail"]
    assert (
        detail.startswith("apt wollte linuxmuster-squid herunterstufen") and "DOWNGRADED" in detail
    )


def test_dpkg_progress_noise_is_dropped() -> None:
    raw = (
        "Unpacking docker.io ...\r(Reading database ... 5%\r(Reading database ... 50%\r"
        "(Reading database ... 74213 files and directories currently installed.)\n\n"
        "Setting up docker.io (24.0.7) ...\n"
    )
    assert sshsetup.clean_output(raw) == (
        "Unpacking docker.io ...\n(Reading database ... 74213 files and directories currently "
        "installed.)\nSetting up docker.io (24.0.7) ...\n"
    )
    assert "Dpkg::Progress-Fancy=0" in sshsetup.APT


def test_target_status_is_private_and_removed_after_a_failure(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    host.unit_rc["docker"] = 1
    state = run_failing(tmp_path, host)
    assert state["status"] == "failed"
    commands = [c for c, _ in host.log]
    start = next(c for c in commands if "systemd-run --unit=lmn-squid-setup-docker" in c)
    assert "install -d -m 0700 -o root -g root /run/lmn-squid-setup.status" in start
    assert "umask 077" in start
    cleanup = [
        c for c in commands if "rm -rf /run/lmn-squid-setup /run/lmn-squid-setup.status" in c
    ]
    assert cleanup and cleanup[-1].startswith("sudo ")
    assert "list-units" in cleanup[-1]  # not while a step of the job still works


def test_cleanup_script_keeps_files_of_a_running_step(tmp_path: Path) -> None:
    env, calls = stub_env(tmp_path, {
        "systemctl": "echo 'lmn-squid-setup-package.service loaded active running x'",
        "rm": "exit 0",
    })  # fmt: skip
    res = run_sh(sshsetup.CLEANUP, env)
    assert "bleibt" in res.stdout and "rm " not in calls.read_text()
    env, calls = stub_env(tmp_path, {"systemctl": "exit 0", "rm": "exit 0"})
    run_sh(sshsetup.CLEANUP, env)
    assert "rm -rf /run/lmn-squid-setup /run/lmn-squid-setup.status" in calls.read_text()


def test_reenabling_a_disabled_account_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lab point 8: samba-tool user setpassword enables the account (samdb.setpassword calls
    enable_account); the job says so instead of doing it silently."""
    monkeypatch.setattr(keytab, "RUN_DIR", str(tmp_path))
    cp = FakeCP(["aa"], {"aa": [HEALTHY]})
    disabled = FakeSamba(show=OURS + "userAccountControl: 66050\n")
    text = sshsetup.provision_and_deliver(cp, "proxy.lmn.lan", disabled, sleep=lambda s: None)  # type: ignore[arg-type]
    assert text.startswith("Dienstkonto squid-proxy war deaktiviert und wurde wieder aktiviert.")
    enabled = FakeSamba(show=OURS + "userAccountControl: 66048\n")
    text = sshsetup.provision_and_deliver(cp, "proxy.lmn.lan", enabled, sleep=lambda s: None)  # type: ignore[arg-type]
    assert "deaktiviert" not in text
    assert keytab.is_disabled({"useraccountcontrol": ["66050"]})
    assert not keytab.is_disabled({"useraccountcontrol": ["66048"]})

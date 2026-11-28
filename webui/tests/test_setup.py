# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""D1/D2: keytab provisioning, jobs, and the SSH setup against a fake paramiko and a real
control plane on TLS (the keytab goes through PUT /v1/secrets)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import types
import re
from pathlib import Path
from typing import Any

import pytest
from conftest import WEBUI, control_plane, needs_openssl

from lmn_squid import jobs, keytab, sshsetup
from lmn_squid.connections import ConnectionStore

PASSWORD = "S3cret-ssh-pass!"
SUDO = "S3cret-sudo-pass!"
TOKEN = "cp-token-0123456789abcdef0123456789"


# ----------------------------------------------------------------------------- keytab (D2)
def test_account_name_fits_ad_and_is_stable() -> None:
    assert keytab.account_name("proxy.lmn.lan") == "squid-proxy"
    long = keytab.account_name("averyveryverylonghostname.lmn.lan")
    assert len(long) <= 20 and long.startswith("squid-averyvery")
    assert long == keytab.account_name("AveryveryveryLonghostname.lmn.lan")
    assert long != keytab.account_name("averyveryverylonghostnamf.lmn.lan")


OURS = f"dn: CN=squid-proxy,CN=Users,DC=lmn,DC=lan\ndescription: {keytab.MARKER}\n"


def make_keytab(enctypes: tuple[int, ...] = (18, 17, 23), kvno: int = 3) -> bytes:
    """A keytab in MIT format 0x0502: one entry per enctype for squid-proxy@LMN.LAN."""
    import struct

    out = b"\x05\x02"
    for enctype in enctypes:
        key = b"k" * (32 if enctype == 18 else 16)
        entry = struct.pack(">H", 1)
        for part in (b"LMN.LAN", b"squid-proxy"):
            entry += struct.pack(">H", len(part)) + part
        entry += struct.pack(">IIB", 1, 0, kvno)
        entry += struct.pack(">HH", enctype, len(key)) + key
        out += struct.pack(">i", len(entry)) + entry
    return out


KEYTAB = make_keytab()


class FakeSamba:
    """samba-tool and provision-keytab.sh as argument lists, recorded.

    ``show``: the LDIF ``samba-tool user show`` prints for an existing account (None = absent).
    """

    def __init__(
        self,
        user_exists: bool = False,
        fail: str = "",
        show: str | None = None,
        keytab_bytes: bytes = KEYTAB,
    ) -> None:
        self.calls: list[list[str]] = []
        self.show = show if show is not None else (OURS if user_exists else None)
        self.fail = fail
        self.keytab_bytes = keytab_bytes
        self.ldif: list[str] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        self.calls.append(argv)
        if argv[:3] == ["samba-tool", "user", "show"]:
            if self.show is None:
                return subprocess.CompletedProcess(argv, 255, "", "ERROR: Unable to find user")
            return subprocess.CompletedProcess(argv, 0, self.show, "")
        if argv[:3] == ["samba-tool", "user", "create"]:
            self.show = OURS
        if argv[0] == "ldbmodify":
            self.ldif.append(Path(argv[-1]).read_text())
        if argv[:2] == ["/bin/bash", keytab.PROVISION_SCRIPT]:
            if self.fail == "provision":
                return subprocess.CompletedProcess(argv, 1, "", "FATAL: host/x on PROXY$")
            Path(argv[4]).write_bytes(self.keytab_bytes)
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_ensure_account_creates_with_random_password_and_no_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keytab, "RUN_DIR", str(tmp_path))
    samba = FakeSamba()
    assert keytab.ensure_account("squid-proxy", samba) == "angelegt"
    assert samba.calls[1][:4] == ["samba-tool", "user", "create", "squid-proxy"]
    assert "--random-password" in samba.calls[1]
    assert f"--description={keytab.MARKER}" in samba.calls[1]
    # AES only from the start (no RC4 service tickets)
    assert samba.ldif == [
        "dn: CN=squid-proxy,CN=Users,DC=lmn,DC=lan\nchangetype: modify\n"
        "replace: msDS-SupportedEncryptionTypes\nmsDS-SupportedEncryptionTypes: 24\n"
    ]
    assert samba.calls[-1] == ["samba-tool", "user", "setexpiry", "squid-proxy", "--noexpiry"]
    samba = FakeSamba(user_exists=True)
    assert keytab.ensure_account("squid-proxy", samba) == "vorhanden"
    assert not any(c[:3] == ["samba-tool", "user", "create"] for c in samba.calls)


def test_export_leaves_nothing_on_disk(tmp_path: Path) -> None:
    samba = FakeSamba()
    data, _ = keytab.export("proxy.lmn.lan", "squid-proxy", samba, run_dir=str(tmp_path))
    assert data == KEYTAB
    assert samba.calls[0][1:4] == [keytab.PROVISION_SCRIPT, "proxy.lmn.lan", "squid-proxy"]
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(RuntimeError, match="FATAL"):
        keytab.export(
            "proxy.lmn.lan", "squid-proxy", FakeSamba(fail="provision"), run_dir=str(tmp_path)
        )
    assert list(tmp_path.iterdir()) == []


def test_secret_names() -> None:
    assert keytab.secret_names([]) == ["proxy.keytab"]
    assert keytab.secret_names([{"keytab_secret": "b.keytab"}, {"keytab_secret": "a.keytab"}]) == [
        "a.keytab",
        "b.keytab",
    ]


# ----------------------------------------------------------------------------------- jobs
def test_one_job_per_target(tmp_path: Path) -> None:
    d = str(tmp_path)
    assert not jobs.target_busy("10.0.0.5", d)
    with jobs.hold_target("10.0.0.5", d):
        assert jobs.target_busy("10.0.0.5", d)
        with pytest.raises(jobs.JobError):
            with jobs.hold_target("10.0.0.5", d):
                pass
        with pytest.raises(jobs.JobError):
            jobs.spawn("setup", "10.0.0.5", [("a", "A")], {}, job_dir=d)
    assert not jobs.target_busy("10.0.0.5", d)


def test_spawn_passes_secrets_on_stdin_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, argv: list[str], **kw: Any) -> None:
            seen["argv"], seen["kw"] = argv, kw
            self.stdin = self

        def write(self, data: bytes) -> None:
            seen["stdin"] = data

        def close(self) -> None:
            pass

        def poll(self) -> None:
            return None

    monkeypatch.setattr(jobs.subprocess, "Popen", FakePopen)
    job = jobs.spawn(
        "setup",
        "10.0.0.5",
        [("a", "A")],
        {"password": PASSWORD},
        job_dir=str(tmp_path),
        systemd_run=None,
        settle=0.0,
    )
    assert PASSWORD not in " ".join(seen["argv"])
    assert "env" not in seen["kw"]
    assert seen["kw"]["start_new_session"] is True
    assert json.loads(seen["stdin"])["password"] == PASSWORD
    state_file = tmp_path / f"{job}.json"
    assert PASSWORD not in state_file.read_text()
    assert oct(state_file.stat().st_mode & 0o777) == "0o600"


def test_reporter_scrubs_secrets(tmp_path: Path) -> None:
    job = jobs.create("setup", "x", [("a", "A")], str(tmp_path))
    rep = jobs.Reporter(job, str(tmp_path))
    rep.scrub += [PASSWORD]
    rep.set("a", "failed", f"sudo: {PASSWORD} wrong")
    rep.finish(f"failed with {PASSWORD}")
    text = (tmp_path / f"{job}.json").read_text()
    assert PASSWORD not in text and "********" in text


def test_scan_runs_in_its_own_process(tmp_path: Path) -> None:
    """--scan of a closed port fails cleanly in the subprocess (no paramiko in the worker)."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port_free = s.getsockname()[1]
    runner = tmp_path / "runner.py"
    runner.write_text(
        "import sys, json\n"
        "if sys.argv[1:2] == ['--scan']: print(json.dumps({'keytype': 'k', 'key': 'b', "
        "'fingerprint': 'SHA256:x', 'ip': sys.argv[2]}))\n"
    )
    assert jobs.scan_host_key("10.0.0.5", runner=str(runner))["ip"] == "10.0.0.5"
    with pytest.raises(jobs.JobError):
        jobs.scan_host_key(f"127.0.0.1:{port_free}")  # the real runner: refused, reported


def test_runner_bootstraps_without_the_webui(tmp_path: Path) -> None:
    """setup_runner.py loads the plugin modules without aj/jadi and reports to the job file."""
    job = jobs.create("nothing", "10.0.0.9", [("a", "A")], str(tmp_path))
    proc = subprocess.run(
        [sys.executable, "-I", str(WEBUI / "lmn_squid" / "setup_runner.py"), str(tmp_path), job],
        input=json.dumps({"kind": "nothing", "target": "10.0.0.9", "password": PASSWORD}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    state = jobs.load(job, str(tmp_path))
    assert state and state["status"] == "failed" and state["error"] == "unbekannter Auftrag"
    assert PASSWORD not in (tmp_path / f"{job}.json").read_text()


# ------------------------------------------------------------------- SSH setup with fakes
class FakeChannel:
    def __init__(self, host: "FakeHost") -> None:
        import threading

        self.host = host
        self.stdin = b""
        self.out = b""
        self.status = 0
        self.status_event = threading.Event()
        self.status_event.set()

    def settimeout(self, t: float) -> None:
        pass

    def set_combine_stderr(self, v: bool) -> None:
        pass

    def exec_command(self, command: str) -> None:
        self.command = command

    def sendall(self, data: bytes) -> None:
        self.stdin += data

    def shutdown_write(self) -> None:
        self.status, out = self.host.answer(self.command, self.stdin)
        self.out = out.encode()
        self.host.log.append((self.command, self.stdin))

    def recv(self, n: int) -> bytes:
        data, self.out = self.out[:n], self.out[n:]
        return data

    def recv_exit_status(self) -> int:
        return self.status

    def close(self) -> None:
        pass


class FakeHost:
    """The target VM: answers the fixed scripts like a fresh Ubuntu 24.04 would."""

    def __init__(
        self, version: str, fingerprint: str, os_line: str = "ubuntu 24.04", ipok: str = "yes"
    ) -> None:
        self.version = version
        self.fingerprint = fingerprint
        self.os_line = os_line
        self.ipok = ipok
        self.log: list[tuple[str, bytes]] = []
        self.files: dict[str, str] = {}
        self.closed = False
        self.keepalive = 0
        # detached steps: units started, their exit codes and output, units "still busy"
        self.units: list[str] = []
        self.unit_rc: dict[str, int] = {}
        self.unit_out: dict[str, str] = {}
        self.busy_polls: dict[str, int] = {}
        self.installed = ""  # linuxmuster-squid already on the VM
        self.newer = "no"
        self.lose_session_at = ""  # a command fragment at which the SSH session drops

    def answer(self, command: str, stdin: bytes) -> tuple[int, str]:
        if command.startswith("sudo ") and stdin != (SUDO + "\n").encode():
            return 1, "sudo: wrong password"
        if self.lose_session_at and self.lose_session_at in command:
            self.lose_session_at = ""
            raise type("SSHException", (Exception,), {})("SSH session not active")
        if "compare-versions" in command:
            return 0, f"installed={self.installed}\nnewer={self.newer}\n"
        unit = re.search(r"lmn-squid-setup-([a-z]+)\.service", command)
        if unit and "systemd-run --unit=" in command:
            self.units.append(unit.group(1))
            return 0, ""
        if unit and "rc=$(cat" in command:
            step = unit.group(1)
            if self.busy_polls.get(step, 0) > 0:
                self.busy_polls[step] -= 1
                return 0, "state=active\n"
            return 0, f"rc={self.unit_rc.get(step, 0)}\nstate=inactive\n"
        if unit and "is-active" in command:
            return 0, "inactive\n"
        log = re.search(r"tail -c 6000 /run/lmn-squid-setup.status/([a-z]+)\.log", command)
        if log:
            return 0, self.unit_out.get(log.group(1), f"{log.group(1)} ok\n")
        if "os-release" in command:
            return 0, (
                f"os={self.os_line}\narch=amd64\nmem=4000\ndisk=20000\ntime=1700000000\n"
                f"ip=127.0.0.1\nipok={self.ipok}\n"
            )
        if "NTPSynchronized" in command:
            return 0, "server=10.0.0.1\nsynced=yes\noffset=+1.2ms\n"
        if "mktemp -d" in command:
            return 0, "/tmp/lmn-squid-setup.AbCdEf12\n"
        if "${Version}" in command:
            return 0, self.version
        if "tls fingerprint" in command:
            return 0, self.fingerprint + "\n"
        if "api_token" in command:
            return 0, TOKEN + "\n"
        return 0, "ok\n"

    # paramiko.SSHClient surface used by sshsetup
    def get_transport(self) -> "FakeHost":
        return self

    def set_keepalive(self, seconds: int) -> None:
        self.keepalive = seconds

    def get_channel(self) -> FakeChannel:
        return FakeChannel(self)

    def open_session(self, timeout: float = 0) -> FakeChannel:
        return FakeChannel(self)

    def open_sftp(self) -> "FakeHost":
        return self

    def put(self, local: str, remote: str) -> None:
        self.files[remote] = hashlib.sha256(Path(local).read_bytes()).hexdigest()

    def close(self) -> None:
        self.closed = True


def package_dir(tmp_path: Path, version: str) -> str:
    d = tmp_path / "share"
    d.mkdir()
    deb = d / f"linuxmuster-squid_{version}_amd64.deb"
    deb.write_bytes(b"not really a deb")
    (d / f"{deb.name}.sha256").write_text(
        f"{hashlib.sha256(deb.read_bytes()).hexdigest()}  {deb.name}\n"
    )
    return str(d)


def payload(**kw: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "ip": "127.0.0.1",
        "fqdn": "proxy.lmn.lan",
        "user": "admin",
        "password": PASSWORD,
        "sudo_password": SUDO,
        "keytype": "ssh-ed25519",
        "key": "AAAA",
        "serverip": "10.0.0.1",
        "domain": "lmn.lan",
        "server_fqdn": "server.lmn.lan",
        "name": "proxy",
        "display_name": "Proxy",
        "schools": ["default-school"],
        "keytab": True,
    }
    data.update(kw)
    return data


@pytest.fixture
def cp(tmp_path: Path) -> Any:
    with control_plane(tmp_path / "cp", TOKEN) as info:
        yield info


@needs_openssl
def test_full_setup_against_a_real_control_plane(
    tmp_path: Path, cp: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib.metadata import version as dist_version

    version = dist_version("lmnsquid")
    port = int(cp["url"].rsplit(":", 1)[1])
    monkeypatch.setattr(sshsetup, "TLS_PORT", port)
    monkeypatch.setattr(keytab, "RUN_DIR", str(tmp_path / "run"))
    host = FakeHost(
        version, ":".join(cp["fingerprint"][i : i + 2] for i in range(0, 64, 2)).upper()
    )
    connects: list[tuple[Any, ...]] = []

    def connect(*args: Any) -> FakeHost:
        connects.append(args)
        return host

    store = ConnectionStore(str(tmp_path / "etc" / "config.yml"))
    job = jobs.create("setup", "127.0.0.1", sshsetup.STEPS, str(tmp_path / "jobs"))
    rep = jobs.Reporter(job, str(tmp_path / "jobs"))
    samba = FakeSamba()
    data = payload()
    sshsetup.run_setup(
        data,
        rep,
        connect_fn=connect,
        store=store,
        package_dir=package_dir(tmp_path, version),
        keytab_runner=samba,
        now=lambda: 1700000000,
        sleep=lambda s: None,
    )
    state = jobs.load(job, str(tmp_path / "jobs"))
    assert state is not None
    assert state["status"] == "ok", json.dumps(state["steps"], indent=1)
    # the long package steps ran as transient units on the target, the transport has a keepalive
    assert host.units == ["settle", "docker", "package"] and host.keepalive > 0
    assert [s["status"] for s in state["steps"]] == ["ok"] * len(sshsetup.STEPS)
    # the connection exists, pinned, and its token works
    conn = store.get("proxy")
    assert conn and conn.url == f"https://127.0.0.1:{port}" and conn.fqdn == "proxy.lmn.lan"
    assert conn.fingerprint == cp["fingerprint"]
    # the keytab went through PUT /v1/secrets, never to disk on the DC
    assert ("PUT", "/v1/secrets/proxy.keytab", True) in cp["recorder"].seen
    # secrets: password only on stdin of sudo, never in a command; nothing in the job file
    for command, stdin in host.log:
        assert PASSWORD not in command and SUDO not in command and TOKEN not in command
        if command.startswith("sudo "):
            assert command.startswith("sudo -S -k -p '' -- /bin/sh -c 'exec </dev/null; ")
            assert stdin == (SUDO + "\n").encode()
        else:
            assert command.startswith("/bin/sh -c 'exec </dev/null; ")
    text = json.dumps(state)
    for secret in (PASSWORD, SUDO, TOKEN):
        assert secret not in text
    assert "password" not in data and "sudo_password" not in data  # dropped from the payload
    assert connects == [("127.0.0.1", "admin", PASSWORD, "ssh-ed25519", "AAAA")]
    # the deb arrived with its sha256 checked remotely, the temp dir was removed, sudo -K ran
    assert list(host.files) == [
        f"/tmp/lmn-squid-setup.AbCdEf12/linuxmuster-squid_{version}_amd64.deb"
    ]
    commands = [c for c, _ in host.log]
    assert any("sha256sum -c" in c for c in commands)
    assert any("rm -rf /tmp/lmn-squid-setup.AbCdEf12" in c for c in commands)
    assert any(c.endswith("; sudo -K'") for c in commands)
    assert any("rm -rf /run/lmn-squid-setup /run/lmn-squid-setup.status" in c for c in commands)
    assert any("--bind-host 127.0.0.1 --port" in c and "--allow 10.0.0.1" in c for c in commands)
    assert host.closed


def run_failing(tmp_path: Path, host: FakeHost, **kw: Any) -> dict[str, Any]:
    job = jobs.create("setup", "127.0.0.1", sshsetup.STEPS, str(tmp_path / "jobs"))
    rep = jobs.Reporter(job, str(tmp_path / "jobs"))
    samba = kw.pop("samba", None)
    sshsetup.run_setup(
        payload(**kw),
        rep,
        connect_fn=lambda *a: host,
        store=ConnectionStore(str(tmp_path / "c.yml")),
        package_dir=package_dir(tmp_path, "7.3.10"),
        keytab_runner=samba or FakeSamba(),
        now=lambda: 1700000000,
        sleep=lambda s: None,
    )
    state = jobs.load(job, str(tmp_path / "jobs"))
    assert state is not None
    return state


def test_wrong_os_stops_before_anything_changes(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32, os_line="debian 12")
    state = run_failing(tmp_path, host)
    steps = {s["id"]: s for s in state["steps"]}
    assert state["status"] == "failed"
    assert (
        steps["preflight"]["status"] == "failed" and "Ubuntu 24.04" in steps["preflight"]["detail"]
    )
    assert steps["docker"]["status"] == "not_run"
    assert not any("apt-get" in c for c, _ in host.log)


def test_wrong_sudo_password_fails_without_leaking(tmp_path: Path) -> None:
    host = FakeHost("7.3.10", "AA" * 32)
    state = run_failing(tmp_path, host, sudo_password="nope-nope")
    assert state["status"] == "failed"
    failed = [s for s in state["steps"] if s["status"] == "failed"]
    assert failed[0]["id"] == "settle"  # the first step that needs root
    assert "nope-nope" not in json.dumps(state)


def test_rejected_host_key_fails_at_ssh(tmp_path: Path) -> None:
    job = jobs.create("setup", "127.0.0.1", sshsetup.STEPS, str(tmp_path))
    rep = jobs.Reporter(job, str(tmp_path))

    def connect(*args: Any) -> Any:
        raise RuntimeError("Server '127.0.0.1' not found in known_hosts")  # BadHostKey/Reject

    sshsetup.run_setup(
        payload(), rep, connect_fn=connect, store=ConnectionStore(str(tmp_path / "c"))
    )
    state = jobs.load(job, str(tmp_path))
    assert state and state["steps"][0]["status"] == "failed"
    assert "known_hosts" in state["steps"][0]["detail"]


@pytest.mark.parametrize(
    "bad",
    [
        {"ip": "10.0.0.5; rm -rf /"},
        {"fqdn": "proxy.lmn.lan$(id)"},
        {"fqdn": "proxy.other.lan"},
        {"user": "root;id"},
        {"password": ""},
    ],
)
def test_bad_payload_is_refused_before_connecting(tmp_path: Path, bad: dict[str, str]) -> None:
    job = jobs.create("setup", "x", sshsetup.STEPS, str(tmp_path))
    rep = jobs.Reporter(job, str(tmp_path))
    sshsetup.run_setup(
        payload(**bad),
        rep,
        connect_fn=lambda *a: pytest.fail("connected"),
        store=ConnectionStore(str(tmp_path / "c")),
    )
    state = jobs.load(job, str(tmp_path))
    assert state and state["status"] == "failed" and "Ungültige Eingabe" in state["error"]


def test_scripts_quote_their_inputs() -> None:
    script = sshsetup.hosts_script("10.0.0.5", "proxy.lmn.lan", "proxy")
    assert "hostnamectl set-hostname proxy;" in script
    assert "{{fqdn}}" in script and "10.0.0.5\\1" in script
    assert "'[Resolve]" in sshsetup.dns_script("10.0.0.1", "lmn.lan", "server.lmn.lan")


def test_connect_pins_the_confirmed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real connect(): RejectPolicy, the confirmed key only, no agent, no key files."""
    seen: dict[str, Any] = {}

    class Keys:
        def add(self, host: str, keytype: str, key: Any) -> None:
            seen["known"] = (host, keytype, key)

    class Client:
        def __init__(self) -> None:
            self.keys = Keys()

        def get_host_keys(self) -> Keys:
            return self.keys

        def set_missing_host_key_policy(self, policy: Any) -> None:
            seen["policy"] = policy

        def connect(self, host: str, **kw: Any) -> None:
            seen["connect"] = (host, kw)

    class RejectPolicy:
        pass

    class PKey:
        @staticmethod
        def from_type_string(keytype: str, blob: bytes) -> tuple[str, bytes]:
            return (keytype, blob)

    fake = types.ModuleType("paramiko")
    fake.SSHClient = Client  # type: ignore[attr-defined]
    fake.RejectPolicy = RejectPolicy  # type: ignore[attr-defined]
    fake.AutoAddPolicy = lambda: pytest.fail("AutoAddPolicy")  # type: ignore[attr-defined]
    fake.PKey = PKey  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "paramiko", fake)
    sshsetup.connect("10.0.0.5", "admin", PASSWORD, "ssh-ed25519", "AAAA")
    assert isinstance(seen["policy"], RejectPolicy)
    assert seen["known"] == ("10.0.0.5", "ssh-ed25519", ("ssh-ed25519", b"\x00\x00\x00"))
    host, kw = seen["connect"]
    assert kw["allow_agent"] is False and kw["look_for_keys"] is False
    assert kw["password"] == PASSWORD and kw["timeout"] > 0 and kw["auth_timeout"] > 0


def test_fingerprint_format() -> None:
    # ssh-keygen -lf prints SHA256 of the key blob, base64 without padding
    assert sshsetup.fingerprint(b"abc") == "SHA256:ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0"


def test_time_summary_is_readable() -> None:
    status, text = sshsetup.time_summary("server=10.250.0.10\nsynced=yes\noffset=+1.234ms\n")
    assert (status, text) == (
        "ok",
        "NTP-Server 10.250.0.10, synchronisiert: ja, Abweichung +1.234ms",
    )
    status, text = sshsetup.time_summary("server=10.250.0.10\nsynced=no\noffset=\n")
    assert status == "warning" and "synchronisiert: nein" in text
    assert "server=" in sshsetup.time_script(
        "10.250.0.10"
    ) and "date +%s" not in sshsetup.time_script("x")
    # the school server's zone is set on the VM (filter schedules are local time), idempotent
    script = sshsetup.time_script("10.250.0.10", "Europe/Berlin")
    assert "timedatectl set-timezone Europe/Berlin" in script and "!= Europe/Berlin" in script
    assert "set-timezone" not in sshsetup.time_script("10.250.0.10", "Europe/Berlin; reboot")
    assert "set-timezone" not in sshsetup.time_script("10.250.0.10", "")
    status, text = sshsetup.time_summary("server=x\nsynced=yes\ntimezone=Europe/Berlin\n")
    assert text.endswith("Zeitzone Europe/Berlin")


def test_preflight_findings() -> None:
    ok = {"os": "ubuntu 24.04", "arch": "amd64", "mem": "4000", "disk": "20000", "time": "100"}
    assert sshsetup.preflight_findings(ok, 100) == ([], [])
    errs, warns = sshsetup.preflight_findings({**ok, "mem": "3000", "time": "1000"}, 100)
    assert errs == [] and len(warns) == 2
    errs, _ = sshsetup.preflight_findings({**ok, "arch": "arm64", "disk": "100"}, 100)
    assert len(errs) == 2

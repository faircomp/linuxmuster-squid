# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""D1: turn a fresh Ubuntu 24.04 VM into a connected linuxmuster-squid host over SSH (ADR-021).

paramiko from the WebUI's Python, no new dependency. Security rules (not negotiable):
- The host key is fetched first and shown (SHA256 like ``ssh-keygen -lf``); the setup runs
  only after the admin confirmed exactly that fingerprint, against exactly that key:
  ``RejectPolicy`` with the confirmed key as the only known host key, never AutoAddPolicy.
- Password authentication only: ``allow_agent=False``, ``look_for_keys=False``; no key is
  generated, copied or left on the target.
- The password exists only in memory of the job process (stdin from the WebUI); sudo reads
  it with ``sudo -S`` from the channel's stdin; never in a command line, a file or a log.
- A fixed step list in this file. Inputs are checked against patterns first and enter the
  remote commands through ``shlex.quote`` only; nothing the browser sends is executed.
- Every step is idempotent, so a failed setup can simply be started again.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import shlex
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import keytab as keytab_mod
from .client import ControlPlaneClient
from .connections import CONFIG_PATH, ConnectionStore, normalize_fingerprint
from .jobs import Reporter

FQDN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
PACKAGE_DIR = "/usr/share/linuxmuster-squid-webui"
TLS_PORT = 8443
CONNECT_TIMEOUT = 15.0

STEPS: list[tuple[str, str]] = [
    ("ssh", "SSH-Verbindung mit dem bestätigten Host-Key"),
    ("preflight", "Ziel prüfen: Ubuntu 24.04, amd64, RAM, Platte, Uhrzeit"),
    ("time", "Uhrzeit mit dem Schulserver synchronisieren"),
    ("dns", "DNS-Server: der Schulserver"),
    ("hosts", "Hostname, /etc/hosts, cloud-init"),
    ("docker", "docker.io installieren"),
    ("package", "linuxmuster-squid installieren (Version des Plugins, sha256 geprüft)"),
    ("tls", "TLS-Listener einschalten (nur der Schulserver darf zugreifen)"),
    ("connection", "Token und Zertifikat lesen, Verbindung anlegen und testen"),
    ("keytab", "Keytab erzeugen und übertragen"),
    ("cleanup", "Aufräumen: kein Zugang bleibt auf dem Ziel"),
]


class StepFailed(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(detail)
        self.step = step
        self.detail = detail


def fingerprint(key_bytes: bytes) -> str:
    """``SHA256:<base64 without padding>``, as ``ssh-keygen -lf`` prints it."""
    digest = base64.b64encode(hashlib.sha256(key_bytes).digest()).decode("ascii")
    return "SHA256:" + digest.rstrip("=")


def scan_host_key(ip: str, port: int = 22, timeout: float = 10.0) -> dict[str, str]:
    """Step 1 of D1: the server's host key, nothing authenticated, nothing sent but SSH."""
    import paramiko

    sock = socket.create_connection((ip, port), timeout=timeout)
    transport = paramiko.Transport(sock)
    try:
        transport.banner_timeout = timeout
        transport.start_client(timeout=timeout)
        key = transport.get_remote_server_key()
        return {
            "keytype": key.get_name(),
            "key": base64.b64encode(key.asbytes()).decode("ascii"),
            "fingerprint": fingerprint(key.asbytes()),
        }
    finally:
        transport.close()


def connect(ip: str, user: str, password: str, keytype: str, key_b64: str) -> Any:
    """Log in with the password, accepting exactly the confirmed host key."""
    import paramiko

    key = paramiko.PKey.from_type_string(keytype, base64.b64decode(key_b64))
    client = paramiko.SSHClient()
    client.get_host_keys().add(ip, keytype, key)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(
        ip,
        port=22,
        username=user,
        password=password,
        allow_agent=False,
        look_for_keys=False,
        timeout=CONNECT_TIMEOUT,
        banner_timeout=CONNECT_TIMEOUT,
        auth_timeout=CONNECT_TIMEOUT,
    )
    return client


class Remote:
    """Runs the fixed scripts on the target; as root through ``sudo -S`` unless user is root."""

    def __init__(self, client: Any, user: str, sudo_password: str) -> None:
        self.client = client
        self.user = user
        self.sudo_password = sudo_password

    def run(self, script: str, timeout: float = 120.0, root: bool = True) -> tuple[int, str]:
        command = "/bin/sh -c " + shlex.quote(script)
        sudo = root and self.user != "root"
        if sudo:
            # -S: password from stdin, -k: always ask (so stdin is consumed the same way every
            # time), -p '': no prompt text in the output.
            command = "sudo -S -k -p '' -- " + command
        chan = self.client.get_transport().open_session(timeout=CONNECT_TIMEOUT)
        try:
            chan.settimeout(timeout)
            chan.set_combine_stderr(True)
            chan.exec_command(command)
            if sudo:
                chan.sendall((self.sudo_password + "\n").encode("utf-8"))
            chan.shutdown_write()
            chunks = []
            deadline = time.monotonic() + timeout
            while True:
                try:
                    data = chan.recv(65536)
                except socket.timeout:
                    raise StepFailed("", f"keine Antwort nach {timeout:.0f}s") from None
                if not data:
                    break
                chunks.append(data)
                if time.monotonic() > deadline:
                    raise StepFailed("", f"Zeitüberschreitung nach {timeout:.0f}s")
            status = chan.recv_exit_status()
        finally:
            chan.close()
        return status, b"".join(chunks).decode("utf-8", "replace")

    def must(self, step: str, script: str, timeout: float = 120.0, root: bool = True) -> str:
        try:
            status, out = self.run(script, timeout=timeout, root=root)
        except StepFailed as exc:
            raise StepFailed(step, exc.detail) from None
        if status != 0:
            raise StepFailed(step, f"Exit {status}\n{out}")
        return out


@dataclass
class Setup:
    """Validated input of a setup job (from the WebUI, checked again here)."""

    ip: str
    fqdn: str
    user: str
    password: str
    sudo_password: str
    keytype: str
    key: str
    serverip: str
    domain: str
    server_fqdn: str
    name: str
    display_name: str
    schools: list[str]
    keytab: bool

    @property
    def short(self) -> str:
        return self.fqdn.split(".", 1)[0]

    @classmethod
    def from_payload(cls, p: dict[str, Any]) -> "Setup":
        ip = str(ipaddress.IPv4Address(str(p["ip"])))
        serverip = str(ipaddress.IPv4Address(str(p["serverip"])))
        fqdn = str(p["fqdn"]).lower()
        domain = str(p["domain"]).lower()
        user = str(p["user"])
        if not FQDN_RE.match(fqdn) or not fqdn.endswith("." + domain) or not FQDN_RE.match(domain):
            raise ValueError("invalid fqdn/domain")
        if not USER_RE.match(user):
            raise ValueError("invalid user")
        server_fqdn = str(p["server_fqdn"]).lower()
        if not FQDN_RE.match(server_fqdn):
            raise ValueError("invalid server fqdn")
        password = str(p.get("password") or "")
        if not password:
            raise ValueError("password missing")
        return cls(
            ip=ip,
            fqdn=fqdn,
            user=user,
            password=password,
            sudo_password=str(p.get("sudo_password") or password),
            keytype=str(p["keytype"]),
            key=str(p["key"]),
            serverip=serverip,
            domain=domain,
            server_fqdn=server_fqdn,
            name=str(p["name"]),
            display_name=str(p.get("display_name") or ""),
            schools=[str(s) for s in p.get("schools") or []],
            keytab=bool(p.get("keytab", True)),
        )


def packaged_deb(package_dir: str = PACKAGE_DIR) -> tuple[Path, str, str]:
    """The linuxmuster-squid .deb built with this plugin: (path, version, sha256)."""
    debs = sorted(Path(package_dir).glob("linuxmuster-squid_*_amd64.deb"))
    if len(debs) != 1:
        raise StepFailed(
            "package", f"{package_dir}: genau ein linuxmuster-squid_*_amd64.deb erwartet"
        )
    deb = debs[0]
    expected = Path(f"{deb}.sha256").read_text().split()[0]
    actual = hashlib.sha256(deb.read_bytes()).hexdigest()
    if actual != expected:
        raise StepFailed("package", f"{deb}: sha256 {actual} statt {expected} (Paket beschädigt?)")
    version = deb.name.split("_")[1]
    return deb, version, actual


def parse_preflight(out: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


PREFLIGHT = (
    '. /etc/os-release; echo "os=$ID $VERSION_ID"; echo "arch=$(dpkg --print-architecture)"; '
    "echo \"mem=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)\"; "
    'echo "disk=$(df -Pm /var/lib | awk \'NR==2 {print $4}\')"; echo "time=$(date +%s)"'
)


def preflight_findings(facts: dict[str, str], now: float) -> tuple[list[str], list[str]]:
    """(errors, warnings) for the target, by install.md section 1."""
    errors, warnings = [], []
    if facts.get("os") != "ubuntu 24.04":
        errors.append(f"System „{facts.get('os')}“, erwartet Ubuntu 24.04")
    if facts.get("arch") != "amd64":
        errors.append(f"Architektur „{facts.get('arch')}“, erwartet amd64")
    mem = int(facts.get("mem") or 0)
    if mem < 1900:
        errors.append(f"{mem} MB RAM, mindestens 2 GB nötig (4 GB empfohlen)")
    elif mem < 3800:
        warnings.append(f"{mem} MB RAM, 4 GB empfohlen")
    disk = int(facts.get("disk") or 0)
    if disk < 3000:
        errors.append(f"{disk} MB frei unter /var/lib, mindestens 3 GB nötig")
    elif disk < 10000:
        warnings.append(f"{disk} MB frei unter /var/lib; Cache und Log-Verlauf brauchen mehr")
    skew = abs(int(facts.get("time") or 0) - int(now))
    if skew > 120:
        warnings.append(f"Uhr weicht {skew}s ab (wird im nächsten Schritt synchronisiert)")
    return errors, warnings


def time_script(serverip: str) -> str:
    ip = shlex.quote(serverip)
    return (
        "set -e; if systemctl is-active -q chrony; then "
        "mkdir -p /etc/chrony/sources.d; "
        f"printf 'server %s iburst\\n' {ip} > /etc/chrony/sources.d/linuxmuster-squid.sources; "
        "chronyc reload sources >/dev/null; "
        "else mkdir -p /etc/systemd/timesyncd.conf.d; "
        f"printf '[Time]\\nNTP=%s\\n' {ip} > /etc/systemd/timesyncd.conf.d/50-linuxmuster-squid.conf; "
        "timedatectl set-ntp true; systemctl restart systemd-timesyncd; fi; "
        # wait up to 20 s for the first sync, then report readable key=value lines
        "for i in $(seq 1 20); do "
        '[ "$(timedatectl show -p NTPSynchronized --value)" = yes ] && break; sleep 1; done; '
        f"echo server={ip}; "
        'echo "synced=$(timedatectl show -p NTPSynchronized --value)"; '
        "if systemctl is-active -q chrony; then "
        "echo \"offset=$(chronyc tracking | awk -F': ' '/^System time/ {print $2}')\"; "
        'else echo "offset=$(timedatectl timesync-status 2>/dev/null '
        "| awk -F': ' '/Offset/ {print $2}')\"; fi"
    )


def time_summary(out: str) -> tuple[str, str]:
    """(status, German text) of the time step from its key=value lines."""
    facts = parse_preflight(out)
    synced = facts.get("synced", "").strip() == "yes"
    text = f"NTP-Server {facts.get('server', '?')}, synchronisiert: {'ja' if synced else 'nein'}"
    if facts.get("offset", "").strip():
        text += f", Abweichung {facts['offset'].strip()}"
    if not synced:
        text += " (noch nicht; Kerberos verträgt höchstens 5 Minuten Abweichung)"
    return ("ok" if synced else "warning"), text


def dns_script(serverip: str, domain: str, server_fqdn: str) -> str:
    ip, dom, srv = shlex.quote(serverip), shlex.quote(domain), shlex.quote(server_fqdn)
    return (
        f"set -e; if getent hosts {srv} | grep -qw {ip}; then echo unchanged; exit 0; fi; "
        "mkdir -p /etc/systemd/resolved.conf.d; "
        f"printf '[Resolve]\\nDNS=%s\\nDomains=%s\\n' {ip} {dom} "
        "> /etc/systemd/resolved.conf.d/50-linuxmuster-squid.conf; "
        "systemctl restart systemd-resolved; sleep 2; "
        f"getent hosts {srv}"
    )


def hosts_script(ip: str, fqdn: str, short: str) -> str:
    qip, qfq, qshort = shlex.quote(ip), shlex.quote(fqdn), shlex.quote(short)
    tmpl = "/etc/cloud/templates/hosts.debian.tmpl"
    return (
        "set -e; "
        f"hostnamectl set-hostname {qshort}; "
        # the FQDN resolves to the LAN address on the host itself (install.md): drop every other
        # mapping of it and Ubuntu's 127.0.1.1 line, then add ours once
        f"awk -v ip={qip} -v fq={qfq} "
        '\'{keep=1; if ($1=="127.0.1.1") keep=0; '
        "for (i=2;i<=NF;i++) if ($i==fq && $1!=ip) keep=0} keep' /etc/hosts > /etc/hosts.lmn-squid; "
        "cat /etc/hosts.lmn-squid > /etc/hosts; rm -f /etc/hosts.lmn-squid; "
        f"grep -qx {shlex.quote(f'{ip} {fqdn} {short}')} /etc/hosts || "
        f"printf '%s %s %s\\n' {qip} {qfq} {qshort} >> /etc/hosts; "
        # cloud-init rewrites /etc/hosts from this template on every boot (manage_etc_hosts)
        f"if [ -f {tmpl} ]; then sed -i 's/^127\\.0\\.1\\.1\\([[:space:]]\\+{{{{fqdn}}}}\\)/{ip}\\1/' {tmpl}; fi; "
        f"getent hosts {qfq}"
    )


APT = "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 -q"


def run_setup(
    payload: dict[str, Any],
    rep: Reporter,
    connect_fn: Callable[..., Any] = connect,
    store: ConnectionStore | None = None,
    package_dir: str = PACKAGE_DIR,
    keytab_runner: keytab_mod.Runner = keytab_mod.run_cmd,
    now: Callable[[], float] = time.time,
) -> None:
    """The fixed step list; stops at the first failed step and says which and why."""
    store = store or ConnectionStore(CONFIG_PATH)
    try:
        s = Setup.from_payload(payload)
    except (KeyError, ValueError) as exc:
        rep.finish(f"Ungültige Eingabe: {exc}")
        return
    finally:
        payload.pop("password", None)
        payload.pop("sudo_password", None)
    rep.scrub += [s.password, s.sudo_password]
    client = None
    remote_tmp = ""
    current = "ssh"
    try:
        rep.set("ssh", "running")
        try:
            client = connect_fn(s.ip, s.user, s.password, s.keytype, s.key)
        except Exception as exc:  # noqa: BLE001 - paramiko raises many types; name it
            raise StepFailed("ssh", f"{type(exc).__name__}: {exc}") from None
        remote = Remote(client, s.user, s.sudo_password)
        rep.set("ssh", "ok", f"{s.user}@{s.ip}")

        current = "preflight"
        rep.set(current, "running")
        facts = parse_preflight(remote.must(current, PREFLIGHT, root=False))
        errors, warnings = preflight_findings(facts, now())
        if errors:
            raise StepFailed(current, "; ".join(errors))
        rep.set(current, "warning" if warnings else "ok", "; ".join(warnings) or str(facts))

        current = "time"
        rep.set(current, "running")
        rep.set(current, *time_summary(remote.must(current, time_script(s.serverip), timeout=90.0)))

        for current, script, timeout in (
            ("dns", dns_script(s.serverip, s.domain, s.server_fqdn), 60.0),
            ("hosts", hosts_script(s.ip, s.fqdn, s.short), 60.0),
            ("docker", f"set -e; {APT} update && {APT} install -y docker.io", 1500.0),
        ):
            rep.set(current, "running")
            rep.set(current, "ok", remote.must(current, script, timeout=timeout))

        current = "package"
        rep.set(current, "running")
        deb, version, sha = packaged_deb(package_dir)
        remote_tmp = remote.must(
            current, "mktemp -d /tmp/lmn-squid-setup.XXXXXXXX", root=False
        ).strip()
        if not re.match(r"^/tmp/lmn-squid-setup\.[A-Za-z0-9]{8}$", remote_tmp):
            raise StepFailed(current, f"unerwartetes Temp-Verzeichnis {remote_tmp!r}")
        remote_deb = f"{remote_tmp}/{deb.name}"
        sftp = client.open_sftp()
        try:
            sftp.put(str(deb), remote_deb)
        finally:
            sftp.close()
        out = remote.must(
            current,
            f"set -e; echo {shlex.quote(f'{sha}  {remote_deb}')} | sha256sum -c --status; "
            f"{APT} install -y {shlex.quote(remote_deb)}; "
            "dpkg-query -W -f='${Version}' linuxmuster-squid",
            timeout=900.0,
        )
        installed = out.strip().splitlines()[-1] if out.strip() else ""
        if installed != version:
            raise StepFailed(current, f"installiert ist {installed!r}, erwartet {version}\n{out}")
        rep.set(current, "ok", f"linuxmuster-squid {version} (sha256 {sha[:12]}…)")

        current = "tls"
        rep.set(current, "running")
        rep.set(
            current,
            "ok",
            remote.must(
                current,
                f"set -e; lmnsquid tls enable --bind-host {shlex.quote(s.ip)} --port {TLS_PORT} "
                f"--allow {shlex.quote(s.serverip)}; systemctl restart linuxmuster-squid; "
                "for i in $(seq 1 40); do lmnsquid health >/dev/null 2>&1 && exit 0; sleep 1; done; "
                "echo 'API antwortet nicht'; exit 1",
                timeout=120.0,
            ),
        )

        current = "connection"
        rep.set(current, "running")
        fp = normalize_fingerprint(remote.must(current, "lmnsquid tls fingerprint").strip())
        token = remote.must(
            current,
            'sed -n \'s/^api_token: *"\\{0,1\\}\\([^" ]*\\)"\\{0,1\\} *$/\\1/p\' '
            "/etc/linuxmuster-squid/config.yml",
        ).strip()
        rep.scrub.append(token)
        data = {
            "name": s.name,
            "display_name": s.display_name,
            "url": f"https://{s.ip}:{TLS_PORT}",
            "token": token,
            "fingerprint": fp,
            "schools": s.schools,
            "fqdn": s.fqdn,
        }
        existing = store.get(s.name)
        if existing is not None and existing.url != data["url"]:
            raise StepFailed(current, f"Verbindung {s.name} zeigt auf {existing.url}")
        conn = store.update(s.name, data) if existing is not None else store.add(data)
        assert conn is not None
        cp = ControlPlaneClient(conn)
        api_version = (cp.request("GET", "/v1/version") or {}).get("version")
        if api_version != version:
            raise StepFailed(current, f"API meldet Version {api_version}, erwartet {version}")
        rep.set(current, "ok", f"Verbindung {s.name} → {conn.url}, Zertifikat gepinnt")
        rep.result(connection=s.name, fqdn=s.fqdn, version=version)

        current = "keytab"
        if s.keytab:
            rep.set(current, "running")
            rep.set(current, "ok", provision_and_deliver(cp, s.fqdn, keytab_runner))
        else:
            rep.set(current, "skipped", "nicht gewünscht")

        current = "cleanup"
        rep.set(current, "running")
        remote.must(current, f"rm -rf {shlex.quote(remote_tmp)}", root=False)
        remote_tmp = ""
        # drop any cached sudo credential; nothing was installed for SSH access
        remote.run("sudo -K", root=False)
        rep.set(
            current,
            "ok",
            "Temp-Verzeichnis gelöscht, sudo-Anmeldung verworfen, kein Schlüssel hinterlegt",
        )
        rep.finish()
    except StepFailed as exc:
        rep.set(exc.step or current, "failed", exc.detail)
        rep.finish(f"Schritt „{exc.step or current}“ fehlgeschlagen")
    except Exception as exc:  # noqa: BLE001 - every failure ends the job with its step
        rep.set(current, "failed", f"{type(exc).__name__}: {getattr(exc, 'message', exc)}")
        rep.finish(f"Schritt „{current}“ fehlgeschlagen")
    finally:
        if client is not None:
            if remote_tmp:
                try:
                    Remote(client, s.user, s.sudo_password).run(
                        f"rm -rf {shlex.quote(remote_tmp)}", root=False
                    )
                except Exception:  # noqa: BLE001 - best effort cleanup after a failure
                    pass
            client.close()


def provision_and_deliver(
    cp: ControlPlaneClient, fqdn: str, run: keytab_mod.Runner = keytab_mod.run_cmd
) -> str:
    """D2 on an existing connection: account, export, PUT to every keytab name, restarts."""
    account = keytab_mod.account_name(fqdn)
    state = keytab_mod.ensure_account(account, run)
    data, _log = keytab_mod.export(fqdn, account, run)
    instances = cp.request("GET", "/v1/instances") or []
    names = keytab_mod.secret_names(instances)
    keytab_mod.deliver(cp, data, names)
    del data
    failed = keytab_mod.restart_instances(cp, instances)
    text = f"Dienstkonto {account} ({state}), Keytab als {', '.join(names)} übertragen"
    if instances:
        text += f", {len(instances) - len(failed)}/{len(instances)} Instanzen neu gestartet"
    if failed:
        raise StepFailed("keytab", text + "; fehlgeschlagen: " + "; ".join(failed))
    return text


KEYTAB_STEPS: list[tuple[str, str]] = [
    ("keytab", "Keytab erzeugen, übertragen, Instanzen neu starten")
]


def run_keytab(
    payload: dict[str, Any],
    rep: Reporter,
    store: ConnectionStore | None = None,
    keytab_runner: keytab_mod.Runner = keytab_mod.run_cmd,
) -> None:
    store = store or ConnectionStore(CONFIG_PATH)
    try:
        conn = store.get(str(payload["connection"]))
        fqdn = str(payload["fqdn"]).lower()
        if conn is None or not FQDN_RE.match(fqdn):
            raise ValueError("Verbindung unbekannt oder FQDN ungültig")
        rep.set("keytab", "running")
        rep.set(
            "keytab", "ok", provision_and_deliver(ControlPlaneClient(conn), fqdn, keytab_runner)
        )
        if not conn.fqdn:
            store.update(conn.name, {**conn.public(), "token": "", "fqdn": fqdn})
        rep.finish()
    except StepFailed as exc:
        rep.set("keytab", "failed", exc.detail)
        rep.finish("Keytab nicht erzeugt bzw. nicht vollständig übertragen")
    except Exception as exc:  # noqa: BLE001
        rep.set("keytab", "failed", f"{type(exc).__name__}: {getattr(exc, 'message', exc)}")
        rep.finish("Keytab nicht erzeugt bzw. nicht vollständig übertragen")

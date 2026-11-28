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

Robustness on a freshly booted VM: a ``settle`` step waits for cloud-init and finishes an
interrupted dpkg run; the long package steps (``settle``, ``docker``, ``package``) run on the
target as transient systemd units (``lmn-squid-setup-<step>``) and are polled over SSH, so a
dropped SSH session or a killed job never leaves apt/dpkg half done, and a new run first waits
for a still running unit of an earlier one. Every SSH channel has a read timeout, the transport
a keepalive, SFTP a timeout; a sudo password can never reach a command's stdin (``exec
</dev/null`` first).
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import shlex
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import keytab as keytab_mod
from . import precheck
from .client import ControlPlaneClient, ControlPlaneError
from .connections import CONFIG_PATH, ConnectionStore, normalize_fingerprint
from .jobs import Reporter

FQDN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
PACKAGE_DIR = "/usr/share/linuxmuster-squid-webui"
TLS_PORT = 8443
CONNECT_TIMEOUT = 15.0
KEEPALIVE = 15
SFTP_TIMEOUT = 120.0
EXIT_STATUS_WAIT = 30.0
# Remote state of the detached steps (rc and log) and the staged .deb: root-only directories
# (0700, files 0600), removed after every job, successful or not.
STATUS_DIR = "/run/lmn-squid-setup.status"
STAGE_DIR = "/run/lmn-squid-setup"
POLL = 5.0

STEPS: list[tuple[str, str]] = [
    ("ssh", "SSH-Verbindung mit dem bestätigten Host-Key"),
    ("preflight", "Ziel prüfen: Ubuntu 24.04, amd64, RAM, Platte, Uhrzeit, Adresse"),
    ("settle", "Warten auf cloud-init und laufende Paketvorgänge"),
    ("time", "Uhrzeit mit dem Schulserver synchronisieren"),
    ("dns", "DNS-Server: der Schulserver"),
    ("hosts", "Hostname, /etc/hosts, cloud-init"),
    ("docker", "Docker (docker.io, ein vorhandenes Docker bleibt)"),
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


def require_paramiko() -> Any:
    """paramiko from the WebUI's venv (webui7 does not pin it); 3.2 brought
    ``PKey.from_type_string``, which :func:`connect` needs."""
    import paramiko

    if not hasattr(paramiko.PKey, "from_type_string"):
        raise RuntimeError(
            f"paramiko {getattr(paramiko, '__version__', '?')} im Python der WebUI ist zu alt "
            "(nötig: 3.2 oder neuer)"
        )
    return paramiko


def scan_host_key(ip: str, port: int = 22, timeout: float = 10.0) -> dict[str, str]:
    """Step 1 of D1: the server's host key, nothing authenticated, nothing sent but SSH."""
    paramiko = require_paramiko()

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
    paramiko = require_paramiko()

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
        transport = client.get_transport()
        if hasattr(transport, "set_keepalive"):
            # a dead peer is noticed instead of a channel waiting forever (NAT, cable)
            transport.set_keepalive(KEEPALIVE)

    def run(self, script: str, timeout: float = 120.0, root: bool = True) -> tuple[int, str]:
        # exec </dev/null first: what sudo did not read of stdin (NOPASSWD, cached
        # credentials) can never become the input of a command in the script.
        command = "/bin/sh -c " + shlex.quote("exec </dev/null; " + script)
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
            event = getattr(chan, "status_event", None)
            if event is not None and not event.wait(EXIT_STATUS_WAIT):
                raise StepFailed("", f"kein Exit-Status nach {EXIT_STATUS_WAIT:.0f}s")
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

    def put(self, local: str, remote: str) -> None:
        """SFTP upload with a timeout on its channel (a stalled network fails the step)."""
        sftp = self.client.open_sftp()
        try:
            channel = sftp.get_channel() if hasattr(sftp, "get_channel") else None
            if channel is not None:
                channel.settimeout(SFTP_TIMEOUT)
            sftp.put(local, remote)
        finally:
            sftp.close()

    def detached(
        self,
        step: str,
        script: str,
        timeout: float,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> str:
        """Run ``script`` as root in the transient unit ``lmn-squid-setup-<step>`` and poll it.

        The unit survives a dropped SSH session; a unit of an earlier run that still works is
        waited for first, so two apt runs never overlap. Returns the end of its output.
        """
        unit = f"lmn-squid-setup-{step}.service"
        log, rc = f"{STATUS_DIR}/{step}.log", f"{STATUS_DIR}/{step}.rc"
        deadline = clock() + timeout
        active = f"systemctl is-active {unit} || true"
        while self.must(step, active, timeout=30.0).strip() in (
            "active",
            "activating",
            "deactivating",
            "reloading",
        ):
            if clock() > deadline:
                raise StepFailed(step, f"{unit} eines früheren Laufs arbeitet noch")
            sleep(POLL)
        inner = (
            f"umask 077; exec >{log} 2>&1 </dev/null; ( {script} ); "
            f"echo $? > {rc}.tmp; mv {rc}.tmp {rc}"
        )
        self.must(
            step,
            f"set -e; install -d -m 0700 -o root -g root {STATUS_DIR}; "
            f"systemctl reset-failed {unit} >/dev/null 2>&1 || true; rm -f {log} {rc} {rc}.tmp; "
            f"systemd-run --unit={unit} --collect --quiet "
            f"--description='linuxmuster-squid setup: {step}' /bin/sh -c {shlex.quote(inner)}",
            timeout=60.0,
        )
        poll = (
            f'if [ -f {rc} ]; then echo "rc=$(cat {rc})"; fi; '
            f'echo "state=$(systemctl is-active {unit})"'
        )
        while True:
            facts = parse_preflight(self.must(step, poll, timeout=30.0))
            if "rc" in facts:
                break
            if facts.get("state", "").strip() not in ("active", "activating", "reloading"):
                # ended without writing its rc: killed (reboot, OOM, systemctl stop)
                facts = parse_preflight(self.must(step, poll, timeout=30.0))
                if "rc" in facts:
                    break
                raise StepFailed(step, f"{unit} endete ohne Ergebnis (abgebrochen?)")
            if clock() > deadline:
                raise StepFailed(
                    step,
                    f"Zeitüberschreitung nach {timeout:.0f}s; {unit} arbeitet auf dem Ziel "
                    "weiter, die Einrichtung später erneut starten (sie wartet darauf)",
                )
            sleep(POLL)
        _, out = self.run(f"tail -c 6000 {log}", timeout=30.0)
        out = clean_output(out)[-3500:]
        code = facts["rc"].strip()
        if code != "0":
            raise StepFailed(step, f"Exit {code}\n{out}")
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
    timezone: str = ""  # the school server's zone, set on the VM too (filter schedules)
    # clients of the TLS listener this setup needs (default: the school server)
    tls_allow: list[str] = field(default_factory=list)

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
            timezone=str(p.get("timezone") or "")
            if TZ_RE.match(str(p.get("timezone") or ""))
            else "",
            tls_allow=[str(ipaddress.IPv4Address(str(a))) for a in p.get("tls_allow") or []]
            or [serverip],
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


def preflight_script(ip: str) -> str:
    """PREFLIGHT plus whether ``ip`` is an address of the target (the TLS listener binds it)."""
    q = shlex.quote(ip)
    return (
        PREFLIGHT + f"; echo ip={q}; if ip -o -4 addr show | awk '{{print $4}}' | cut -d/ -f1 "
        f"| grep -qxF {q}; then echo ipok=yes; else echo ipok=no; fi"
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
    if facts.get("ipok") == "no":
        errors.append(
            f"Die Adresse {facts.get('ip')} ist auf dem Ziel nicht eingerichtet (NAT, falsche "
            "Adresse in der devices.csv?): der TLS-Listener kann sich nicht daran binden"
        )
    return errors, warnings


TZ_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}$")


def time_script(serverip: str, timezone: str = "") -> str:
    """NTP from the school server, and its time zone (idempotent; only a valid zone name)."""
    ip = shlex.quote(serverip)
    tz = ""
    if TZ_RE.match(timezone):
        zone = shlex.quote(timezone)
        tz = (
            f"if [ -e /usr/share/zoneinfo/{zone} ] && "
            f'[ "$(timedatectl show -p Timezone --value)" != {zone} ]; then '
            f"timedatectl set-timezone {zone}; fi; "
        )
    return (
        "set -e; " + tz + "if systemctl is-active -q chrony; then "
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
        'echo "timezone=$(timedatectl show -p Timezone --value)"; '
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
    if facts.get("timezone", "").strip():
        text += f", Zeitzone {facts['timezone'].strip()}"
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
        # and must not set the host name back from its metadata on the next boot
        "if [ -d /etc/cloud/cloud.cfg.d ]; then printf 'preserve_hostname: true\\n' "
        "> /etc/cloud/cloud.cfg.d/99-linuxmuster-squid.cfg; fi; "
        f"getent hosts {qfq}"
    )


APT = (
    "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 "
    "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "
    "-o Dpkg::Progress-Fancy=0 -o APT::Color=0 -q"
)

# dpkg's own progress ("(Reading database ... 5%") is written with carriage returns and
# not silenced by apt's -q: dropped from what the WebUI shows.
_PROGRESS = re.compile(r"^\(Reading database \.\.\. *\d+%\s*$")


def clean_output(text: str) -> str:
    lines = []
    for line in text.replace("\r", "\n").splitlines():
        if _PROGRESS.match(line.strip()) or not line.strip():
            continue
        lines.append(line)
    return "\n".join(lines) + ("\n" if lines else "")


def ssh_lost(exc: BaseException) -> bool:
    """A dropped SSH session (paramiko's SSHException/EOFError, a socket error)."""
    return isinstance(exc, (EOFError, OSError)) or type(exc).__name__ in (
        "SSHException",
        "ChannelException",
        "NoValidConnectionsError",
    )


SSH_LOST = (
    "Die SSH-Verbindung zur VM ist abgerissen ({error}). Ein laufender Paketvorgang läuft auf "
    "der VM zu Ende. Setup erneut starten, alle Schritte sind wiederholbar."
)

# cloud-init may still install packages or rewrite /etc/hosts and the host name right after
# the VM booted; an interrupted dpkg run (a dropped session before this release, a power cut)
# makes every apt-get refuse. dpkg has no lock timeout: retried while another one holds it.
SETTLE = (
    "set -e; if command -v cloud-init >/dev/null 2>&1; then "
    "timeout 900 cloud-init status --wait >/dev/null 2>&1 || true; "
    'echo "cloud-init: $(cloud-init status 2>/dev/null | head -n 1)"; fi; '
    "for i in $(seq 1 60); do "
    "if out=$(DEBIAN_FRONTEND=noninteractive dpkg --force-confdef --force-confold "
    '--configure -a 2>&1); then echo "dpkg: in Ordnung"; exit 0; fi; '
    'case "$out" in *lock*) sleep 10 ;; *) echo "$out"; exit 1 ;; esac; done; '
    "echo 'dpkg ist seit 10 Minuten gesperrt'; exit 1"
)

APT_UPDATE = (
    "ok=0; for i in $(seq 1 30); do if " + APT + " update; then ok=1; break; fi; "
    "echo 'apt-get update fehlgeschlagen, neuer Versuch in 10 s'; sleep 10; done; "
    "[ $ok = 1 ] || { echo 'apt-get update scheitert seit 5 Minuten'; exit 1; }"
)

# A working Docker stays as it is (docker.io and docker-ce conflict: installing one removes
# the other with every running container); --no-remove makes apt fail instead of removing.
DOCKER = (
    "set -e; if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then "
    'echo "Docker vorhanden: $(docker --version)"; exit 0; fi; '
    "if dpkg-query -W -f='${Status}\\n' docker-ce docker.io 2>/dev/null "
    "| grep -q 'install ok installed'; then systemctl enable --now docker || true; "
    'if docker info >/dev/null 2>&1; then echo "Docker vorhanden: $(docker --version)"; '
    "exit 0; fi; echo 'Docker ist installiert, startet aber nicht:'; "
    "systemctl status --no-pager -n 15 docker || true; exit 1; fi; "
    + APT_UPDATE
    + "; "
    + APT
    + " install -y --no-remove docker.io; docker --version"
)


def package_script(remote_deb: str, sha: str) -> str:
    """Copy the uploaded .deb into a root-only directory, check it there, install from there.

    The upload lies in a directory of the SSH user, who could swap it between a check and
    the install; root's copy cannot be changed by that user any more.
    """
    staged = f"{STAGE_DIR}/{Path(remote_deb).name}"
    return (
        f"set -e; rm -rf {STAGE_DIR}; install -d -m 0700 -o root -g root {STAGE_DIR}; "
        f"install -m 0600 -o root -g root {shlex.quote(remote_deb)} {shlex.quote(staged)}; "
        f"echo {shlex.quote(f'{sha}  {staged}')} | sha256sum -c --status "
        "|| { echo 'sha256 des Pakets stimmt nicht'; exit 1; }; "
        + APT_UPDATE
        + "; "
        + APT
        + f" install -y --no-remove {shlex.quote(staged)}"
    )


# After every job: the status and staging directories go, unless a detached step of it still
# works (a step that timed out keeps running; it needs its files).
# Also the upload directories of earlier, killed runs (/tmp/lmn-squid-setup.XXXXXXXX).
CLEANUP = (
    "if systemctl list-units --no-legend --state=active,activating 'lmn-squid-setup-*' "
    f"| grep -q .; then echo 'Paketvorgang läuft noch, {STAGE_DIR} bleibt'; "
    f"else rm -rf {STAGE_DIR} {STATUS_DIR} /tmp/lmn-squid-setup.[A-Za-z0-9]*; fi"
)


CONFIG_YML = "/etc/linuxmuster-squid/config.yml"


def tls_script(ip: str, allow: str | list[str], config: str = CONFIG_YML) -> str:
    """Turn the TLS listener on and check that it really listens; on failure say why.

    ``allow``: the clients this setup needs (the school server; for the edulution plugin the
    edulution host and the school server). Clients the listener already allows stay allowed,
    so a setup run from the WebUI does not lock out the edulution plugin or the other way
    round (``tls_allowed_clients`` is the JSON list ``lmnsquid tls enable`` writes).
    """
    qip, port = shlex.quote(ip), TLS_PORT
    listen = shlex.quote(f"{ip}:{port}")
    wanted = [allow] if isinstance(allow, str) else list(allow)
    args = " ".join(f"--allow {shlex.quote(a)}" for a in wanted)
    keep = (
        f"set -- {args}; if [ -f {shlex.quote(config)} ]; then "
        f"for a in $(sed -n 's/^tls_allowed_clients: *//p' {shlex.quote(config)} "
        "| tr -d '[]\",'); do "
        'case "$a" in *[!0-9a-fA-F.:/]*) ;; *) set -- "$@" --allow "$a" ;; esac; done; fi; '
    )
    return (
        "set -e; " + keep + f'lmnsquid tls enable --bind-host {qip} --port {port} "$@"; '
        "systemctl restart linuxmuster-squid; "
        "ok=0; for i in $(seq 1 40); do if lmnsquid health >/dev/null 2>&1; then ok=1; break; fi; "
        "sleep 1; done; "
        f"if [ $ok = 1 ]; then for i in $(seq 1 15); do "
        f'if ss -Hltn "sport = :{port}" | grep -qF {listen}; then '
        f"echo TLS-Listener auf {listen}; exit 0; fi; sleep 1; done; "
        f"echo 'Die API läuft, aber der TLS-Listener {ip}:{port} nicht:'; "
        "else echo 'Die API antwortet nicht:'; fi; "
        "journalctl -u linuxmuster-squid -n 15 --no-pager -o cat || true; "
        "systemctl status --no-pager -n 0 linuxmuster-squid || true; exit 1"
    )


def api_version_matches(deb_version: str, api_version: Any) -> bool:
    """The control plane reports the PEP 440 form of the Debian version (controlplane/setup.py
    turns ``7.3.11~rc1`` into ``7.3.11rc1``)."""
    return isinstance(api_version, str) and api_version == deb_version.replace("~", "")


def run_setup(
    payload: dict[str, Any],
    rep: Reporter,
    connect_fn: Callable[..., Any] = connect,
    store: ConnectionStore | None = None,
    package_dir: str = PACKAGE_DIR,
    keytab_runner: keytab_mod.Runner = keytab_mod.run_cmd,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    make_keytab: KeytabMaker | None = None,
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
        facts = parse_preflight(remote.must(current, preflight_script(s.ip), root=False))
        errors, warnings = preflight_findings(facts, now())
        if errors:
            raise StepFailed(current, "; ".join(errors))
        rep.set(current, "warning" if warnings else "ok", "; ".join(warnings) or str(facts))

        current = "settle"
        rep.set(current, "running")
        rep.set(current, "ok", remote.detached(current, SETTLE, timeout=1800.0, sleep=sleep))

        current = "time"
        rep.set(current, "running")
        rep.set(
            current,
            *time_summary(remote.must(current, time_script(s.serverip, s.timezone), timeout=90.0)),
        )

        for current, script in (
            ("dns", dns_script(s.serverip, s.domain, s.server_fqdn)),
            ("hosts", hosts_script(s.ip, s.fqdn, s.short)),
        ):
            rep.set(current, "running")
            rep.set(current, "ok", remote.must(current, script, timeout=60.0))

        current = "docker"
        rep.set(current, "running")
        rep.set(current, "ok", remote.detached(current, DOCKER, timeout=1800.0, sleep=sleep))

        current = "package"
        rep.set(current, "running")
        deb, version, sha = packaged_deb(package_dir)
        found = parse_preflight(
            remote.must(
                current,
                "v=$(dpkg-query -W -f='${Version}' linuxmuster-squid 2>/dev/null || true); "
                'echo "installed=$v"; if [ -n "$v" ] && '
                f'dpkg --compare-versions "$v" gt {shlex.quote(version)}; '
                "then echo newer=yes; else echo newer=no; fi",
                root=False,
            )
        )
        if found.get("newer") == "yes":
            raise StepFailed(
                current,
                f"Auf dem Proxy ist linuxmuster-squid {found.get('installed')} installiert, "
                f"neuer als {version} aus diesem Plugin. Das Setup stuft nicht herunter: zuerst "
                "linuxmuster-squid-webui auf dem Schulserver auf diese Version (oder neuer) "
                "aktualisieren. Auf dem Proxy wurde nichts geändert.",
            )
        # leftovers of earlier, killed runs (their uploads and staged copies) go first
        remote.must(current, CLEANUP)
        remote_tmp = remote.must(
            current, "mktemp -d /tmp/lmn-squid-setup.XXXXXXXX", root=False
        ).strip()
        if not re.match(r"^/tmp/lmn-squid-setup\.[A-Za-z0-9]{8}$", remote_tmp):
            raise StepFailed(current, f"unerwartetes Temp-Verzeichnis {remote_tmp!r}")
        remote_deb = f"{remote_tmp}/{deb.name}"
        remote.put(str(deb), remote_deb)
        try:
            out = remote.detached(
                current, package_script(remote_deb, sha), timeout=1800.0, sleep=sleep
            )
        except StepFailed as exc:
            if "DOWNGRADED" in exc.detail or "were downgraded" in exc.detail:
                raise StepFailed(
                    current,
                    "apt wollte linuxmuster-squid herunterstufen und hat abgebrochen; nichts "
                    f"entfernt.\n{exc.detail}",
                ) from None
            raise
        installed = remote.must(
            current, "dpkg-query -W -f='${Version}' linuxmuster-squid", root=False
        ).strip()
        if installed != version:
            raise StepFailed(current, f"installiert ist {installed!r}, erwartet {version}\n{out}")
        rep.set(current, "ok", f"linuxmuster-squid {version} (sha256 {sha[:12]}…)")

        current = "tls"
        rep.set(current, "running")
        rep.set(current, "ok", remote.must(current, tls_script(s.ip, s.tls_allow), timeout=150.0))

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
        try:
            api_version = (cp.request("GET", "/v1/version") or {}).get("version")
        except ControlPlaneError as exc:
            if exc.kind == "allowlist":
                raise StepFailed(
                    current,
                    f"Der Proxy lässt nur {', '.join(s.tls_allow)} zu, dieser Rechner kommt "
                    "offenbar mit einer anderen Adresse an (mehrere Netze, NAT). Auf dem Proxy "
                    "'lmnsquid tls enable --bind-host … --allow <Adresse>' mit der Adresse aus "
                    "'journalctl -u linuxmuster-squid' ausführen, dann erneut starten.",
                ) from None
            raise
        if not api_version_matches(version, api_version):
            raise StepFailed(current, f"API meldet Version {api_version}, erwartet {version}")
        rep.set(current, "ok", f"Verbindung {s.name} → {conn.url}, Zertifikat gepinnt")
        rep.result(connection=s.name, fqdn=s.fqdn, version=version)

        current = "keytab"
        if s.keytab:
            rep.set(current, "running")
            rep.set(
                current,
                "ok",
                provision_and_deliver(cp, s.fqdn, keytab_runner, sleep=sleep, make=make_keytab),
            )
        else:
            rep.set(current, "skipped", "nicht gewünscht")

        current = "cleanup"
        rep.set(current, "running")
        remote.must(current, f"rm -rf {shlex.quote(remote_tmp)}", root=False)
        remote_tmp = ""
        remote.must(current, CLEANUP)
        # drop any cached sudo credential; nothing was installed for SSH access
        remote.run("sudo -K", root=False)
        rep.set(
            current,
            "ok",
            "Temp-Verzeichnis gelöscht, sudo-Anmeldung verworfen, kein Schlüssel hinterlegt",
        )
        rep.finish()
    except StepFailed as exc:
        current = exc.step or current
        rep.set(current, "failed", exc.detail)
        rep.finish(f"Schritt „{current}“ fehlgeschlagen")
    except Exception as exc:  # noqa: BLE001 - every failure ends the job with its step
        error = f"{type(exc).__name__}: {getattr(exc, 'message', exc)}"
        if ssh_lost(exc):
            rep.set(current, "failed", SSH_LOST.format(error=error))
            rep.finish(f"Schritt „{current}“ fehlgeschlagen: SSH-Verbindung abgerissen")
        else:
            rep.set(current, "failed", error)
            rep.finish(f"Schritt „{current}“ fehlgeschlagen")
    finally:
        if client is not None:
            # best effort after a failure (the session may be gone): the temp upload, the
            # staged copy and the step status do not stay on the VM
            cleanup = [(CLEANUP, True)] if current not in ("ssh", "preflight", "cleanup") else []
            if remote_tmp:
                cleanup.insert(0, (f"rm -rf {shlex.quote(remote_tmp)}", False))
            for script, root in cleanup:
                try:
                    Remote(client, s.user, s.sudo_password).run(script, root=root, timeout=30.0)
                except Exception:  # noqa: BLE001 - best effort cleanup after a failure
                    pass
            client.close()


# fqdn, account, drop_old -> (keytab, "angelegt"/"vorhanden", rotate mode, was disabled)
KeytabMaker = Callable[[str, str, bool], tuple[bytes, str, str, bool]]


def local_keytab(run: keytab_mod.Runner = keytab_mod.run_cmd) -> KeytabMaker:
    """The keytab made on this host (the WebUI runs as root on the DC): account, rotation,
    export by provision-keytab.sh. The edulution plugin runs the same steps on the DC over SSH."""

    def make(fqdn: str, account: str, drop_old: bool) -> tuple[bytes, str, str, bool]:
        # setpassword enables the account as a side effect (Samba's samdb.setpassword calls
        # enable_account): the admin started this on purpose, so it is done, but said.
        was_disabled = keytab_mod.is_disabled(keytab_mod.account_attrs(account, run))
        state = keytab_mod.ensure_account(account, run)
        rotate = "" if state == "angelegt" else ("drop" if drop_old else "keep")
        data, _log = keytab_mod.export(fqdn, account, run, rotate=rotate)
        return data, state, rotate, was_disabled

    return make


DELIVER_TRIES = 3
DELIVER_WAIT = 10.0


def preflight_control_plane(cp: ControlPlaneClient) -> list[dict[str, Any]]:
    """Before the key changes in AD: the proxy answers over the pinned connection, takes the
    token and has the write-only secrets endpoint (PUT /v1/secrets, 7.3.11). Returns its
    instances. Every failure here leaves AD untouched."""
    try:
        cp.request("GET", "/v1/version")
        instances = cp.request("GET", "/v1/instances") or []
        names = keytab_mod.secret_names(instances)
        cp.request("GET", f"/v1/secrets/{names[0]}")
    except ControlPlaneError as exc:
        if exc.status == 404:
            raise StepFailed(
                "keytab",
                "Control Plane zu alt: der Proxy kennt den Keytab-Empfang (PUT /v1/secrets) "
                "noch nicht. Erst linuxmuster-squid auf dem Proxy aktualisieren (7.3.11 oder "
                "neuer). Im AD wurde nichts geändert.",
            ) from None
        raise StepFailed(
            "keytab",
            f"Proxy vor der Schlüsseländerung nicht nutzbar: {exc.message}. Im AD wurde "
            "nichts geändert.",
        ) from None
    return list(instances)


def provision_and_deliver(
    cp: ControlPlaneClient,
    fqdn: str,
    run: keytab_mod.Runner = keytab_mod.run_cmd,
    drop_old: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    make: KeytabMaker | None = None,
) -> str:
    """D2: check the proxy first, then account and new key (an existing account is rotated),
    PUT to every keytab name the host's instances use (retried), then each instance restarted
    and waited for until healthy. ``make`` makes the keytab (default: on this host with
    ``run``)."""
    account = keytab_mod.account_name(fqdn)
    instances = preflight_control_plane(cp)
    names = keytab_mod.secret_names(instances)
    try:
        data, state, rotate, was_disabled = (make or local_keytab(run))(fqdn, account, drop_old)
    except keytab_mod.KeytabError as exc:
        raise StepFailed("keytab", str(exc)) from None
    for attempt in range(1, DELIVER_TRIES + 1):
        try:
            keytab_mod.deliver(cp, data, names)
            break
        except ControlPlaneError as exc:
            if attempt == DELIVER_TRIES:
                del data
                if not rotate:
                    raise StepFailed(
                        "keytab",
                        f"Keytab nicht übertragen ({exc.message}). Konto {account} ist neu "
                        "angelegt; den Keytab-Knopf erneut drücken, wenn der Proxy erreichbar ist.",
                    ) from None
                raise StepFailed(
                    "keytab",
                    f"ACHTUNG: Der Schlüssel des Dienstkontos {account} wurde im AD geändert "
                    f"(neue Schlüsselversion), die Keytab kam aber nach {DELIVER_TRIES} "
                    f"Versuchen nicht beim Proxy an: {exc.message}. Die Instanzen arbeiten mit "
                    "der bisherigen Keytab weiter: Clients mit schon ausgestelltem Ticket bis zu "
                    "dessen Ablauf, neue Anmeldungen scheitern (407). Jetzt den Keytab-Knopf an "
                    "der Verbindung dieses Proxys erneut drücken.",
                ) from None
            sleep(DELIVER_WAIT * attempt)
    del data
    failed = keytab_mod.restart_instances(cp, instances, sleep=sleep, clock=clock)
    key = {
        "": "neu",
        "keep": "neuer Schlüssel, der vorige bleibt bis zum Ablauf ausgestellter Tickets gültig",
        "drop": "neuer Schlüssel, der vorige ist ungültig",
    }[rotate]
    text = (
        f"Dienstkonto {account} ({state}; {key}; nur AES), Keytab als {', '.join(names)} übertragen"
    )
    if was_disabled and rotate:
        text = f"Dienstkonto {account} war deaktiviert und wurde wieder aktiviert. " + text
    if instances:
        text += (
            f", {len(instances) - len(failed)}/{len(instances)} Instanzen neu gestartet und gesund"
        )
    if failed:
        raise StepFailed("keytab", text + "; nicht gesund: " + "; ".join(failed))
    return text


KEYTAB_STEPS: list[tuple[str, str]] = [
    ("keytab", "Neuen Schlüssel erzeugen, Keytab übertragen, Instanzen einzeln neu starten")
]


def run_keytab(
    payload: dict[str, Any],
    rep: Reporter,
    store: ConnectionStore | None = None,
    keytab_runner: keytab_mod.Runner = keytab_mod.run_cmd,
    sleep: Callable[[float], None] = time.sleep,
    check: Callable[..., precheck.Result] = precheck.keytab_target,
    make_keytab: KeytabMaker | None = None,
) -> None:
    store = store or ConnectionStore(CONFIG_PATH)
    try:
        conn = store.get(str(payload["connection"]))
        fqdn = str(payload["fqdn"]).lower()
        if conn is None or not FQDN_RE.match(fqdn):
            raise ValueError("Verbindung unbekannt oder FQDN ungültig")
        rep.set("keytab", "running")
        host = urlsplit(conn.url).hostname or ""
        checked = check(fqdn, host, conn.fqdn, keytab_mod.account_name(fqdn))
        if not checked.ok:
            raise StepFailed(
                "keytab",
                "; ".join(c.message for c in checked.checks if c.status == "error")
                + " Im AD wurde nichts geändert.",
            )
        text = provision_and_deliver(
            ControlPlaneClient(conn),
            fqdn,
            keytab_runner,
            drop_old=bool(payload.get("drop_old_key")),
            sleep=sleep,
            make=make_keytab,
        )
        rep.set("keytab", "ok", text)
        current = store.get(conn.name)
        if current is not None and not current.fqdn:
            # only the field this job owns, on the connection as it is now (not the copy
            # read at the start: the admin may have edited it meanwhile)
            store.set_fields(conn.name, fqdn=fqdn)
        rep.finish()
    except StepFailed as exc:
        rep.set("keytab", "failed", exc.detail)
        rep.finish("Keytab nicht erzeugt bzw. nicht vollständig übertragen")
    except Exception as exc:  # noqa: BLE001
        rep.set("keytab", "failed", f"{type(exc).__name__}: {getattr(exc, 'message', exc)}")
        rep.finish("Keytab nicht erzeugt bzw. nicht vollständig übertragen")

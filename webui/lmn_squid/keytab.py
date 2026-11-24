# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""D2: the keytab of a proxy host, made on this DC and sent over the pinned TLS connection.

One keytab per proxy host (ADR-008): a service account per host with the SPN HTTP/<fqdn>,
exported by the package's ``provision-keytab.sh`` (the checked logic: SPN conflict checks
incl. the host/ alias, idempotent SPN add, fresh export), called with an argument list,
never through a shell. The export lands in a private directory on /run (tmpfs), is read into
memory, sent with ``PUT /v1/secrets/<name>`` and deleted.

Exporting alone changes nothing in AD (same key, same KVNO). For an account that exists
already the button therefore **rotates** the key: ``samba-tool user setpassword
--random-password`` before the export raises the KVNO, so a keytab that leaked (an old VM disk,
a compromised host) can no longer get tickets. By default the new keytab also carries the
previous key, so the service tickets clients already hold stay valid until they expire (up to
10 h) instead of failing at once; ``drop_old`` leaves it out (after a compromise). Afterwards
every instance of the host is restarted one by one and counts only when it reports healthy.

An existing account is reused only if this plugin made it (its description is :data:`MARKER`)
and it is not privileged (adminCount, membership in an admin/operator group): otherwise its
long-term key would end up in a container on another machine.
"""

from __future__ import annotations

import base64
import hashlib
import re
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .client import LONG, ControlPlaneClient, instance_path
from .runtime import secure_dir

PROVISION_SCRIPT = "/usr/share/linuxmuster-squid-webui/provision-keytab.sh"
RUN_DIR = "/run/lmn_squid"  # same as runtime.RUN_DIR
DEFAULT_SECRET = "proxy.keytab"
SAM_MAX = 20  # sAMAccountName length limit of AD
MARKER = "linuxmuster-squid proxy service account"
# Built-in privileged groups of AD/Samba; besides these every group whose name ends in
# "admins" or "operators" (Domain Admins, DnsAdmins, global-admins, ...) counts as privileged.
PRIVILEGED_GROUPS = frozenset(
    {
        "administrators",
        "domain admins",
        "enterprise admins",
        "schema admins",
        "account operators",
        "server operators",
        "backup operators",
        "print operators",
        "group policy creator owners",
        "domain controllers",
        "enterprise domain controllers",
        "read-only domain controllers",
        "cert publishers",
    }
)
# msDS-SupportedEncryptionTypes: AES128 (0x08) + AES256 (0x10). Without it the KDC issues
# service tickets for a user account with RC4.
AES_ONLY = 0x18
AES_ENCTYPES = {17, 18}  # aes128-cts-hmac-sha1-96, aes256-cts-hmac-sha1-96
SAM_LDB = "/var/lib/samba/private/sam.ldb"
RESTART_TIMEOUT = 180.0  # per instance: squid start, kinit, first health check
POLL = 3.0

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class KeytabError(RuntimeError):
    """A keytab step failed; the message says why in words for the admin."""


def account_name(fqdn: str) -> str:
    """The service account of the proxy host ``fqdn``: ``squid-<short host name>``.

    Unique per host because the short host name is unique in the domain's DNS. AD limits
    sAMAccountName to 20 characters: a longer one keeps 9 characters of the host name plus 4
    hex digits of a hash of the FQDN, still unique and stable for the same host.
    """
    short = fqdn.split(".", 1)[0].lower()
    name = f"squid-{short}"
    if len(name) <= SAM_MAX:
        return name
    digest = hashlib.sha256(fqdn.lower().encode()).hexdigest()[:4]
    return f"squid-{short[:9]}-{digest}"


def run_cmd(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def parse_ldif(text: str) -> dict[str, list[str]]:
    """Attributes of one LDIF record (``samba-tool user show``): folded lines joined,
    ``attr:: <base64>`` decoded."""
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith(" ") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    attrs: dict[str, list[str]] = {}
    for line in lines:
        if ":" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition(":")
        if value.startswith(":"):
            try:
                value = base64.b64decode(value[1:].strip()).decode("utf-8", "replace")
            except ValueError:
                value = ""
        attrs.setdefault(key.strip().lower(), []).append(value.strip())
    return attrs


def _group_cn(dn: str) -> str:
    match = re.match(r"(?i)^cn=((?:\\.|[^,])+)", dn.strip())
    return match.group(1).replace("\\", "").lower() if match else ""


def refuse_reason(attrs: dict[str, list[str]]) -> str:
    """Why an existing account must not be reused ("" if it may)."""
    if MARKER not in attrs.get("description", []):
        return f"es trägt nicht die Beschreibung „{MARKER}“ (also nicht von diesem Plugin angelegt)"
    if any(v.strip() not in ("", "0") for v in attrs.get("admincount", [])):
        return "es ist geschützt (adminCount=1)"
    for dn in attrs.get("memberof", []):
        cn = _group_cn(dn)
        if cn in PRIVILEGED_GROUPS or cn.endswith("admins") or cn.endswith("operators"):
            return f"es ist Mitglied der privilegierten Gruppe „{cn}“"
    return ""


def account_attrs(account: str, run: Runner = run_cmd) -> dict[str, list[str]] | None:
    """The account's description, adminCount and groups; None if it does not exist."""
    res = run(
        [
            "samba-tool",
            "user",
            "show",
            account,
            "--attributes=description,adminCount,memberOf,userAccountControl,"
            "msDS-SupportedEncryptionTypes",
        ]
    )
    if res.returncode != 0:
        return None
    return parse_ldif(res.stdout)


UF_ACCOUNTDISABLE = 0x2


def is_disabled(attrs: dict[str, list[str]] | None) -> bool:
    """Whether the account (``account_attrs``) is disabled (userAccountControl bit 0x2)."""
    for value in (attrs or {}).get("useraccountcontrol", []):
        try:
            return bool(int(value) & UF_ACCOUNTDISABLE)
        except ValueError:
            return False
    return False


def ensure_account(account: str, run: Runner = run_cmd) -> str:
    """Create the service account if absent (random password nobody knows), no expiry.

    Returns "angelegt" or "vorhanden"; refuses an existing account that is not ours.
    """
    created = ""
    attrs = account_attrs(account, run)
    if attrs is None:
        res = run(
            [
                "samba-tool",
                "user",
                "create",
                account,
                "--random-password",
                f"--description={MARKER}",
            ]
        )
        if res.returncode != 0:
            raise KeytabError(f"samba-tool user create {account}: {res.stderr.strip()[-500:]}")
        created = "angelegt"
        attrs = account_attrs(account, run)
        set_aes_only(account, (attrs or {}).get("dn", [""])[0], run)
    else:
        reason = refuse_reason(attrs)
        if reason:
            raise KeytabError(
                f"Das Konto {account} gibt es schon, aber {reason}. Es wird nicht verwendet: "
                "seinen Schlüssel bekäme der Proxy. Konto umbenennen oder löschen, oder die "
                "Keytab von Hand erzeugen (docs/install.md, Abschnitt 3)."
            )
    # A password that expires would kill SSO later (KDC_ERR_KEY_EXP), keytab-and-dns.md.
    res = run(["samba-tool", "user", "setexpiry", account, "--noexpiry"])
    if res.returncode != 0:
        raise KeytabError(f"samba-tool user setexpiry {account}: {res.stderr.strip()[-500:]}")
    return created or "vorhanden"


def set_aes_only(account: str, dn: str, run: Runner = run_cmd, run_dir: str | None = None) -> None:
    """msDS-SupportedEncryptionTypes = AES only on the account (ldbmodify on sam.ldb).

    For an existing account provision-keytab.sh does the same before its new password, so
    the new keys and the tickets are AES.
    """
    if not dn:
        raise KeytabError(f"{account}: DN nicht gefunden, Verschlüsselungstypen nicht gesetzt")
    work = tempfile.mkdtemp(prefix="enctypes-", dir=secure_dir(run_dir or RUN_DIR))
    ldif = Path(work) / "enctypes.ldif"
    try:
        ldif.write_text(
            f"dn: {dn}\nchangetype: modify\nreplace: msDS-SupportedEncryptionTypes\n"
            f"msDS-SupportedEncryptionTypes: {AES_ONLY}\n",
            encoding="utf-8",
        )
        res = run(["ldbmodify", "-H", SAM_LDB, str(ldif)])
        if res.returncode != 0:
            raise KeytabError(
                f"ldbmodify msDS-SupportedEncryptionTypes {account}: "
                f"{(res.stderr or res.stdout).strip()[-500:]}"
            )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def keytab_enctypes(data: bytes) -> set[int]:
    """Encryption types in a keytab (MIT format 0x0502), for the AES check after export."""
    if len(data) < 2 or data[:2] != b"\x05\x02":
        raise KeytabError("Keytab hat kein bekanntes Format")
    found: set[int] = set()
    pos = 2
    while pos + 4 <= len(data):
        (size,) = struct.unpack(">i", data[pos : pos + 4])
        pos += 4
        if size <= 0:  # a hole left by a deleted entry
            pos += -size
            continue
        entry = data[pos : pos + size]
        pos += size
        (components,) = struct.unpack(">H", entry[:2])
        off = 2
        for _ in range(components + 1):  # realm, then the name components
            (length,) = struct.unpack(">H", entry[off : off + 2])
            off += 2 + length
        off += 4 + 4 + 1  # name type, timestamp, 8-bit kvno
        (enctype,) = struct.unpack(">H", entry[off : off + 2])
        found.add(enctype)
    return found


def disable_account(account: str, run: Runner = run_cmd) -> str:
    """Disable the service account of a removed connection, only if this plugin made it."""
    attrs = account_attrs(account, run)
    if attrs is None:
        return f"Dienstkonto {account} gibt es nicht (nichts zu tun)"
    reason = refuse_reason(attrs)
    if reason:
        raise KeytabError(f"Dienstkonto {account} nicht deaktiviert: {reason}")
    res = run(["samba-tool", "user", "disable", account])
    if res.returncode != 0:
        raise KeytabError(f"samba-tool user disable {account}: {res.stderr.strip()[-500:]}")
    return f"Dienstkonto {account} deaktiviert (SPN und Konto bleiben, löschen von Hand)"


ROTATE_MODES = {"": [], "keep": ["--rotate-keep-previous"], "drop": ["--rotate"]}


def export(
    fqdn: str,
    account: str,
    run: Runner = run_cmd,
    run_dir: str | None = None,
    rotate: str = "",
) -> tuple[bytes, str]:
    """Export the keytab with provision-keytab.sh into tmpfs; return (bytes, script output).

    ``rotate``: "" (export the current key), "keep" (new key, previous one kept in the keytab)
    or "drop" (new key only). The file never stays on disk: it is read and the private
    directory removed at once.
    """
    work = tempfile.mkdtemp(prefix="keytab-", dir=secure_dir(run_dir or RUN_DIR))
    out = Path(work) / DEFAULT_SECRET
    try:
        res = run(["/bin/bash", PROVISION_SCRIPT, fqdn, account, str(out), *ROTATE_MODES[rotate]])
        log = (res.stdout + res.stderr).strip()
        if res.returncode != 0:
            raise KeytabError(f"provision-keytab.sh: {log[-1500:]}")
        data = out.read_bytes()
        if not data:
            raise KeytabError("provision-keytab.sh hat eine leere Keytab geschrieben")
        if not AES_ENCTYPES <= keytab_enctypes(data):
            raise KeytabError(
                "Die exportierte Keytab enthält keine AES-Schlüssel (aes256/aes128); "
                "das Konto darf nur AES. Passwort neu setzen (Keytab-Knopf mit „sofort ungültig“)."
            )
        return data, log
    finally:
        shutil.rmtree(work, ignore_errors=True)


def secret_names(instances: list[dict[str, Any]]) -> list[str]:
    """Every keytab name the instances of the host use, else the default one."""
    names = sorted({str(i.get("keytab_secret")) for i in instances if i.get("keytab_secret")})
    return names or [DEFAULT_SECRET]


def deliver(client: ControlPlaneClient, data: bytes, names: list[str]) -> None:
    for name in names:
        client.request("PUT", f"/v1/secrets/{name}", raw=data)


def wait_healthy(
    client: ControlPlaneClient,
    name: str,
    timeout: float = RESTART_TIMEOUT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """ "" once the instance runs and is healthy (or has no health check); else why not."""
    deadline = clock() + timeout
    last = "kein Status"
    while True:
        state = client.request("GET", instance_path(name, "status")) or {}
        health = state.get("health")
        if state.get("running") and health in ("healthy", None):
            return ""
        last = f"läuft: {'ja' if state.get('running') else 'nein'}, Health: {health or '–'}"
        if health == "unhealthy" or clock() >= deadline:
            return f"nach {timeout:.0f}s nicht gesund ({last})"
        sleep(POLL)


def restart_instances(
    client: ControlPlaneClient,
    instances: list[dict[str, Any]],
    timeout: float = RESTART_TIMEOUT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Restart (or create) the instances one after another, each health-gated, so they read
    the new keytab; return one line per instance that did not come back healthy."""
    failed = []
    for inst in instances:
        name = str(inst.get("name"))
        try:
            client.request("POST", instance_path(name, "restart"), timeouts=LONG)
            why = wait_healthy(client, name, timeout, sleep, clock)
        except Exception as exc:  # noqa: BLE001 - reported per instance, the others go on
            why = str(getattr(exc, "message", exc))
        if why:
            failed.append(f"{name}: {why}")
    return failed

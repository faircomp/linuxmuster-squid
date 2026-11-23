# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""D2: the keytab of a proxy host, made on this DC and sent over the pinned TLS connection.

One keytab per proxy host (ADR-008): a service account per host with the SPN HTTP/<fqdn>,
exported by the package's ``provision-keytab.sh`` (the checked logic: SPN conflict checks
incl. the host/ alias, idempotent SPN add, fresh export), called with an argument list,
never through a shell. The export lands in a private directory on /run (tmpfs), is read into
memory, sent with ``PUT /v1/secrets/<name>`` and deleted. A new export changes the key version
(KVNO), so every instance of the host is restarted afterwards.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from .client import LONG, ControlPlaneClient, instance_path

PROVISION_SCRIPT = "/usr/share/linuxmuster-squid-webui/provision-keytab.sh"
RUN_DIR = "/run/lmn_squid"
DEFAULT_SECRET = "proxy.keytab"
SAM_MAX = 20  # sAMAccountName length limit of AD

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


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


def ensure_account(account: str, run: Runner = run_cmd) -> str:
    """Create the service account if absent (random password nobody knows), no expiry."""
    created = ""
    if run(["samba-tool", "user", "show", account]).returncode != 0:
        res = run(
            [
                "samba-tool",
                "user",
                "create",
                account,
                "--random-password",
                "--description=linuxmuster-squid proxy service account",
            ]
        )
        if res.returncode != 0:
            raise RuntimeError(f"samba-tool user create {account}: {res.stderr.strip()[-500:]}")
        created = "angelegt"
    # A password that expires would kill SSO later (KDC_ERR_KEY_EXP), keytab-and-dns.md.
    res = run(["samba-tool", "user", "setexpiry", account, "--noexpiry"])
    if res.returncode != 0:
        raise RuntimeError(f"samba-tool user setexpiry {account}: {res.stderr.strip()[-500:]}")
    return created or "vorhanden"


def export(
    fqdn: str, account: str, run: Runner = run_cmd, run_dir: str | None = None
) -> tuple[bytes, str]:
    """Export the keytab with provision-keytab.sh into tmpfs; return (bytes, script output).

    The file never stays on disk: it is read and the private directory removed at once.
    """
    run_dir = run_dir or RUN_DIR
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="keytab-", dir=run_dir)
    out = Path(work) / DEFAULT_SECRET
    try:
        res = run(["/bin/bash", PROVISION_SCRIPT, fqdn, account, str(out)])
        log = (res.stdout + res.stderr).strip()
        if res.returncode != 0:
            raise RuntimeError(f"provision-keytab.sh: {log[-1500:]}")
        data = out.read_bytes()
        if not data:
            raise RuntimeError("provision-keytab.sh hat eine leere Keytab geschrieben")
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


def restart_instances(client: ControlPlaneClient, instances: list[dict[str, Any]]) -> list[str]:
    """Start (create) or restart every instance so it reads the new keytab; return failures."""
    failed = []
    for inst in instances:
        name = str(inst.get("name"))
        try:
            client.request("POST", instance_path(name, "restart"), timeouts=LONG)
        except Exception as exc:  # noqa: BLE001 - reported per instance, the others go on
            failed.append(f"{name}: {getattr(exc, 'message', exc)}")
    return failed

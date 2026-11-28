# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""D0: checks on the DC before anything happens on a new proxy host (read-only).

devices.csv is never written: the plugin only checks that the proxy is in it correctly
(Kevin, 2026-11-23). Every failed check names the fix. Messages are German on purpose (the
admins of linuxmuster.net; the WebUI cannot translate texts with parameters).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from . import sitefacts as site_mod

SAM_LDB = "/var/lib/samba/private/sam.ldb"
FQDN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)


@dataclass
class Check:
    id: str
    status: str  # "ok", "error", "hint"
    message: str


@dataclass
class Result:
    checks: list[Check] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not any(c.status == "error" for c in self.checks)

    def add(self, cid: str, status: str, message: str) -> None:
        self.checks.append(Check(cid, status, message))

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [asdict(c) for c in self.checks], "facts": self.facts}


def ldbsearch(
    filter_: str, attrs: Iterable[str], sam_ldb: str = SAM_LDB
) -> list[dict[str, list[str]]]:
    """Records of ``ldbsearch -H sam.ldb <filter> <attrs>`` (argument list, no shell)."""
    out = subprocess.run(
        ["ldbsearch", "-H", sam_ldb, filter_, *attrs],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout
    records: list[dict[str, list[str]]] = []
    current: dict[str, list[str]] = {}
    for line in out.splitlines():
        if not line.strip() or line.startswith("#"):
            if current:
                records.append(current)
                current = {}
            continue
        if ": " in line and not line.startswith(" "):
            key, value = line.split(": ", 1)
            current.setdefault(key, []).append(value.strip())
    if current:
        records.append(current)
    return [r for r in records if "dn" in r]


class Environment:
    """Everything the checks read from the system; tests replace it."""

    def site(self) -> site_mod.Site:
        return site_mod.read_site()

    def devices_text(self, school: str) -> str:
        return site_mod.devices_csv(school).read_text(encoding="utf-8", errors="replace")

    def roles(self) -> dict[str, bool]:
        return site_mod.computer_account_roles()

    def resolve_a(self, fqdn: str) -> list[str]:
        try:
            return socket.gethostbyname_ex(fqdn)[2]
        except OSError:
            return []

    def resolve_ptr(self, ip: str) -> list[str]:
        try:
            name, aliases, _ = socket.gethostbyaddr(ip)
        except OSError:
            return []
        return [n.rstrip(".").lower() for n in [name, *aliases]]

    def accounts_with(self, filter_: str) -> list[str]:
        return [
            v for r in ldbsearch(filter_, ["sAMAccountName"]) for v in r.get("sAMAccountName", [])
        ]

    def local_ips(self) -> list[str]:
        try:
            out = subprocess.run(
                ["ip", "-o", "addr", "show"], capture_output=True, text=True, timeout=10
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        return [m.group(1) for m in re.finditer(r"\binet6? ([0-9a-fA-F.:]+)/", out)]


def parse_devices(text: str) -> list[dict[str, str]]:
    """Rows of a devices.csv: room;hostname;group;mac;ip;...;role (9th column)."""
    rows = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cols = [c.strip() for c in line.split(";")]
        cols += [""] * (9 - len(cols))
        rows.append(
            {
                "line": str(number),
                "room": cols[0],
                "hostname": cols[1],
                "ip": cols[4],
                "role": cols[8],
            }
        )
    return rows


def run(
    school: str,
    fqdn: str,
    ip: str,
    account: str,
    known_hosts: Iterable[str] = (),
    env: Environment | None = None,
    same_name: tuple[str, str, str] | None = None,
) -> Result:
    """All D0 checks; stops early only where the next checks would make no sense."""
    env = env or Environment()
    res = Result()
    fqdn = (fqdn or "").strip().lower().rstrip(".")
    ip = (ip or "").strip()

    # -- input ------------------------------------------------------------------------------
    if not site_mod.SCHOOL_RE.match(school or ""):
        res.add("input", "error", "Ungültiger Schulname.")
        return res
    if not FQDN_RE.match(fqdn):
        res.add("input", "error", f"„{fqdn}“ ist kein vollständiger Hostname (FQDN).")
        return res
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        res.add("input", "error", f"„{ip}“ ist keine IP-Adresse.")
        return res
    if addr.version != 4 or addr.is_loopback or addr.is_unspecified or addr.is_multicast:
        res.add(
            "input", "error", f"{ip}: bitte die IPv4-Adresse des Proxy-Hosts im Schulnetz angeben."
        )
        return res
    short = fqdn.split(".", 1)[0]

    # -- this server ----------------------------------------------------------------------------
    try:
        site = env.site()
    except site_mod.SiteError as exc:
        res.add("site", "error", f"Serverdaten fehlen: {exc}")
        return res
    res.facts.update(
        {"realm": site.realm, "domain": site.domain, "serverip": site.serverip, "short": short}
    )
    if not fqdn.endswith("." + site.domain):
        res.add(
            "domain",
            "error",
            f"{fqdn} liegt nicht in der Domäne {site.domain}. Fix: FQDN <name>.{site.domain} verwenden.",
        )
        return res
    res.add("domain", "ok", f"{fqdn} liegt in der Domäne {site.domain}.")

    if ip == site.serverip or ip in env.local_ips() or short == site.servername:
        res.add(
            "not_dc",
            "error",
            f"{fqdn} / {ip} ist dieser Server selbst. Der Proxy braucht eine eigene VM (install.md, Abschnitt 1).",
        )
        return res
    res.add("not_dc", "ok", "Ziel ist nicht der Schulserver.")

    taken = [h for h in known_hosts if h.lower() in (ip, fqdn)]
    # same_name: (name, address of its URL, fqdn) of an existing connection with the name the
    # setup is to create: the same host = set up again (allowed), another host = refused.
    renew = same_name is not None and (
        same_name[1].lower() == ip or (bool(same_name[2]) and same_name[2].lower() == fqdn)
    )
    if same_name is not None and not renew:
        res.add(
            "connection",
            "error",
            f"Die Verbindung „{same_name[0]}“ gibt es schon für {same_name[1]}. "
            "Fix: einen anderen Namen wählen.",
        )
    elif renew and not taken:
        assert same_name is not None
        res.add(
            "connection",
            "ok",
            f"Verbindung „{same_name[0]}“ zu diesem Host besteht schon: das Setup richtet den "
            "Host erneut ein und aktualisiert sie.",
        )
    elif taken:
        res.add(
            "connection",
            "error",
            f"{ip} / {fqdn} ist schon als Verbindung eingetragen. Fix: diese Verbindung benutzen oder zuerst entfernen.",
        )
    else:
        res.add("connection", "ok", "Noch keine Verbindung zu diesem Host.")

    # -- devices.csv (read only) ----------------------------------------------------------------
    path = site_mod.devices_csv(school)
    fix_line = f"server;{short};nopxe;<MAC>;{ip};;;;iponly;;0"
    try:
        rows = parse_devices(env.devices_text(school))
    except OSError as exc:
        res.add("devices", "error", f"{path} nicht lesbar ({exc.strerror}).")
        return res
    # sophomorix names devices of other schools with the school prefix in some setups; both
    # spellings are accepted (not verified for multischool, see the report).
    names = {short, short.removeprefix(f"{school}-")}
    matches = [r for r in rows if r["hostname"].lower() in names or r["ip"] == ip]
    if not matches:
        res.add(
            "devices",
            "error",
            f"Kein Eintrag für {short} / {ip} in {path}. Fix: Zeile „{fix_line}“ anlegen "
            "(Rolle iponly, 9. Spalte), dann linuxmuster-import-devices ausführen.",
        )
        return res
    if len(matches) > 1:
        lines = ", ".join(r["line"] for r in matches)
        res.add(
            "devices",
            "error",
            f"Mehrere Einträge für {short} / {ip} in {path} (Zeilen {lines}). Fix: genau eine Zeile behalten.",
        )
        return res
    row = matches[0]
    if row["hostname"].lower() not in names or row["ip"] != ip:
        res.add(
            "devices",
            "error",
            f"{path} Zeile {row['line']}: Hostname „{row['hostname']}“ und IP „{row['ip']}“ passen nicht zu "
            f"{short} / {ip}. Fix: Zeile korrigieren, dann linuxmuster-import-devices ausführen.",
        )
        return res
    res.add(
        "devices",
        "ok",
        f"{path} Zeile {row['line']}: {row['hostname']} {row['ip']}, Rolle {row['role']}.",
    )

    try:
        roles = env.roles()
    except site_mod.SiteError as exc:
        res.add("role", "error", str(exc))
        return res
    if row["role"] not in roles:
        res.add(
            "role",
            "error",
            f"Rolle „{row['role']}“ ist in sophomorix.ini unbekannt. Fix: Rolle iponly eintragen, dann "
            "linuxmuster-import-devices ausführen.",
        )
    elif roles[row["role"]]:
        res.add(
            "role",
            "error",
            f"Rolle „{row['role']}“ bekommt ein Computerkonto (COMPUTER_ACCOUNT = TRUE); dessen host/-SPN "
            "übernimmt die Kerberos-Anmeldung des Proxys. Fix: Rolle auf iponly ändern (9. Spalte), dann "
            "linuxmuster-import-devices ausführen.",
        )
    else:
        res.add("role", "ok", f"Rolle „{row['role']}“ bekommt kein Computerkonto.")

    # -- what linuxmuster-import-devices made of it ------------------------------------------
    import_fix = "Fix: linuxmuster-import-devices ausführen."
    if ip in env.resolve_a(fqdn):
        res.add("dns_a", "ok", f"{fqdn} löst auf {ip} auf.")
    else:
        res.add("dns_a", "error", f"Kein A-Eintrag {fqdn} → {ip}. {import_fix}")
    if fqdn in env.resolve_ptr(ip):
        res.add("dns_ptr", "ok", f"{ip} löst rückwärts auf {fqdn} auf.")
    else:
        res.add("dns_ptr", "error", f"Kein PTR-Eintrag {ip} → {fqdn}. {import_fix}")

    if not _ad_checks(res, fqdn, short, account, env):
        return res

    res.add(
        "client_net",
        "hint",
        f"Nicht automatisch prüfbar: {ip} darf in keinem Client-Netz liegen, aus dem Clients den Proxy "
        "benutzen sollen, wenn diese Netze per Firewall direkt ins Internet gesperrt sind.",
    )
    return res


def _ad_checks(res: Result, fqdn: str, short: str, account: str, env: Environment) -> bool:
    """No computer account named like the proxy, no foreign HTTP/ or host/ SPN; False if AD
    cannot be read."""
    try:
        computers = env.accounts_with(f"(sAMAccountName={short}$)")
        conflicts: list[str] = []
        for spn in (f"HTTP/{fqdn}", f"host/{fqdn}", f"host/{short}"):
            for owner in env.accounts_with(f"(servicePrincipalName={spn})"):
                if owner.rstrip("$").lower() != account.lower():
                    conflicts.append(f"{spn} auf {owner}")
    except (OSError, subprocess.SubprocessError) as exc:
        res.add("ad", "error", f"ldbsearch auf {SAM_LDB} fehlgeschlagen: {exc}")
        return False
    if computers:
        res.add(
            "computer_account",
            "error",
            f"Computerkonto {computers[0]} vorhanden. Fix: Rolle in devices.csv auf iponly, dann "
            "linuxmuster-import-devices ausführen (sophomorix entfernt das Konto).",
        )
    else:
        res.add("computer_account", "ok", f"Kein Computerkonto {short}$.")
    if conflicts:
        res.add(
            "spn",
            "error",
            "SPN-Konflikt: "
            + ", ".join(conflicts)
            + ". host/ gilt als Alias von HTTP/; dieses Konto "
            "bekäme die Tickets des Proxys. Fix: SPN dort entfernen (samba-tool spn delete …) bzw. "
            "Computerkonto über Rolle iponly entfernen.",
        )
    else:
        res.add("spn", "ok", f"Kein fremdes Konto mit HTTP/{fqdn} oder host/{fqdn}.")
    return True


def keytab_target(
    fqdn: str,
    conn_host: str,
    conn_fqdn: str,
    account: str,
    env: Environment | None = None,
) -> Result:
    """Checks before the keytab button touches AD: the FQDN belongs to the proxy of this
    connection and gets an account by the same rules as a setup (domain, A/PTR, no computer
    account, no SPN conflict). ``conn_host`` is the host of the connection's URL."""
    env = env or Environment()
    res = Result()
    fqdn = (fqdn or "").strip().lower().rstrip(".")
    if not FQDN_RE.match(fqdn):
        res.add("input", "error", f"„{fqdn}“ ist kein vollständiger Hostname (FQDN).")
        return res
    short = fqdn.split(".", 1)[0]
    if conn_fqdn and conn_fqdn.lower() != fqdn:
        res.add(
            "connection",
            "error",
            f"Diese Verbindung gehört zum Proxy {conn_fqdn}, nicht zu {fqdn}. Fix: den Keytab-Knopf "
            f"an der Verbindung von {fqdn} benutzen.",
        )
        return res
    try:
        site = env.site()
    except site_mod.SiteError as exc:
        res.add("site", "error", f"Serverdaten fehlen: {exc}")
        return res
    if not fqdn.endswith("." + site.domain):
        res.add(
            "domain",
            "error",
            f"{fqdn} liegt nicht in der Domäne {site.domain}. Fix: FQDN <name>.{site.domain} verwenden.",
        )
        return res
    try:
        ipaddress.ip_address(conn_host)
        conn_ips = [conn_host]
    except ValueError:
        conn_ips = env.resolve_a(conn_host)
    ips = env.resolve_a(fqdn)
    matching = [ip for ip in ips if ip in conn_ips]
    if not matching:
        res.add(
            "dns_a",
            "error",
            f"{fqdn} löst auf {', '.join(ips) or 'nichts'} auf, die Verbindung zeigt auf {conn_host}"
            f"{' (' + ', '.join(conn_ips) + ')' if conn_ips and conn_ips != [conn_host] else ''}: "
            "das ist nicht der Proxy dieser Verbindung. Fix: richtige Verbindung bzw. richtigen "
            "FQDN wählen, oder linuxmuster-import-devices ausführen.",
        )
        return res
    res.add("dns_a", "ok", f"{fqdn} löst auf {matching[0]} auf, die Adresse dieser Verbindung.")
    if fqdn in env.resolve_ptr(matching[0]):
        res.add("dns_ptr", "ok", f"{matching[0]} löst rückwärts auf {fqdn} auf.")
    else:
        res.add(
            "dns_ptr",
            "error",
            f"Kein PTR-Eintrag {matching[0]} → {fqdn}. Fix: linuxmuster-import-devices ausführen.",
        )
    _ad_checks(res, fqdn, short, account, env)
    return res

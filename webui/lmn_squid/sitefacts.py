# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Facts about this linuxmuster.net server (the school server is the Samba AD DC).

Read from the files linuxmuster-base7 and sophomorix maintain, never guessed:
``/var/lib/linuxmuster/setup.ini`` (serverip, domainname, realm, servername) and the school
directories under ``/etc/linuxmuster/sophomorix``.
"""

from __future__ import annotations

import configparser
import os
import re
from dataclasses import dataclass
from pathlib import Path

SETUP_INI = "/var/lib/linuxmuster/setup.ini"
SOPHOMORIX_CONF = "/etc/linuxmuster/sophomorix"
SOPHOMORIX_INI = "/usr/share/sophomorix/devel/sophomorix.ini"
DEFAULT_SCHOOL = "default-school"
SCHOOL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")


class SiteError(Exception):
    """A fact of this server cannot be read; the message says which file and why."""


@dataclass
class Site:
    serverip: str
    domain: str
    realm: str
    servername: str

    @property
    def server_fqdn(self) -> str:
        return f"{self.servername}.{self.domain}"


def read_site(path: str = SETUP_INI) -> Site:
    ini = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8") as fh:
            ini.read_file(fh)
        sec = ini["setup"]
        return Site(
            serverip=sec["serverip"].strip(),
            domain=sec["domainname"].strip().lower(),
            realm=sec.get("realm", sec["domainname"]).strip().upper(),
            servername=sec["servername"].strip().lower(),
        )
    except (OSError, KeyError, configparser.Error) as exc:
        raise SiteError(f"{path} nicht lesbar oder unvollständig: {exc}") from None


def schools(conf_dir: str = SOPHOMORIX_CONF) -> list[str]:
    """The schools sophomorix knows: one directory each, default-school first."""
    try:
        names = sorted(
            p.name for p in Path(conf_dir).iterdir() if p.is_dir() and SCHOOL_RE.match(p.name)
        )
    except OSError:
        return [DEFAULT_SCHOOL]
    return sorted(names, key=lambda s: (s != DEFAULT_SCHOOL, s))


def devices_csv(school: str, conf_dir: str = SOPHOMORIX_CONF) -> Path:
    """The devices file of ``school``, named as sophomorix names it (SophomorixBase.pm).

    default-school: ``devices.csv``; any other school: ``<school>.devices.csv`` in its own
    directory (the same path the WebUI's own devices page edits).
    """
    if school == DEFAULT_SCHOOL:
        return Path(conf_dir) / DEFAULT_SCHOOL / "devices.csv"
    return Path(conf_dir) / school / f"{school}.devices.csv"


def computer_account_roles(path: str = SOPHOMORIX_INI) -> dict[str, bool]:
    """Role -> whether sophomorix gives a device of that role a computer account.

    From the ``[computerrole.<role>]`` sections, key ``COMPUTER_ACCOUNT`` (TRUE/FALSE).
    """
    roles: dict[str, bool] = {}
    section = None
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SiteError(f"{path} nicht lesbar: {exc.strerror}") from None
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        match = re.match(r"^\[computerrole\.([^\]]+)\]$", line)
        if match:
            section = match.group(1).strip()
            continue
        if line.startswith("["):
            section = None
            continue
        if section and "=" in line:
            key, value = (part.strip() for part in line.split("=", 1))
            if key.upper() == "COMPUTER_ACCOUNT":
                roles[section] = value.upper() == "TRUE"
    return roles


def local_timezone() -> str:
    """The zone of this server (the DC), e.g. ``Europe/Berlin``; '' when unknown."""
    try:
        name = open("/etc/timezone", encoding="utf-8").read().strip()
        if name:
            return name
    except OSError:
        pass
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""

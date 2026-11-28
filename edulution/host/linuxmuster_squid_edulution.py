#!/usr/bin/python3
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""linuxmuster-squid-edulution: the edulution plugin of linuxmuster-squid on the edulution host.

  up          write the compose project and the Traefik route, start the container
  down        stop and remove the container and the Traefik route (--purge: also its data)
  register    create or update the two app tiles in edulution (global admin login)
  unregister  delete the two app tiles (global admin login)
  doctor      check edulution version, Traefik files, container, network, route, tiles
              (exit 1: a problem, 2: only warnings such as an untested version, 0: all fine)
  status      the configuration this command uses

Relies only on what docs/ANLEITUNG §8 of the edulution plugin work names as stable: the
middleware ``edulution-keycloak-auth`` (``# version: v1.0``), the headers X-Auth-User/-Groups,
the cookie ``authToken`` and single ``/edu-api`` endpoints (auth, appconfig, groups,
health/version). Standard library only (runs as root, before and without the container).
"""

from __future__ import annotations

import argparse
import base64
import getpass
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SHARE = Path(os.environ.get("LMNSQUID_EDU_SHARE", "/usr/share/linuxmuster-squid-edulution"))
CONF = Path(os.environ.get("LMNSQUID_EDU_CONF", "/etc/linuxmuster-squid-edulution/plugin.conf"))
STATE = Path(os.environ.get("LMNSQUID_EDU_STATE", "/var/lib/linuxmuster-squid-edulution"))
PROJECT = "edulution-plugin-lmn-squid"
CONTAINER = "edulution-plugin-lmn-squid"
VOLUME = "edulution-plugin-lmn-squid-data"
NETWORK = "edulution-ui_default"
ROUTE = "/plugin/lmn-squid"
TRAEFIK_FILE = "plugin-lmn-squid.yml"  # differs from every app name (edulution deletes <app>.yml)
MIDDLEWARE_FILE = "edulution-keycloak-auth.yml"
MIDDLEWARE_VERSION = "# version: v1.0"
DEFAULTS = {
    "EDULUTION_DIR": "/srv/docker/edulution-ui",
    "PROJECT_DIR": f"/srv/docker/{PROJECT}",
    "IMAGE": "",
    "BASE_DOMAIN": "",
    "HOST_IP": "",
}
# (app name, German, English, French, path, role groups that see the tile, icon file, position)
APPS = (
    (
        "squidproxy",
        "Squid-Proxy",
        "Squid proxy",
        "Proxy Squid",
        "manage",
        ("role-globaladministrator",),
        "squidproxy.svg",
        30,
    ),
    (
        "internetnutzung",
        "Internetnutzung",
        "Internet use",
        "Utilisation d'Internet",
        "activity",
        ("role-globaladministrator", "role-schooladministrator", "role-teacher"),
        "internetnutzung.svg",
        31,
    ),
)


class Fail(Exception):
    pass


# ---------------------------------------------------------------------- configuration
def package_version() -> str:
    try:
        out = subprocess.run(
            ["dpkg-query", "-W", "-f=${Version}", "linuxmuster-squid-edulution"],
            capture_output=True,
            text=True,
            check=False,
        )
        return out.stdout.strip()
    except OSError:
        return ""


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        m = re.match(r"^\s*([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if m:
            values[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return values


def load_conf() -> dict[str, str]:
    conf = dict(DEFAULTS)
    conf.update({k: v for k, v in read_env(CONF).items() if k in DEFAULTS and v})
    # IMAGE is stored only when an administrator chose one (--image); otherwise it follows
    # the package version, so an upgrade of the package moves the container to its image
    conf["IMAGE_PINNED"] = conf["IMAGE"]
    if not conf["IMAGE"]:
        conf["IMAGE"] = f"linuxmuster-squid-edulution:{package_version() or 'latest'}"
    if not conf["BASE_DOMAIN"]:
        # convenience only: the installer's file names the domain; --url / plugin.conf win
        conf["BASE_DOMAIN"] = read_env(Path(conf["EDULUTION_DIR"]) / "edulution.env").get(
            "EDULUTION_BASE_DOMAIN", ""
        )
    return conf


def save_conf(conf: dict[str, str]) -> None:
    CONF.parent.mkdir(parents=True, exist_ok=True)
    keep = {k: v for k, v in conf.items() if k in DEFAULTS and v}
    if not conf.get("IMAGE_PINNED"):
        keep.pop("IMAGE", None)
    text = "".join(f"{k}={v}\n" for k, v in keep.items())
    atomic_write(CONF, "# written by linuxmuster-squid-edulution\n" + text, 0o644)


def atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


PROJECT_RE = re.compile(r"^/(?:srv/docker|opt)/" + re.escape(PROJECT) + "$")


def project_dir(conf: dict[str, str]) -> Path:
    """PROJECT_DIR, refused unless it is exactly /srv/docker/edulution-plugin-lmn-squid or
    /opt/edulution-plugin-lmn-squid, without a symlink (cold check G2 and its recheck: purge
    deletes it, and another plugin's edulution-plugin-* directory is not ours)."""
    value = conf["PROJECT_DIR"]
    if not PROJECT_RE.match(value) or os.path.realpath(value) != value:
        raise Fail(
            f"PROJECT_DIR {value!r} abgelehnt: erwartet /srv/docker/{PROJECT} "
            f"oder /opt/{PROJECT}, ohne symbolische Links"
        )
    return Path(value)


def traefik_dir(conf: dict[str, str]) -> Path:
    return Path(conf["EDULUTION_DIR"]) / "data" / "traefik" / "config"


# ---------------------------------------------------------------------- docker
def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        res = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise Fail("docker nicht gefunden") from None
    if check and res.returncode != 0:
        raise Fail(f"docker {' '.join(args[:3])}: {(res.stderr or res.stdout).strip()[-400:]}")
    return res


def compose(conf: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return docker("compose", "-p", PROJECT, "--project-directory", conf["PROJECT_DIR"], *args)


def image_present(image: str) -> bool:
    return docker("image", "inspect", image, check=False).returncode == 0


def cmd_up(args: argparse.Namespace) -> int:
    conf = load_conf()
    for key in ("image", "edulution_dir", "host_ip", "base_domain"):
        value = getattr(args, key, None)
        if value:
            conf[key.upper()] = value
    if args.image:
        conf["IMAGE_PINNED"] = args.image
    edudir = Path(conf["EDULUTION_DIR"])
    if not (edudir / "docker-compose.yml").is_file():
        raise Fail(f"{edudir}: keine edulution-Installation (--edulution-dir)")
    if not (traefik_dir(conf) / MIDDLEWARE_FILE).is_file():
        raise Fail(f"{traefik_dir(conf) / MIDDLEWARE_FILE} fehlt: edulution 2.3 oder neuer nötig")
    if docker("network", "inspect", NETWORK, check=False).returncode != 0:
        raise Fail(f"Docker-Netz {NETWORK} fehlt: läuft edulution?")
    if not conf["HOST_IP"]:
        conf["HOST_IP"] = guess_host_ip()
    save_conf(conf)
    if not image_present(conf["IMAGE"]):
        # nothing changed: a running container keeps its image until the new one is loaded
        print(
            f"Image {conf['IMAGE']} ist nicht geladen (docker load -i <tarball>, dann "
            "linuxmuster-squid-edulution up); am laufenden Plugin wurde nichts geändert.",
            file=sys.stderr,
        )
        return 2
    project = project_dir(conf)
    project.mkdir(mode=0o755, parents=True, exist_ok=True)
    shutil.copy2(SHARE / "docker-compose.yml", project / "docker-compose.yml")
    atomic_write(
        project / ".env",
        f"LMNSQUID_EDU_IMAGE={conf['IMAGE']}\nLMNSQUID_EDU_HOST_IP={conf['HOST_IP']}\n",
        0o644,
    )
    compose(conf, "up", "-d", "--remove-orphans")
    # the route only after the container is there (Traefik reloads the file at once)
    src = (SHARE / "traefik" / TRAEFIK_FILE).read_text(encoding="utf-8")
    atomic_write(traefik_dir(conf) / TRAEFIK_FILE, src, 0o644)
    print(f"Container {CONTAINER} läuft ({conf['IMAGE']}), Route {ROUTE}/ angelegt.")
    return 0


def guess_host_ip() -> str:
    """The address the proxies see: the source address towards the default route."""
    out = subprocess.run(
        ["ip", "-4", "route", "get", "1.1.1.1"], capture_output=True, text=True, check=False
    ).stdout
    m = re.search(r"\bsrc (\d+\.\d+\.\d+\.\d+)", out)
    return m.group(1) if m else ""


def cmd_down(args: argparse.Namespace) -> int:
    conf = load_conf()
    project = project_dir(conf)  # refuse before anything is removed (recheck, G2 rest)
    route = traefik_dir(conf) / TRAEFIK_FILE
    if route.exists():
        route.unlink()
    if (project / "docker-compose.yml").is_file():
        down = ["down", "--remove-orphans"] + (["--volumes"] if args.purge else [])
        compose(conf, *down)
    else:
        docker("rm", "-f", CONTAINER, check=False)
    if args.purge:
        docker("volume", "rm", VOLUME, check=False)
        shutil.rmtree(project, ignore_errors=True)
    print("Container und Route entfernt" + (", Daten gelöscht" if args.purge else ""))
    return 0


# ---------------------------------------------------------------------- edu-api
class Edu:
    """edu-api through Traefik. Without ``--url`` on this host's loopback, where the
    certificate is not checked (the connection never leaves the machine). With ``--url`` the
    certificate is verified against the system CAs or ``--cafile`` (cold check G3);
    ``--insecure`` turns that off explicitly."""

    def __init__(
        self, base_domain: str, url: str = "", cafile: str = "", insecure: bool = False
    ) -> None:
        self.host = base_domain
        target = url or "https://127.0.0.1"
        m = re.match(r"^https://([^/:]+)(?::(\d+))?/?$", target)
        if not m:
            raise Fail("--url https://<host> erwartet")
        self.addr, self.port = m.group(1), int(m.group(2) or 443)
        self.token = ""
        self.verify = bool(url) and not insecure
        self.cafile = cafile or None

    def request(
        self, method: str, path: str, body: Any = None, auth: bool = True
    ) -> tuple[int, Any]:
        if self.verify:
            ctx = ssl.create_default_context(cafile=self.cafile)
        else:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(self.addr, self.port, context=ctx, timeout=30)
        headers = {"Host": self.host or self.addr, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            conn.request(method, path, body=data, headers=headers)
            res = conn.getresponse()
            raw = res.read()
        except OSError as exc:
            raise Fail(f"edulution nicht erreichbar ({self.addr}:{self.port}): {exc}") from None
        finally:
            conn.close()
        try:
            return res.status, json.loads(raw) if raw else None
        except ValueError:
            return res.status, raw.decode("utf-8", "replace")[:300]

    def login(self, user: str, password: str) -> None:
        status, data = self.request(
            "POST",
            "/edu-api/auth",
            {
                "grant_type": "password",
                "username": user,
                "password": base64.b64encode(password.encode("utf-8")).decode("ascii"),
            },
            auth=False,
        )
        if status not in (200, 201) or not isinstance(data, dict) or not data.get("access_token"):
            msg = data.get("message") if isinstance(data, dict) else data
            raise Fail(f"Anmeldung als {user} fehlgeschlagen ({status}): {msg}")
        self.token = str(data["access_token"])

    def group(self, name: str) -> dict[str, Any]:
        from urllib.parse import quote

        status, data = self.request("GET", f"/edu-api/groups?groupName={quote(name)}")
        if status != 200 or not isinstance(data, list):
            raise Fail(f"Gruppe {name}: HTTP {status}")
        for g in data:
            if isinstance(g, dict) and g.get("name") == name:
                return {**g, "value": g.get("id"), "label": name, "groupCategory": "group"}
        raise Fail(f"Gruppe {name} gibt es in edulution nicht")

    def apps(self) -> dict[str, dict[str, Any]]:
        status, data = self.request("GET", "/edu-api/appconfig")
        if status != 200 or not isinstance(data, list):
            raise Fail(f"App-Liste: HTTP {status} (Global-Admin?)")
        return {str(a.get("name")): a for a in data if isinstance(a, dict)}


def credentials(args: argparse.Namespace) -> tuple[str, str]:
    user = args.user or input("edulution-Benutzer (Global-Admin): ").strip()
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass(f"Passwort für {user}: ")
    if not user or not password:
        raise Fail("Benutzer und Passwort nötig")
    return user, password


def edu_for(args: argparse.Namespace, conf: dict[str, str]) -> Edu:
    domain = args.base_domain or conf["BASE_DOMAIN"]
    if not domain:
        raise Fail("edulution-Domain unbekannt: --base-domain angeben")
    return Edu(domain, args.url or "", args.cafile, args.insecure)


def icon(name: str) -> str:
    from urllib.parse import quote

    svg = (SHARE / "icons" / name).read_text(encoding="utf-8")
    return "data:image/svg+xml," + quote(svg, safe="")


def app_body(
    app: tuple[Any, ...], domain: str, groups: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    name, de, en, fr, page, roles, icon_file, position = app
    return {
        "name": name,
        "translations": {"de": de, "en": en, "fr": fr},
        "icon": icon(icon_file),
        "appType": "frame",
        "options": {"url": f"https://{domain}{ROUTE}/{page}/", "proxyConfig": '""'},
        "extendedOptions": {},
        "accessGroups": [groups[r] for r in roles],
        "displayLocations": ["sidebar", "launcher"],
        "position": position,
        "isPinned": True,
        "usesPushNotifications": False,
    }


def cmd_register(args: argparse.Namespace) -> int:
    conf = load_conf()
    edu = edu_for(args, conf)
    edu.login(*credentials(args))
    roles = sorted({r for app in APPS for r in app[5]})
    groups = {r: edu.group(r) for r in roles}
    existing = edu.apps()
    for app in APPS:
        body = app_body(app, edu.host, groups)
        name = app[0]
        if name in existing:
            # keep what an administrator changed in edulution: position, pinning, places
            for key in ("position", "isPinned", "displayLocations"):
                if key in existing[name]:
                    body[key] = existing[name][key]
            status, data = edu.request("PUT", f"/edu-api/appconfig/{name}", body)
            what = "aktualisiert"
        else:
            status, data = edu.request("POST", "/edu-api/appconfig", body)
            what = "angelegt"
        if status not in (200, 201):
            raise Fail(f"App {name}: HTTP {status} {data}")
        print(f"App „{app[1]}“ ({name}) {what}: {', '.join(app[5])}")
    STATE.mkdir(parents=True, exist_ok=True)
    atomic_write(STATE / "registered", "".join(f"{a[0]}\n" for a in APPS), 0o644)
    return 0


def cmd_unregister(args: argparse.Namespace) -> int:
    conf = load_conf()
    edu = edu_for(args, conf)
    edu.login(*credentials(args))
    existing = edu.apps()
    for app in APPS:
        if app[0] not in existing:
            print(f"App {app[0]}: nicht vorhanden")
            continue
        status, data = edu.request("DELETE", f"/edu-api/appconfig/{app[0]}")
        if status not in (200, 204):
            raise Fail(f"App {app[0]} löschen: HTTP {status} {data}")
        print(f"App {app[0]} gelöscht")
    try:
        (STATE / "registered").unlink()
    except FileNotFoundError:
        pass
    return 0


# ---------------------------------------------------------------------- doctor
def cmd_doctor(args: argparse.Namespace) -> int:
    conf = load_conf()
    problems = warnings = 0

    def report(ok: bool | None, text: str) -> None:
        nonlocal problems
        mark = {True: "OK  ", False: "FEHL", None: "INFO"}[ok]
        if ok is False:
            problems += 1
        print(f"[{mark}] {text}")

    def warn(text: str) -> None:
        nonlocal warnings
        warnings += 1
        print(f"[WARN] {text}")

    # what this package was tested with (tested-versions): edulution versions and the ui-kit
    # version its pages are built with (cold check ui-kit m3: both are checked, a mismatch WARN)
    pinned = read_env(SHARE / "tested-versions")
    tested, uikit_tested = pinned.get("TESTED", ""), pinned.get("UIKIT", "")

    edu = edu_for(args, conf)
    status, data = edu.request("GET", "/edu-api/health/version", auth=False)
    version = data.get("version") if isinstance(data, dict) else None
    report(
        status == 200 and bool(version), f"edulution-API Version {version or '?'} (HTTP {status})"
    )
    if version and tested and version not in tested.split():
        warn(f"edulution {version} ist nicht mit diesem Plugin getestet (getestet: {tested})")
    mw = traefik_dir(conf) / MIDDLEWARE_FILE
    try:
        head = mw.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        head = ""
    report(head == MIDDLEWARE_VERSION, f"Middleware {mw.name}: {head or 'fehlt'}")
    route = traefik_dir(conf) / TRAEFIK_FILE
    report(route.is_file(), f"Traefik-Route {route}")
    res = docker("inspect", CONTAINER, check=False)
    info = json.loads(res.stdout)[0] if res.returncode == 0 and res.stdout.strip() else {}
    state = info.get("State") or {}
    health = (state.get("Health") or {}).get("Status")
    if state.get("Running") and health == "starting":
        report(None, f"Container {CONTAINER}: startet noch (Health starting); gleich erneut prüfen")
    else:
        report(
            bool(state.get("Running")) and health in ("healthy", None),
            f"Container {CONTAINER}: {state.get('Status', 'fehlt')}, Health {health or '–'}, "
            f"Image {(info.get('Config') or {}).get('Image', '–')}",
        )
    nets = sorted(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    report(NETWORK in nets, f"Netz {NETWORK}: verbunden" if NETWORK in nets else f"Netze: {nets}")
    ports = (info.get("HostConfig") or {}).get("PortBindings") or {}
    report(
        not ports, "kein veröffentlichter Port" if not ports else f"veröffentlichte Ports: {ports}"
    )
    status, _ = edu.request("GET", f"{ROUTE}/manage/", auth=False)
    report(status == 401, f"Route ohne Anmeldung: HTTP {status} (erwartet 401)")
    if args.user:
        edu.login(*credentials(args))
        status, data = edu.request("GET", f"{ROUTE}/api/lmn/squid/whoami")
        report(status == 200, f"Route mit Anmeldung ({args.user}): HTTP {status} {data}")
        status, _ = edu.request("GET", f"{ROUTE}/manage/")
        report(status == 200, f"Seite mit Anmeldung: HTTP {status}")
        status, info = edu.request("GET", f"{ROUTE}/static/build-info.json")
        uikit = info.get("ui-kit") if isinstance(info, dict) else None
        report(bool(uikit), f"Oberfläche: @edulution-io/ui-kit {uikit or '?'} (HTTP {status})")
        if uikit and uikit_tested and uikit != uikit_tested:
            warn(
                f"Das Image hat Seiten mit ui-kit {uikit}, dieses Paket erwartet {uikit_tested}: "
                "Image und Paket aus verschiedenen Ständen? (docker load des passenden Images)"
            )
        if uikit and version and uikit != version:
            warn(
                f"edulution {version}, die Seiten sind mit ui-kit {uikit} gebaut: Aussehen und "
                "Bedienung können abweichen; ein Plugin-Update für diese edulution-Version prüfen"
            )
        apps = edu.apps()
        for app in APPS:
            found = apps.get(app[0])
            url = ((found or {}).get("options") or {}).get("url", "")
            report(
                bool(found) and url.endswith(f"{ROUTE}/{app[4]}/"),
                f"App {app[0]}: {'vorhanden, ' + url if found else 'fehlt (register)'}",
            )
    else:
        report(None, "Mit --user <global-admin> prüft doctor auch Anmeldung und App-Kacheln")
    print(f"{problems} Problem(e), {warnings} Warnung(en)")
    return 1 if problems else 2 if warnings else 0


def cmd_status(args: argparse.Namespace) -> int:
    for k, v in load_conf().items():
        if k != "IMAGE_PINNED":
            print(f"{k}={v}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="linuxmuster-squid-edulution", description=__doc__.split("\n")[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("up", help="Container und Route einrichten/aktualisieren")
    up.add_argument("--image")
    up.add_argument("--edulution-dir")
    up.add_argument("--host-ip", help="Adresse dieses Hosts, wie die Proxys sie sehen")
    up.add_argument("--base-domain")
    up.set_defaults(fn=cmd_up)
    down = sub.add_parser("down", help="Container und Route entfernen")
    down.add_argument(
        "--purge", action="store_true", help="auch Daten (Verbindungen, Einstellungen)"
    )
    down.set_defaults(fn=cmd_down)
    for name, fn in (
        ("register", cmd_register),
        ("unregister", cmd_unregister),
        ("doctor", cmd_doctor),
    ):
        p = sub.add_parser(name)
        p.add_argument("--user")
        p.add_argument("--password-stdin", action="store_true")
        p.add_argument("--base-domain", default="")
        p.add_argument("--url", default="", help="edulution von hier (Standard https://127.0.0.1)")
        p.add_argument("--cafile", default="", help="CA-Datei für das Zertifikat von --url")
        p.add_argument(
            "--insecure",
            action="store_true",
            help="Zertifikat von --url nicht prüfen (nur für Tests)",
        )
        p.set_defaults(fn=fn)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    args = parser.parse_args(argv)
    try:
        return int(args.fn(args))
    except Fail as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

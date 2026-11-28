# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The host command linuxmuster-squid-edulution: register/unregister against an edu-api stand-in
(HTTPS, the endpoints and bodies of edulution 2.3.117), up/down/doctor with a docker stub."""

from __future__ import annotations

import base64
import re
import importlib.util
import json
import os
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest
from conftest import EDU, make_cert, needs_openssl

HOST = EDU / "host"


def load_cli(tmp_path: Path) -> Any:
    os.environ["LMNSQUID_EDU_SHARE"] = str(HOST)
    os.environ["LMNSQUID_EDU_CONF"] = str(tmp_path / "etc" / "plugin.conf")
    os.environ["LMNSQUID_EDU_STATE"] = str(tmp_path / "state")
    spec = importlib.util.spec_from_file_location("cli", HOST / "linuxmuster_squid_edulution.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GROUPS = {
    name: {"id": f"id-{name}", "name": name, "path": f"/{name}", "subGroupCount": 0,
           "subGroups": [], "attributes": {}, "realmRoles": [], "clientRoles": {}, "access": {}}
    for name in ("role-globaladministrator", "role-schooladministrator", "role-teacher",
                 "role-student")
}  # fmt: skip


class FakeEdu:
    def __init__(self, tmp: Path) -> None:
        self.apps: dict[str, dict[str, Any]] = {
            "dashboard": {"name": "dashboard", "appType": "native", "accessGroups": []}
        }
        self.calls: list[tuple[str, str]] = []
        self.version = "2.3.117"
        self.uikit = "2.3.117"
        crt, key = make_cert(tmp / "edu", cn="edu.example")
        self.crt = crt
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(
                self, status: int, data: Any = None, headers: dict[str, str] | None = None
            ) -> None:
                raw = json.dumps(data).encode() if data is not None else b""
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> Any:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def handle_one(self) -> None:
                path = self.path
                fake.calls.append((self.command, path.split("?")[0]))
                authed = self.headers.get("Authorization") == "Bearer admin-token"
                if path == "/edu-api/health/version":
                    return self._send(200, {"version": fake.version})
                if self.command == "POST" and path == "/edu-api/auth":
                    b = self._body()
                    ok = (
                        b["username"] == "global-admin"
                        and base64.b64decode(b["password"]) == b"Muster!"
                    )
                    return (
                        self._send(201, {"access_token": "admin-token"})
                        if ok
                        else self._send(401, {"message": "Unauthorized"})
                    )
                if path == "/plugin/lmn-squid/static/build-info.json" and authed:
                    return self._send(200, {"ui-kit": fake.uikit, "react": "19.3.1"})
                if path.startswith("/plugin/lmn-squid/"):
                    return self._send(200 if authed else 401, {"user": "global-admin"})
                if not authed:
                    return self._send(401, {"message": "no"})
                if path.startswith("/edu-api/groups?groupName="):
                    name = path.split("=", 1)[1]
                    return self._send(200, [g for g in GROUPS.values() if name in g["name"]])
                if path == "/edu-api/appconfig":
                    if self.command == "GET":
                        return self._send(200, list(fake.apps.values()))
                    b = self._body()
                    fake.apps[b["name"]] = b
                    return self._send(201, b)
                name = path.rsplit("/", 1)[1]
                if self.command == "PUT":
                    fake.apps[name] = self._body()
                    return self._send(200, fake.apps[name])
                if self.command == "DELETE":
                    fake.apps.pop(name, None)
                    return self._send(200, {})
                return self._send(404)

            do_GET = do_POST = do_PUT = do_DELETE = handle_one

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def edu(tmp_path: Path) -> Iterator[FakeEdu]:
    fake = FakeEdu(tmp_path)
    yield fake
    fake.httpd.shutdown()


def run(cli: Any, monkeypatch: pytest.MonkeyPatch, *argv: str, password: str = "Muster!\n") -> int:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(password))
    return int(cli.main(list(argv)))


@needs_openssl
def test_register_is_idempotent_and_keeps_admin_changes(
    tmp_path: Path, edu: FakeEdu, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = load_cli(tmp_path)
    args = [
        "--user",
        "global-admin",
        "--password-stdin",
        "--base-domain",
        "edu.example",
        "--url",
        edu.url,
        "--insecure",
    ]
    assert run(cli, monkeypatch, "register", *args) == 0
    assert [c for c in edu.calls if c[1] == "/edu-api/appconfig" and c[0] == "POST"] == [
        ("POST", "/edu-api/appconfig")
    ] * 2
    app = edu.apps["squidproxy"]
    assert app["appType"] == "frame"
    assert app["options"]["url"] == "https://edu.example/plugin/lmn-squid/manage/"
    assert [g["name"] for g in app["accessGroups"]] == ["role-globaladministrator"]
    assert app["accessGroups"][0]["value"] == "id-role-globaladministrator"
    use = edu.apps["internetnutzung"]
    assert sorted(g["name"] for g in use["accessGroups"]) == [
        "role-globaladministrator", "role-schooladministrator", "role-teacher",
    ]  # fmt: skip
    assert use["icon"].startswith("data:image/svg+xml,")
    edu.apps["squidproxy"]["position"] = 3  # an admin moved the tile
    edu.calls.clear()
    assert run(cli, monkeypatch, "register", *args) == 0
    assert ("POST", "/edu-api/appconfig") not in edu.calls
    assert edu.calls.count(("PUT", "/edu-api/appconfig/squidproxy")) == 1
    assert edu.apps["squidproxy"]["position"] == 3
    assert (tmp_path / "state" / "registered").read_text().split() == [
        "squidproxy",
        "internetnutzung",
    ]
    # a wrong password changes nothing
    assert run(cli, monkeypatch, "register", *args, password="falsch\n") == 1
    assert run(cli, monkeypatch, "unregister", *args) == 0
    assert set(edu.apps) == {"dashboard"}
    assert run(cli, monkeypatch, "unregister", *args) == 0  # again: nothing to do


def docker_stub(tmp: Path, image_present: bool, inspect: dict[str, Any] | None = None) -> Path:
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp / "docker.log"
    info = json.dumps([inspect]) if inspect else ""
    (tmp / "inspect.json").write_text(info)
    (bindir / "docker").write_text(
        f'#!/bin/sh\necho "$*" >> {log}\n'
        'case "$1" in\n'
        f"  image) {'exit 0' if image_present else 'exit 1'} ;;\n"
        "  network) exit 0 ;;\n"
        f"  inspect) [ -s {tmp / 'inspect.json'} ] && cat {tmp / 'inspect.json'} && exit 0; exit 1 ;;\n"
        "esac\nexit 0\n"
    )
    (bindir / "docker").chmod(0o755)
    (bindir / "ip").write_text(
        "#!/bin/sh\necho '1.1.1.1 via 10.0.0.254 dev eth0 src 10.0.0.20 uid 0'\n"
    )
    (bindir / "ip").chmod(0o755)
    return log


def edulution_dir(tmp: Path) -> Path:
    edudir = tmp / "edulution-ui"
    cfg = edudir / "data" / "traefik" / "config"
    cfg.mkdir(parents=True)
    (edudir / "docker-compose.yml").write_text("services: {}\n")
    (edudir / "edulution.env").write_text("EDULUTION_BASE_DOMAIN=edu.example\n")
    (cfg / "edulution-keycloak-auth.yml").write_text("# version: v1.0\nhttp: {}\n")
    return edudir


def test_up_and_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = load_cli(tmp_path)
    edudir = edulution_dir(tmp_path)
    project = tmp_path / "edulution-plugin-lmn-squid"
    monkeypatch.setattr(cli, "PROJECT_RE", re.compile(re.escape(str(project))))
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "plugin.conf").write_text(
        f"EDULUTION_DIR={edudir}\nPROJECT_DIR={project}\n"
    )
    route = edudir / "data" / "traefik" / "config" / "plugin-lmn-squid.yml"
    log = docker_stub(tmp_path, image_present=False)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    # no image loaded: nothing started, no route (Traefik would route to nothing)
    assert run(cli, monkeypatch, "up", "--image", "lmn-squid-edu:test") == 2
    assert not route.exists() and "compose" not in log.read_text()
    log = docker_stub(tmp_path, image_present=True)
    assert run(cli, monkeypatch, "up") == 0
    assert route.read_text() == (HOST / "traefik" / "plugin-lmn-squid.yml").read_text()
    env = (project / ".env").read_text()
    assert (
        "LMNSQUID_EDU_IMAGE=lmn-squid-edu:test" in env and "LMNSQUID_EDU_HOST_IP=10.0.0.20" in env
    )
    assert "compose -p edulution-plugin-lmn-squid" in log.read_text()
    compose = (project / "docker-compose.yml").read_text()
    assert "\n    ports:" not in compose and "edulution-ui_default" in compose
    assert run(cli, monkeypatch, "down") == 0
    assert not route.exists() and project.exists()
    assert "volume rm" not in log.read_text()
    assert run(cli, monkeypatch, "down", "--purge") == 0
    assert "volume rm edulution-plugin-lmn-squid-data" in log.read_text() and not project.exists()


@needs_openssl
def test_doctor_names_every_problem(
    tmp_path: Path,
    edu: FakeEdu,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = load_cli(tmp_path)
    edudir = edulution_dir(tmp_path)
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "plugin.conf").write_text(f"EDULUTION_DIR={edudir}\n")
    base = ["--base-domain", "edu.example", "--url", edu.url, "--insecure"]
    healthy = {
        "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
        "Config": {"Image": "lmn-squid-edu:test"},
        "NetworkSettings": {"Networks": {"edulution-ui_default": {}}},
        "HostConfig": {"PortBindings": {}},
    }
    docker_stub(tmp_path, True, healthy)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    # no route file yet: the route answers 401 (the stand-in), but the file is missing
    assert run(cli, monkeypatch, "doctor", *base) == 1
    out = capsys.readouterr().out
    assert "[FEHL] Traefik-Route" in out and "[OK  ] edulution-API Version 2.3.117" in out
    (edudir / "data" / "traefik" / "config" / "plugin-lmn-squid.yml").write_text("x")
    assert run(cli, monkeypatch, "doctor", *base) == 0
    # a published port, a missing network, a missing middleware version line: all named
    bad = dict(healthy, HostConfig={"PortBindings": {"8080/tcp": [{"HostPort": "8080"}]}},
               NetworkSettings={"Networks": {"bridge": {}}})  # fmt: skip
    docker_stub(tmp_path, True, bad)
    (edudir / "data" / "traefik" / "config" / "edulution-keycloak-auth.yml").write_text(
        "http: {}\n"
    )
    assert run(cli, monkeypatch, "doctor", *base) == 1
    out = capsys.readouterr().out
    assert "veröffentlichte Ports" in out and "Netze: ['bridge']" in out and "Middleware" in out
    # with a login: route 200 and the tiles (none registered: named)
    docker_stub(tmp_path, True, healthy)
    (edudir / "data" / "traefik" / "config" / "edulution-keycloak-auth.yml").write_text(
        "# version: v1.0\n"
    )
    assert run(cli, monkeypatch, "doctor", *base, "--user", "global-admin", "--password-stdin") == 1
    out = capsys.readouterr().out
    assert "Route mit Anmeldung (global-admin): HTTP 200" in out and "fehlt (register)" in out
    assert "[OK  ] Oberfläche: @edulution-io/ui-kit 2.3.117" in out


@needs_openssl
def test_a_remote_url_needs_a_verified_certificate(
    tmp_path: Path, edu: FakeEdu, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G3: with --url the certificate is checked; no password goes to an unverified host."""
    cli = load_cli(tmp_path)
    args = ["--user", "global-admin", "--password-stdin", "--base-domain", "edu.example",
            "--url", edu.url]  # fmt: skip
    assert run(cli, monkeypatch, "register", *args) == 1
    assert ("POST", "/edu-api/auth") not in edu.calls
    # the stand-in's own certificate as CA: the TLS check passes, the host name does not match
    # (CN edu.example, URL 127.0.0.1): still refused
    assert run(cli, monkeypatch, "register", *args, "--cafile", str(edu.crt)) == 1
    assert ("POST", "/edu-api/auth") not in edu.calls


def test_purge_never_deletes_outside_its_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G2: PROJECT_DIR must be exactly /srv/docker|/opt + edulution-plugin-*, no '..', no
    symlink; the command refuses and the postrm falls back to the default."""
    cli = load_cli(tmp_path)
    for bad in ("/srv/docker/edulution-plugin-meineklassen", "/opt/edulution-plugin-x",
                "/srv/docker/..", "/srv/docker/edulution-plugin-x/..", "/srv", "/opt/other",
                "/srv/docker/edulution-plugin-x/../../etc", "relative/edulution-plugin-x"):  # fmt: skip
        with pytest.raises(cli.Fail):
            cli.project_dir({"PROJECT_DIR": bad})
    assert str(cli.project_dir({"PROJECT_DIR": "/srv/docker/edulution-plugin-lmn-squid"})) == (
        "/srv/docker/edulution-plugin-lmn-squid"
    )
    postrm = (EDU.parent / "debian" / "linuxmuster-squid-edulution.postrm").read_text()
    script = postrm.split('if [ "$1" = purge ]; then', 1)[1].split("    if command -v docker", 1)[0]
    for value, expected in (("/srv/docker/..", "/srv/docker/edulution-plugin-lmn-squid"),
                            ("/opt/edulution-plugin-lmn-squid", "/opt/edulution-plugin-lmn-squid"),
                            ("/srv/docker/edulution-plugin-meineklassen", "/srv/docker/edulution-plugin-lmn-squid"),
                            ("/srv/docker/edulution-plugin-x/..", "/srv/docker/edulution-plugin-lmn-squid")):  # fmt: skip
        conf = tmp_path / "plugin.conf"
        conf.write_text(f"PROJECT_DIR={value}\n")
        out = subprocess.run(
            ["/bin/sh", "-c", script.replace("/etc/linuxmuster-squid-edulution/plugin.conf",
                                              str(conf)) + 'echo "project=$project"'],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        assert out.stdout.strip().splitlines()[-1] == f"project={expected}", (value, out)


def test_down_refuses_a_wrong_project_dir_before_removing_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recheck, G2 rest: a refused PROJECT_DIR leaves the route (and the container) alone."""
    cli = load_cli(tmp_path)
    edudir = edulution_dir(tmp_path)
    route = edudir / "data" / "traefik" / "config" / "plugin-lmn-squid.yml"
    route.write_text("x")
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "plugin.conf").write_text(
        f"EDULUTION_DIR={edudir}\nPROJECT_DIR=/srv/docker/edulution-plugin-meineklassen\n"
    )
    log = docker_stub(tmp_path, image_present=True)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert run(cli, monkeypatch, "down", "--purge") == 1
    assert route.exists()
    assert not log.exists() or not any(w in log.read_text() for w in ("compose", "rm", "volume"))


@needs_openssl
def test_doctor_warns_about_untested_versions(
    tmp_path: Path,
    edu: FakeEdu,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cold check ui-kit m3: tested-versions (TESTED, UIKIT) decide; a mismatch is [WARN] and
    exit 2 (exit 0 only when everything matches, 1 for a problem)."""
    cli = load_cli(tmp_path)
    edudir = edulution_dir(tmp_path)
    (edudir / "data" / "traefik" / "config" / "plugin-lmn-squid.yml").write_text("x")
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "plugin.conf").write_text(f"EDULUTION_DIR={edudir}\n")
    healthy = {
        "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
        "Config": {"Image": "lmn-squid-edu:test"},
        "NetworkSettings": {"Networks": {"edulution-ui_default": {}}},
        "HostConfig": {"PortBindings": {}},
    }
    docker_stub(tmp_path, True, healthy)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    for app in cli.APPS:  # registered tiles
        edu.apps[app[0]] = {
            "name": app[0],
            "options": {"url": f"https://edu.example/plugin/lmn-squid/{app[4]}/"},
        }
    args = ["doctor", "--base-domain", "edu.example", "--url", edu.url, "--insecure",
            "--user", "global-admin", "--password-stdin"]  # fmt: skip
    assert run(cli, monkeypatch, *args) == 0
    assert "0 Problem(e), 0 Warnung(en)" in capsys.readouterr().out
    edu.version = "2.3.120"  # edulution updated, the plugin not yet
    assert run(cli, monkeypatch, *args) == 2
    out = capsys.readouterr().out
    assert "[WARN] edulution 2.3.120 ist nicht mit diesem Plugin getestet" in out
    assert "[WARN] edulution 2.3.120, die Seiten sind mit ui-kit 2.3.117 gebaut" in out
    edu.version, edu.uikit = "2.3.117", "2.3.110"  # an image of another build
    assert run(cli, monkeypatch, *args) == 2
    assert "erwartet 2.3.117" in capsys.readouterr().out

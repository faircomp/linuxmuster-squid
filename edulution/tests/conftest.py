# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fixtures of the edulution plugin's tests.

The application is assembled by ``edulution/build_app.py`` into a temporary directory, exactly
as the image gets it (the shared ``lmn_squid`` modules with an ``__init__`` of their own, not the
WebUI's), and the real HTTP server runs on a free port. A real control plane (the project's own
FastAPI app with a fake Docker, on its TLS listener) answers the proxies' side. Run apart from
``webui/tests``: both import a package named ``lmn_squid``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, Iterator

import pytest

EDU = Path(__file__).resolve().parent.parent
REPO = EDU.parent
APP_ROOT = Path(tempfile.mkdtemp(prefix="lmnsquid-edu-app-"))

spec = importlib.util.spec_from_file_location("build_app", EDU / "build_app.py")
assert spec and spec.loader
build_app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_app)
build_app.build(REPO, APP_ROOT)
sys.path.insert(0, str(APP_ROOT / "app"))

from lmnsquid_edu import auth, server, settings as settings_mod  # noqa: E402
from lmn_squid.activity_scope import CACHE  # noqa: E402
from lmn_squid.connections import ConnectionStore  # noqa: E402

TOKENS = {
    # token -> (user, the session's LDAP groups as edulution's auth/verify names them)
    "tok-global": ("global-admin", {"role-globaladministrator", "SCHOOLS"}),
    "tok-pgm": ("pgmadmin", {"role-schooladministrator", "default-school"}),
    "tok-lehr01": ("dslehr01", {"role-teacher", "teachers", "5a"}),
    "tok-lehr02": ("dslehr02", {"role-teacher", "teachers"}),
    "tok-student": ("dstest01", {"role-student", "students", "5a"}),
    "tok-extra": ("dsextra01", {"role-student", "students", "6b"}),
}
USERS = {
    "global-admin": {"sophomorixRole": "globaladministrator", "sophomorixSchoolname": "global"},
    "pgmadmin": {"sophomorixRole": "schooladministrator", "sophomorixSchoolname": "default-school"},
    "dslehr01": {"sophomorixRole": "teacher", "schoolclasses": ["5a"], "projects": ["p_robotik"]},
    "dslehr02": {"sophomorixRole": "teacher", "schoolclasses": []},
    "dstest01": {"sophomorixRole": "student", "schoolclasses": ["5a"]},
    "s5a2": {"sophomorixRole": "student", "schoolclasses": ["5a"]},
    "dsextra01": {"sophomorixRole": "student", "schoolclasses": ["6b"]},
    "s7c1": {"sophomorixRole": "student", "schoolclasses": ["7c"]},
    "otherlehr": {"sophomorixRole": "teacher", "schoolclasses": ["5a"]},
    "fremd1": {
        "sophomorixRole": "student",
        "sophomorixSchoolname": "other",
        "schoolclasses": ["5a"],
    },
}


class FakeDirectory:
    """The AD with the shapes LdapsDirectory hands over (lists like ldap3 returns them)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _entry(self, name: str) -> dict[str, Any]:
        u = USERS[name]
        return {
            "sAMAccountName": [name],
            "sophomorixRole": [u["sophomorixRole"]],
            "sophomorixSchoolname": [u.get("sophomorixSchoolname", "default-school")],
            "displayName": [f"Person {name}"],
            "schoolclasses": list(u.get("schoolclasses", [])),
            "projects": list(u.get("projects", [])),
        }

    def person(self, name: str) -> dict[str, Any] | None:
        self.calls.append(f"person {name}")
        return self._entry(name) if name in USERS else None

    def school_users(self, school: str) -> list[dict[str, Any]]:
        self.calls.append(f"school {school}")
        return [
            self._entry(n)
            for n, u in USERS.items()
            if u.get("sophomorixSchoolname", "default-school") == school
        ]

    def project_groups(self, school: str, project: str) -> list[str]:
        return ["7c"] if project == "p_robotik" else []

    def schools(self) -> list[str]:
        return ["default-school", "other"]

    def server_fqdn(self) -> str:
        return "server.dev.lmschule.de"

    def count_users(self, school: str) -> int:
        return len(self.school_users(school))


class Probe:
    """edulution's auth/verify as the plugin sees it; counts calls."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, token: str) -> tuple[str, set[str]] | None:
        self.calls += 1
        return TOKENS.get(token)


class Client:
    """A browser-like client of the plugin, as Traefik would forward its requests."""

    ORIGIN = "https://edu.example"

    def __init__(self, port: int) -> None:
        self.port = port
        self.seen: list[str] = []  # every answer body, to search for secrets

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        token: str | None = "tok-global",
        user: str | None = None,
        headers: dict[str, str] | None = None,
        cookie: bool = True,
    ) -> tuple[int, Any]:
        h = {"Host": "edu.example", "X-Forwarded-Proto": "https"}
        if token is not None:
            if user is None:
                user = TOKENS.get(token, ("nobody", set()))[0]
            if cookie:
                h["Cookie"] = f"other=1; authToken={token}"
            else:
                h["Authorization"] = f"Bearer {token}"
        if user is not None:
            h["X-Auth-User"] = user
        data = None
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            h["Content-Type"] = "application/json"
            h["Origin"] = self.ORIGIN
            data = json.dumps(body if body is not None else {}).encode()
        h.update(headers or {})
        conn = HTTPConnection("127.0.0.1", self.port, timeout=120)
        try:
            conn.request(
                method, path, body=data, headers={k: v for k, v in h.items() if v is not None}
            )
            res = conn.getresponse()
            raw = res.read().decode("utf-8")
        finally:
            conn.close()
        self.seen.append(raw)
        try:
            return res.status, json.loads(raw) if raw else None
        except ValueError:
            return res.status, raw


@pytest.fixture
def app(tmp_path: Path) -> Iterator[dict[str, Any]]:
    CACHE.clear()
    directory = FakeDirectory()
    store = ConnectionStore(str(tmp_path / "data" / "connections.yml"))
    sstore = settings_mod.SettingsStore(str(tmp_path / "data" / "settings.json"))
    probe = Probe()
    spawned: list[dict[str, Any]] = []

    def spawn(kind: str, target: str, steps: Any, payload: dict[str, Any], **kw: Any) -> str:
        spawned.append({"kind": kind, "target": target, "payload": dict(payload), **kw})
        return "0123456789abcdef"

    application = server.App(
        store=store,
        settings_store=sstore,
        verify=auth.Verifier(probe),
        directory_factory=lambda: directory,
        job_dir=str(tmp_path / "jobs"),
        spawn=spawn,
    )
    handler = type("H", (server.Handler,), {"app": application})
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "client": Client(httpd.server_address[1]),
            "app": application,
            "dir": directory,
            "probe": probe,
            "store": store,
            "settings": sstore,
            "spawned": spawned,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()


def configure(sstore: settings_mod.SettingsStore, password: str = "bind-secret-0815") -> None:
    sstore.update(
        {
            "dc_host": "10.0.0.1",
            "ldap_url": "ldaps://10.0.0.1",
            "base_dn": "DC=dev,DC=lmschule,DC=de",
            "bind_dn": "CN=edulutionui-binduser,OU=Management,OU=GLOBAL,DC=dev,DC=lmschule,DC=de",
            "password": password,
            "ldap_fingerprint": "ab" * 32,
        }
    )


# ------------------------------------------------------------- a real control plane
def make_cert(directory: Path, cn: str = "proxy.example") -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    key, crt = directory / "api.key", directory / "api.crt"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "30", "-subj", f"/CN={cn}", "-keyout", str(key), "-out", str(crt)],
        check=True, capture_output=True,
    )  # fmt: skip
    key.chmod(0o600)
    return crt, key


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def control_plane(tmp_path: Path, token: str) -> Iterator[dict[str, Any]]:
    """The lmnsquid control plane (fake Docker) on its TLS listener, 127.0.0.1."""
    import uvicorn

    from lmnsquid.api import create_app
    from lmnsquid.config import Settings
    from lmnsquid.reconciler import Reconciler
    from lmnsquid.store import Store
    from lmnsquid.updater import Updater

    cspec = importlib.util.spec_from_file_location(
        "cp_conftest_edu", REPO / "controlplane" / "tests" / "conftest.py"
    )
    assert cspec and cspec.loader
    cp = importlib.util.module_from_spec(cspec)
    cspec.loader.exec_module(cp)
    crt, key = make_cert(tmp_path / "tls")
    settings = Settings(
        api_token=token,
        instances_dir=str(tmp_path / "instances"),
        secrets_dir=str(tmp_path / "secrets"),
        blocklists_dir=str(tmp_path / "blocklists"),
        catalog_dir=str(tmp_path / "catalog"),
        catalog_cache_dir=str(tmp_path / "catalog-cache"),
        catalog_config=str(tmp_path / "catalog.yml"),
        catalog_custom=str(tmp_path / "catalog-custom.yml"),
        protected_file=str(tmp_path / "protected.domains"),
        filter_timezone="Europe/Berlin",
        activity_dir=str(tmp_path / "activity"),
        activity_spool_dir=str(tmp_path / "spool"),
    )
    store = Store(settings.instances_dir)
    docker = cp.FakeDockerService(
        secrets_dir=settings.secrets_dir, blocklists_dir=settings.blocklists_dir
    )
    reconciler = Reconciler(store, docker)
    app = create_app(settings, store, reconciler, docker, Updater(store, docker, reconciler))
    port = free_port()

    class Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    srv = Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, ssl_certfile=str(crt), ssl_keyfile=str(key),
            lifespan="off", log_level="warning",
        )
    )  # fmt: skip
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.02)
    assert srv.started
    der = ssl.PEM_cert_to_DER_cert(crt.read_text())
    try:
        yield {
            "url": f"https://127.0.0.1:{port}",
            "fingerprint": hashlib.sha256(der).hexdigest(),
            "docker": docker,
            "store": store,
            "settings": settings,
        }
    finally:
        srv.should_exit = True
        thread.join(10)


needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl missing")

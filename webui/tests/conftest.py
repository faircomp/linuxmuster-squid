# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-ins for the WebUI's ``aj``/``jadi`` layer, so the plugin runs without linuxmuster-webui7.

The stubs follow aj 2.2.17 (the version linuxmuster-webui7 7.3 pins): ``aj.auth.authorize``
asks the session's permissions (in the WebUI: sophomorixWebuiPermissionsCalculated, i.e. the
merged permissions.yml), raises ``SecurityError`` which the router answers with 403;
``aj.api.endpoint.endpoint`` turns ``EndpointReturn`` into its status, ``SecurityError`` into
403, anything else into 500; ``HttpPlugin.handle`` dispatches by regex and method in class
order.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import types
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

WEBUI = Path(__file__).resolve().parent.parent
REPO = WEBUI.parent


def _install_stubs() -> types.SimpleNamespace:
    state = types.SimpleNamespace(granted=set(), identity=None, profile={})

    jadi = types.ModuleType("jadi")
    jadi.component = lambda iface: lambda cls: cls  # type: ignore[attr-defined]

    aj = types.ModuleType("aj")
    aj_api = types.ModuleType("aj.api")
    http = types.ModuleType("aj.api.http")
    auth = types.ModuleType("aj.auth")
    endpoint_mod = types.ModuleType("aj.api.endpoint")
    plugins = types.ModuleType("aj.plugins")
    core = types.ModuleType("aj.plugins.core")
    core_api = types.ModuleType("aj.plugins.core.api")
    sidebar = types.ModuleType("aj.plugins.core.api.sidebar")

    class SecurityError(Exception):
        def __init__(self, permission: str) -> None:
            super().__init__(permission)
            self.message = f'Forbidden: permission "{permission}" is required'

    class PermissionProvider:
        pass

    class authorize:  # noqa: N801 (aj's name)
        def __init__(self, permission_id: str) -> None:
            self.permission_id = permission_id

        def __call__(self, fx: Callable[..., Any]) -> Callable[..., Any]:
            fx.permission_id = self.permission_id  # type: ignore[attr-defined]

            @wraps(fx)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                if state.identity != "root" and self.permission_id not in state.granted:
                    raise SecurityError(self.permission_id)
                return fx(*args, **kwargs)

            return wrapper

    class EndpointReturn(Exception):
        def __init__(self, code: int, data: Any = None) -> None:
            super().__init__(code)
            self.code = code
            self.data = data

    class EndpointError(Exception):
        pass

    def endpoint(page: bool = False, api: bool = False, auth: bool = True) -> Any:
        def decorator(fx: Callable[..., Any]) -> Callable[..., Any]:
            fx.api = api  # type: ignore[attr-defined]

            @wraps(fx)
            def wrapper(self: Any, context: Any, *args: Any, **kwargs: Any) -> Any:
                if auth and not self.context.identity:
                    context.status = 401
                    return ""
                status = 200
                try:
                    result = fx(self, context, *args, **kwargs)
                except EndpointReturn as e:
                    status, result = e.code, e.data
                except SecurityError:
                    status, result = 403, "Forbidden"
                except Exception as e:  # aj: 500 with the message
                    status, result = 500, {"message": str(e), "exception": type(e).__name__}
                context.status = status
                return json.dumps(result)

            return wrapper

        return decorator

    class HttpPlugin:
        def __init__(self, context: Any) -> None:
            self.context = context

        def handle(self, http_context: Any) -> Any:
            for name, fn in self.__class__.__dict__.items():
                if hasattr(fn, "url_pattern"):
                    match = fn.url_pattern.match(http_context.path)
                    if match and fn.method == http_context.method.lower():
                        return getattr(self, name)(http_context, **match.groupdict())
            return None

    def _method(method: str) -> Callable[[str], Any]:
        def deco(pattern: str) -> Any:
            def inner(f: Any) -> Any:
                f.method = method
                f.url_pattern = re.compile(f"^{pattern}$")
                return f

            return inner

        return deco

    for m in ("get", "post", "put", "patch", "delete"):
        setattr(http, m, _method(m))
    http.HttpPlugin = HttpPlugin  # type: ignore[attr-defined]
    auth.SecurityError = SecurityError  # type: ignore[attr-defined]
    auth.PermissionProvider = PermissionProvider  # type: ignore[attr-defined]
    auth.authorize = authorize  # type: ignore[attr-defined]
    endpoint_mod.endpoint = endpoint  # type: ignore[attr-defined]
    endpoint_mod.EndpointReturn = EndpointReturn  # type: ignore[attr-defined]
    endpoint_mod.EndpointError = EndpointError  # type: ignore[attr-defined]
    sidebar.SidebarItemProvider = type("SidebarItemProvider", (), {})  # type: ignore[attr-defined]
    for mod in (jadi, aj, aj_api, http, auth, endpoint_mod, plugins, core, core_api, sidebar):
        sys.modules[mod.__name__] = mod
    state.SecurityError = SecurityError
    return state


AJ = _install_stubs()
sys.path.insert(0, str(WEBUI))

from lmn_squid import activity_views, views  # noqa: E402
from lmn_squid.connections import ConnectionStore  # noqa: E402


# What the plugin's own page sends (AngularJS $http on https://server.lmn.lan).
SAME_ORIGIN = {
    "CONTENT_TYPE": "application/json;charset=utf-8",
    "HTTP_HOST": "server.lmn.lan",
    "HTTP_ORIGIN": "https://server.lmn.lan",
    "SSL": True,
}


class HttpContext:
    """The parts of aj.http.HttpContext the plugin uses (``env`` = the WSGI environment)."""

    def __init__(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: dict | None = None,
        env: dict | None = None,
    ):
        self.method = method.upper()
        self.path = path
        self.body = json.dumps(body).encode() if body is not None else b""
        self.query = query or {}
        self.status: int | None = None
        self.env = dict(SAME_ORIGIN if env is None else env)

    def json_body(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class WebUI:
    """Call plugin endpoints as a logged-in WebUI user with a given role."""

    ROLES = (
        "globaladministrator",
        "schooladministrator",
        "teacher",
        "student",
        "parent",
        "staff",
    )

    def __init__(self, store_path: Path) -> None:
        self.context = types.SimpleNamespace(identity=None, profile={})
        self.handler = views.Handler(self.context)
        self.handler.store = ConnectionStore(str(store_path))
        # the activity log view (ADR-023): its own HttpPlugin, same connections
        self.activity = activity_views.ActivityHandler(self.context)
        self.activity.store = self.handler.store
        self.as_role("globaladministrator")

    def as_role(self, role: str, granted: set[str] | None = None, user: str = "admin1") -> None:
        """Log in as ``role``; permissions default to what permissions.yml gives that role."""
        import yaml

        perms = yaml.safe_load((WEBUI / "lmn_squid" / "permissions.yml").read_text())
        default = {p.split(": ")[0] for p in perms.get(role, []) if p.split(": ")[1] == "true"}
        AJ.granted = default if granted is None else granted
        AJ.identity = user
        self.context.identity = user
        self.context.profile = {"sophomorixRole": role}

    def as_root(self) -> None:
        AJ.identity = "root"
        AJ.granted = set()
        self.context.identity = "root"
        self.context.profile = {"activeSchool": "default-school"}

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: dict | None = None,
        env: dict | None = None,
    ) -> tuple[int, Any]:
        ctx = HttpContext(method, path, body, query, env)
        handler = self.activity if path.startswith(activity_views.PREFIX + "/") else self.handler
        try:
            out = handler.handle(ctx)
        except AJ.SecurityError:  # aj.routing: respond_forbidden
            return 403, "Forbidden"
        if out is None:
            return 404, None
        return int(ctx.status or 200), json.loads(out) if out else None


@pytest.fixture
def webui(tmp_path: Path) -> WebUI:
    return WebUI(tmp_path / "etc" / "config.yml")


# ------------------------------------------------------------- real control planes
needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl missing")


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


def fingerprint(crt: Path) -> str:
    der = ssl.PEM_cert_to_DER_cert(crt.read_text())
    import hashlib

    return hashlib.sha256(der).hexdigest()


def _cp_fixtures() -> Any:
    """controlplane/tests/conftest.py under another module name (its FakeDockerService)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "cp_conftest", REPO / "controlplane" / "tests" / "conftest.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    """ASGI wrapper that records which requests reached the control plane."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.seen: list[tuple[str, str, bool]] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            self.seen.append((scope["method"], scope["path"], b"authorization" in headers))
        await self.app(scope, receive, send)


@contextmanager
def control_plane(tmp_path: Path, token: str) -> Iterator[dict[str, Any]]:
    """A real lmnsquid control plane (fake Docker) on its TLS listener, 127.0.0.1."""
    import uvicorn

    from lmnsquid.api import create_app
    from lmnsquid.config import Settings
    from lmnsquid.reconciler import Reconciler
    from lmnsquid.store import Store
    from lmnsquid.updater import Updater

    cp = _cp_fixtures()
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
    app = Recorder(
        create_app(settings, store, reconciler, docker, Updater(store, docker, reconciler))
    )
    port = free_port()

    class Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    server = Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, ssl_certfile=str(crt), ssl_keyfile=str(key),
            lifespan="off", log_level="warning",
        )
    )  # fmt: skip
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    assert server.started
    try:
        yield {
            "url": f"https://127.0.0.1:{port}",
            "fingerprint": fingerprint(crt),
            "recorder": app,
            "docker": docker,
            "settings": settings,
            "store": store,
        }
    finally:
        server.should_exit = True
        thread.join(10)

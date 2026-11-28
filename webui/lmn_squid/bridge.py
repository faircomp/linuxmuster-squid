#!/usr/bin/python3
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Local bridge of the activity view (ADR-023 addendum 2): the only process that talks to the
proxies for the view "Internetnutzung".

Why: the WebUI runs the workers of teachers (and students) with the person's own UID; they
cannot read ``/etc/linuxmuster-squid-webui/config.yml`` with the proxies' tokens (0600 root),
and must not. Global and school administrators' workers run as root. One code path for all:
every activity request of the WebUI goes to this bridge over a unix socket.

Trust: the bridge runs as root (systemd, socket-activated). It takes the caller's identity from
the kernel (``SO_PEERCRED``): a non-root caller is the user of its UID (``getpwuid``, the
winbind domain prefix removed); an identity the caller claims must be that one. Only a root
caller (a WebUI worker of an administrator, which could read the tokens anyway) names the
logged-in person. The scope is computed here from the AD (``activity_scope``); a users list from
the caller is never trusted. The proxies audit every read; the bridge writes one system log
line per request (tag ``lmn-squid-activity``), refused ones included.

Limits: request ≤ 256 KiB, one request per connection, 10 s to send it, at most 32 requests at
once, per UID at most 60 requests in 10 s (root: 600), answers of views as produced by the
service (the proxies bound them), no shell, no file the caller names.

Protocol: one JSON object ``{"v": 1, "identity", "method", "path", "query", "body"}``, then the
client shuts its sending side; the answer is ``{"status": int, "data": ...}``, then EOF.
"""

from __future__ import annotations

import argparse
import collections
import importlib
import json
import logging
import os
import pwd
import socket
import socketserver
import struct
import sys
import threading
import time
import types
from typing import Any

SOCKET_PATH = "/run/linuxmuster-squid-webui/activity.sock"
MAX_REQUEST = 256 * 1024
READ_TIMEOUT = 10.0
MAX_CONCURRENT = 32
RATE_WINDOW = 10.0
RATE_USER = 60
RATE_ROOT = 600
IDENTITY_MAX = 64

log = logging.getLogger("lmn_squid.bridge")


def _load_package() -> Any:
    """The plugin's modules without its ``__init__`` (which needs the WebUI core)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if "lmn_squid" not in sys.modules:
        pkg = types.ModuleType("lmn_squid")
        pkg.__path__ = [here]
        sys.modules["lmn_squid"] = pkg
    return importlib.import_module("lmn_squid.activity_core")


def peer_uid(sock: socket.socket) -> int:
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return int(uid)


def account_name(uid: int) -> str | None:
    """The AD login of a UID as the WebUI knows it: ``DEV\\dslehr01`` -> ``dslehr01``."""
    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None
    for sep in ("\\", "+"):
        if sep in name:
            name = name.rsplit(sep, 1)[1]
    return name.strip().lower() or None


class RateLimit:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.seen: dict[int, collections.deque[float]] = {}

    def allow(self, uid: int) -> bool:
        now = time.monotonic()
        limit = RATE_ROOT if uid == 0 else RATE_USER
        with self.lock:
            q = self.seen.setdefault(uid, collections.deque())
            while q and now - q[0] > RATE_WINDOW:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


class Bridge:
    def __init__(self, service: Any) -> None:
        self.service = service
        self.rate = RateLimit()
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        self.core = sys.modules["lmn_squid.activity_core"]

    def identity_of(self, uid: int, claimed: Any) -> str:
        """Who asks; raises PermissionError with the reason when it cannot be told."""
        user_re = self.core.USER_RE
        if uid == 0:
            if claimed == "root" or (isinstance(claimed, str) and user_re.match(claimed)):
                return str(claimed).lower() if claimed != "root" else "root"
            raise PermissionError("no identity")
        name = account_name(uid)
        if name is None or not user_re.match(name):
            raise PermissionError(f"unknown uid {uid}")
        if claimed not in (None, "") and str(claimed).lower() != name:
            raise PermissionError(f"uid {uid} is {name}, not {str(claimed)[:IDENTITY_MAX]!r}")
        return name

    def handle(self, uid: int, raw: bytes) -> tuple[int, Any]:
        if not self.rate.allow(uid):
            self.service.audit(f"uid={uid} refused reason=rate limit")
            return 429, {"error": "rate", "message": "too many requests"}
        try:
            req = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"error": "invalid", "message": "request is not JSON"}
        if not isinstance(req, dict) or req.get("v") != 1:
            return 400, {"error": "invalid", "message": "unknown request"}
        method = req.get("method")
        path = req.get("path")
        query = req.get("query") or {}
        body = req.get("body") or {}
        if (
            method not in ("GET", "POST")
            or not isinstance(path, str)
            or len(path) > 200
            or not isinstance(query, dict)
            or not isinstance(body, dict)
        ):
            return 400, {"error": "invalid", "message": "bad request"}
        if path == "admin/forget":
            if uid != 0:
                return 403, {"error": "identity", "message": "root only"}
            self.core.forget_instances(str(body.get("connection") or "") or None)
            return 200, {"forgotten": True}
        try:
            identity = self.identity_of(uid, req.get("identity"))
        except PermissionError as exc:
            self.service.audit(f"uid={uid} refused path={path[:100]} reason={exc}")
            log.info("uid=%d identity=- %s %s -> 403", uid, method, path[:100])
            return 403, {"error": "identity", "message": str(exc)}
        query = {str(k): str(v)[:200] for k, v in list(query.items())[:20]}
        try:
            status, data = self.service.dispatch(identity, method, path, query, body)
        except Exception:  # noqa: BLE001 - dispatch answers itself; this is the last resort
            log.exception("uid=%d identity=%s %s %s failed", uid, identity, method, path[:100])
            status, data = 502, {"error": "bridge", "message": self.core.INTERNAL_MESSAGE}
        # who (kernel UID and person), what, result, for every request; never data (journal)
        log.info("uid=%d identity=%s %s %s -> %d", uid, identity, method, path[:100], status)
        return status, data


class _Handler(socketserver.BaseRequestHandler):
    server: _Server

    def handle(self) -> None:
        sock: socket.socket = self.request
        bridge = self.server.bridge
        if not bridge.slots.acquire(blocking=False):
            self._send(503, {"error": "busy", "message": "bridge busy"})
            return
        try:
            uid = peer_uid(sock)
            sock.settimeout(READ_TIMEOUT)
            chunks: list[bytes] = []
            size = 0
            started = time.monotonic()
            while True:
                if time.monotonic() - started > READ_TIMEOUT:
                    raise TimeoutError
                data = sock.recv(65536)
                if not data:
                    break
                size += len(data)
                if size > MAX_REQUEST:
                    self._send(413, {"error": "too_large", "message": "request too large"})
                    return
                chunks.append(data)
            sock.settimeout(None)
            status, payload = bridge.handle(uid, b"".join(chunks))
            self._send(status, payload)
        except (TimeoutError, socket.timeout):
            self._send(408, {"error": "timeout", "message": "request not complete in time"})
        except Exception:  # noqa: BLE001 - one answer, never a traceback to the page
            log.exception("bridge request failed (uid=%s)", locals().get("uid", "?"))
            self._send(502, {"error": "bridge", "message": bridge.core.INTERNAL_MESSAGE})
        finally:
            bridge.slots.release()

    def _send(self, status: int, data: Any) -> None:
        try:
            self.request.sendall(json.dumps({"status": status, "data": data}).encode("utf-8"))
        except OSError:
            pass


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    bridge: Bridge


def _systemd_socket() -> socket.socket | None:
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        return None
    return socket.socket(fileno=3)


class JsonDirectory:
    """A fixed directory from a JSON file (tests of the bridge without an AD; root-only option)."""

    def __init__(self, path: str) -> None:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.users = {u["sAMAccountName"]: u for u in data.get("users", [])}
        self.projects = data.get("projects", {})

    def person(self, name: str) -> dict[str, Any] | None:
        return self.users.get(name)

    def school_users(self, school: str) -> list[dict[str, Any]]:
        return [u for u in self.users.values() if u.get("sophomorixSchoolname") == school]

    def project_groups(self, school: str, project: str) -> list[str]:
        return list(self.projects.get(project, []))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lmn-squid-activity-bridge")
    parser.add_argument(
        "--socket", default=None, help=f"bind here (default: systemd or {SOCKET_PATH})"
    )
    parser.add_argument(
        "--config", default=None, help="the connection file (default: the plugin's)"
    )
    parser.add_argument("--directory-json", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    core = _load_package()
    connections = importlib.import_module("lmn_squid.connections")
    store = connections.ConnectionStore(args.config or connections.CONFIG_PATH)
    if args.directory_json:
        directory = JsonDirectory(args.directory_json)
        service = core.ActivityService(store, lambda: directory)
    else:
        service = core.ActivityService(store)
    sock = None if args.socket else _systemd_socket()
    if sock is not None:
        server = _Server(SOCKET_PATH, _Handler, bind_and_activate=False)
        server.socket.close()
        server.socket = sock
    else:
        path = args.socket or SOCKET_PATH
        if os.path.exists(path):
            os.unlink(path)
        server = _Server(path, _Handler)
        os.chmod(path, 0o666)  # who may ask is decided per request (SO_PEERCRED)
    server.bridge = Bridge(service)
    log.info("lmn-squid activity bridge ready")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

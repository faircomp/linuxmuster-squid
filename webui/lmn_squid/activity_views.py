# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP endpoints of the activity view ("Internetnutzung", ADR-023) under
``/api/lmn/squid-activity/``: thin forwarders to the local bridge (``bridge.py``).

Every endpoint carries ``@authorize('lm:squid:activity')`` and, for state-changing methods, the
same-origin check of the management page. Everything else happens in the bridge (root,
socket-activated), for every role the same way: it learns the caller from the kernel
(SO_PEERCRED: a teacher's worker runs with the teacher's UID, an administrator's as root and
names the logged-in person), computes the scope from the AD, asks the proxies with their
tokens and returns only what the person may see. The WebUI worker never reads the tokens, never
starts threads (Ajenti forks its gevent workers after the plugins are imported, lab A6) and
never decides a scope itself. The socket is a cooperative gevent socket inside the worker.
"""

from __future__ import annotations

import json
import socket
from functools import wraps
from typing import Any, Callable

from aj.api.endpoint import EndpointReturn, endpoint
from aj.api.http import HttpPlugin, get, post
from aj.auth import authorize
from jadi import component

from .views import STATE_CHANGING, _body, check_same_origin

PERM_ACTIVITY = "lm:squid:activity"
PREFIX = r"/api/lmn/squid-activity"
SOCKET_PATH = "/run/linuxmuster-squid-webui/activity.sock"
VIEW_TIMEOUT = 15.0
EXPORT_TIMEOUT = 900.0
MAX_ANSWER = 64 * 1024 * 1024


def bridge_call(
    identity: str,
    method: str,
    path: str,
    query: dict[str, Any],
    body: dict[str, Any],
    timeout: float = VIEW_TIMEOUT,
    socket_path: str | None = None,
) -> tuple[int, Any]:
    """One request to the bridge: (status, data); a bridge that is not there is a 503."""
    request = json.dumps(
        {"v": 1, "identity": identity, "method": method, "path": path, "query": query, "body": body}
    ).encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path or SOCKET_PATH)
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        size = 0
        while True:
            data = sock.recv(65536)
            if not data:
                break
            size += len(data)
            if size > MAX_ANSWER:
                return 502, {"error": "bridge", "message": "answer too large"}
            chunks.append(data)
    except (FileNotFoundError, ConnectionRefusedError):
        return 503, {"error": "bridge_down", "message": "activity bridge not running"}
    except (socket.timeout, TimeoutError):
        return 504, {"error": "bridge_timeout", "message": "activity bridge did not answer"}
    except OSError as exc:
        return 503, {"error": "bridge_down", "message": str(exc)[:200]}
    finally:
        sock.close()
    try:
        answer = json.loads(b"".join(chunks).decode("utf-8"))
        return int(answer["status"]), answer["data"]
    except (ValueError, KeyError, TypeError):
        return 502, {"error": "bridge", "message": "unreadable answer"}


def forward(path: str, timeout: float = VIEW_TIMEOUT) -> Callable[..., Any]:
    """An endpoint that hands the request to the bridge (``path`` may use the URL's groups)."""

    def decorator(fx: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fx)
        def wrapper(self: Any, http_context: Any, **kwargs: Any) -> Any:
            method = str(getattr(http_context, "method", "GET")).upper()
            if method in STATE_CHANGING:
                check_same_origin(http_context)
            body = _body(http_context) if method in STATE_CHANGING else {}
            query = {str(k): str(v) for k, v in (http_context.query or {}).items()}
            identity = str(getattr(self.context, "identity", "") or "")
            status, data = self.call(identity, method, path.format(**kwargs), query, body, timeout)
            if status == 403 and isinstance(data, dict) and data.get("error") == "scope":
                # outside the caller's classes: 404, as for a person that does not exist for
                # them; Ajenti answers every 403 with an English "Security error" toast on top
                # of the page's own German message (cold check m1)
                status = 404
            if status >= 500 and status not in (502, 503, 504):
                # never a 500 to the page: Ajenti answers it with its English "server error"
                # dialog (lab B1); the page shows the bridge's German text instead
                status = 502
            if status != 200:
                raise EndpointReturn(status, data)
            return data

        return wrapper

    return decorator


@component(HttpPlugin)
class ActivityHandler(HttpPlugin):
    # Replaceable in tests: how a request reaches the bridge.
    call: Callable[..., tuple[int, Any]] = staticmethod(bridge_call)

    def __init__(self, context: Any) -> None:
        self.context = context

    @get(PREFIX + r"/scope")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("scope")
    def handle_scope(self, http_context: Any) -> Any:
        """What the person may look at: role, school, classes and projects (counts)."""

    @get(PREFIX + r"/group/(?P<kind>class|project)/(?P<name>[^/]+)/members")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("group/{kind}/{name}/members")
    def handle_members(self, http_context: Any, kind: str = "", name: str = "") -> Any:
        """The visible members of one class or project."""

    @get(PREFIX + r"/people")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("people")
    def handle_people(self, http_context: Any) -> Any:
        """Up to 10 people of the scope by login or name."""

    @post(PREFIX + r"/query/users")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("query/users")
    def handle_users(self, http_context: Any) -> Any:
        """The class list."""

    @post(PREFIX + r"/query/day")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("query/day")
    def handle_day(self, http_context: Any) -> Any:
        """One student's day."""

    @post(PREFIX + r"/query/timeline")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("query/timeline")
    def handle_timeline(self, http_context: Any) -> Any:
        """Heat map or a domain's minutes."""

    @post(PREFIX + r"/query/domains")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("query/domains")
    def handle_domains(self, http_context: Any) -> Any:
        """Top domains of a group or a user."""

    @post(PREFIX + r"/query/blocked")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("query/blocked")
    def handle_blocked(self, http_context: Any) -> Any:
        """Blocked attempts of a group."""

    @post(PREFIX + r"/query/search")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("query/search")
    def handle_search(self, http_context: Any) -> Any:
        """Who of the group was on a domain."""

    @post(PREFIX + r"/export")
    @authorize(PERM_ACTIVITY)
    @endpoint(api=True)
    @forward("export", timeout=EXPORT_TIMEOUT)
    def handle_export(self, http_context: Any) -> Any:
        """CSV for school and global administrators."""


def forget_instances(conn: str | None = None) -> None:
    """The management page changed settings: the bridge drops its cached instance lists (only a
    root worker, i.e. a global administrator's, may ask; best effort, the cache lasts 60 s)."""
    bridge_call("root", "POST", "admin/forget", {}, {"connection": conn or ""}, timeout=3.0)

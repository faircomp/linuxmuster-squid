# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Global administrators only: permissions.yml, the sidebar, and the server-side check."""

from __future__ import annotations

import yaml
from conftest import WEBUI, WebUI

from lmn_squid import main, views

PERMS = {p["id"] for p in main.Permissions().provide()}


def test_permissions_yml_grants_only_the_global_administrator() -> None:
    data = yaml.safe_load((WEBUI / "lmn_squid" / "permissions.yml").read_text())
    assert set(data) == set(WebUI.ROLES)
    expected_ids = PERMS | {"sidebar:view:" + main.URL}
    for role, entries in data.items():
        parsed = dict(e.split(": ") for e in entries)  # merge-permissions.py format
        assert set(parsed) == expected_ids, role
        want = "true" if role == "globaladministrator" else "false"
        assert set(parsed.values()) == {want}, role


def test_permission_provider_defaults_deny() -> None:
    assert PERMS == {views.PERM_LIST, views.PERM_CHANGE}
    assert all(p["default"] is False for p in main.Permissions().provide())


def routes() -> list[tuple[str, object]]:
    return [(n, f) for n, f in vars(views.Handler).items() if hasattr(f, "url_pattern")]


def test_every_endpoint_is_authorized_and_global_admin_only() -> None:
    found = routes()
    assert len(found) >= 20
    for name, fn in found:
        assert fn.url_pattern.pattern.startswith("^/api/lmn/squid/"), name  # type: ignore[attr-defined]
        assert getattr(fn, "permission_id", None) in PERMS, name
        assert getattr(fn, "global_admin_only", False), name
        # reading needs lm:squid:list, everything else lm:squid:change
        want = views.PERM_LIST if fn.method == "get" else views.PERM_CHANGE  # type: ignore[attr-defined]
        assert fn.permission_id == want, name  # type: ignore[attr-defined]


ENDPOINTS = [
    ("GET", "/api/lmn/squid/connections", None),
    ("POST", "/api/lmn/squid/connections", {"name": "x"}),
    ("PUT", "/api/lmn/squid/connections/a", {}),
    ("DELETE", "/api/lmn/squid/connections/a", None),
    ("GET", "/api/lmn/squid/a/test", None),
    ("GET", "/api/lmn/squid/a/overview", None),
    ("GET", "/api/lmn/squid/a/schema", None),
    ("POST", "/api/lmn/squid/a/update-all", None),
    ("POST", "/api/lmn/squid/a/reconcile", None),
    ("GET", "/api/lmn/squid/a/instances", None),
    ("POST", "/api/lmn/squid/a/instances", {}),
    ("GET", "/api/lmn/squid/a/instances/s-teachers", None),
    ("PATCH", "/api/lmn/squid/a/instances/s-teachers", {}),
    ("DELETE", "/api/lmn/squid/a/instances/s-teachers", None),
    ("POST", "/api/lmn/squid/a/instances/s-teachers/stop", None),
    ("POST", "/api/lmn/squid/a/instances/s-teachers/update", {}),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/status", None),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/logs", None),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/logs/access", None),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/noauth", None),
    ("POST", "/api/lmn/squid/a/instances/s-teachers/blocklist", {"domain": "x.org"}),
    ("DELETE", "/api/lmn/squid/a/instances/s-teachers/blocklist/.x.org", None),
    ("POST", "/api/lmn/squid/a/instances/s-teachers/blocklist/reload", None),
    ("GET", "/api/lmn/squid/site", None),
    ("POST", "/api/lmn/squid/setup/precheck", {}),
    ("POST", "/api/lmn/squid/setup/hostkey", {"ip": "10.0.0.5"}),
    ("POST", "/api/lmn/squid/setup/start", {"password": "x"}),
    ("GET", "/api/lmn/squid/jobs/0123456789abcdef", None),
    ("POST", "/api/lmn/squid/a/keytab", {}),
    ("GET", "/api/lmn/squid/a/catalog", None),
    ("POST", "/api/lmn/squid/a/catalog/update", None),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/filter", None),
    ("PUT", "/api/lmn/squid/a/instances/s-teachers/filter", {"categories": []}),
    ("GET", "/api/lmn/squid/a/catalog/custom", None),
    ("POST", "/api/lmn/squid/a/catalog/custom/categories", {"id": "own_x"}),
    ("DELETE", "/api/lmn/squid/a/catalog/custom/sources/own-x", None),
    ("GET", "/api/lmn/squid/a/catalog/custom/categories/own_x/domains", None),
    ("PUT", "/api/lmn/squid/a/catalog/custom/categories/own_x/domains", {"domains": []}),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/filter/lookup", None),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/filter/stats", None),
    ("GET", "/api/lmn/squid/a/instances/s-teachers/allowlist", None),
    ("POST", "/api/lmn/squid/filter/bulk", {"targets": []}),
]


def test_other_roles_get_403_everywhere(webui: WebUI) -> None:
    for role in WebUI.ROLES[1:]:
        webui.as_role(role)
        for method, path, body in ENDPOINTS:
            status, _ = webui.call(method, path, body)
            assert status == 403, (role, method, path)


def test_a_role_granted_the_permissions_by_hand_is_still_refused(webui: WebUI) -> None:
    """A school administrator whose role got lm:squid:* in the permissions editor: still 403."""
    for role in ("schooladministrator", "teacher"):
        webui.as_role(role, granted={views.PERM_LIST, views.PERM_CHANGE})
        for method, path, body in ENDPOINTS:
            status, data = webui.call(method, path, body)
            assert (status, data) == (403, "Forbidden"), (role, method, path)


def test_global_admin_without_the_permission_is_refused(webui: WebUI) -> None:
    """sophomorix-ui not run after the install: the LDAP permission is missing -> 403."""
    webui.as_role("globaladministrator", granted=set())
    assert webui.call("GET", "/api/lmn/squid/connections")[0] == 403


def test_global_admin_and_root_get_through(webui: WebUI) -> None:
    assert webui.call("GET", "/api/lmn/squid/connections") == (200, [])
    webui.as_root()
    assert webui.call("GET", "/api/lmn/squid/connections") == (200, [])


def test_no_session_is_refused(webui: WebUI) -> None:
    webui.as_role("globaladministrator", granted=set(), user="")
    webui.context.identity = None
    webui.context.profile = {}
    assert webui.call("GET", "/api/lmn/squid/connections")[0] in (401, 403)

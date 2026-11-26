# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The management routes are shared with the edulution plugin (manage_core.ROUTES): every one
of them must be an aj endpoint of the WebUI with the same method, path and permission, so the
two front ends cannot drift apart."""

from __future__ import annotations

import pytest

from lmn_squid import manage_core, views


@pytest.mark.parametrize("method,path,name,change", manage_core.ROUTES)
def test_every_shared_route_is_a_webui_endpoint(
    method: str, path: str, name: str, change: bool
) -> None:
    fn = views.Handler.__dict__.get(f"handle_{name}")
    assert fn is not None, f"views.Handler.handle_{name} missing"
    assert fn.method == method.lower()
    assert fn.url_pattern.pattern == f"^{views.PREFIX}{path}$"
    assert fn.permission_id == (views.PERM_CHANGE if change else views.PERM_LIST)
    assert getattr(fn, "global_admin_only", False) or getattr(
        fn.__wrapped__, "global_admin_only", False
    )


def test_route_lookup() -> None:
    svc = manage_core.ManageService(store=None)  # type: ignore[arg-type]
    assert svc.route("GET", "/a/instances/x/filter/lookup") == (
        "filter_lookup",
        False,
        {"conn": "a", "name": "x"},
    )
    assert svc.route("DELETE", "/a/instances/x/noauth/example.org")[0] == "list_remove"
    assert svc.route("POST", "/a/instances/x/noauth/reload")[0] == "list_reload"
    assert svc.route("GET", "/a/instances/x/logs/access")[2]["kind"] == "logs/access"
    assert svc.route("POST", "/connections/a") is None

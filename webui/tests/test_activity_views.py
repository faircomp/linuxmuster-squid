# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The activity log view (ADR-023) against a real control plane and a fake AD shaped like
linuxmusterTools' LMNLdapReader answers (/users/<name>, /rawusers, /projects/<cn>).

Scope: a teacher sees only students of their own classes and projects (also through a project's
member group), never teachers of the same class, never another school; a school administrator
their school; students and other roles nothing, also with the permission granted by hand; the
role is read from the AD, not from the session. The proxy gets exactly the allowed users list
and audits the query with the person.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import pytest
from conftest import SAME_ORIGIN, WebUI, control_plane, free_port, needs_openssl

from lmn_squid import activity_scope, activity_views

pytestmark = needs_openssl

TOKEN = "cp-token-0123456789abcdef0123456789"
PREFIX = "/api/lmn/squid-activity"


def _user(
    name: str,
    role: str,
    school: str = "default-school",
    classes: list[str] | None = None,
    projects: list[str] | None = None,
    display: str = "",
) -> dict[str, Any]:
    return {
        "sAMAccountName": name,
        "sophomorixRole": role,
        "sophomorixSchoolname": school,
        "schoolclasses": classes or [],
        "projects": projects or [],
        "displayName": display or name.upper(),
    }


USERS = [
    _user("global-admin", "globaladministrator", "global"),
    _user("pgmadmin", "schooladministrator"),
    _user("dslehr01", "teacher", classes=["5a"], projects=["p_robotik"]),
    _user("dslehr02", "teacher", classes=["6b"]),
    _user("dslehr03", "teacher", classes=["5a"]),  # a teacher in the same class: never shown
    _user("dslehr04", "teacher", classes=["students"]),  # a role group as "class": ignored
    _user("s5a1", "student", classes=["5a"]),
    _user("s5a2", "student", classes=["5a"]),
    _user("s6b1", "student", classes=["6b"]),
    _user("s7c1", "student", classes=["7c"]),  # in p_robotik through its member group 7c
    _user("sp1", "student", classes=["8d"], projects=["p_robotik"]),
    _user("dsstaff01", "staff"),
    _user("o5a1", "student", "one", classes=["5a"]),  # another school, same class name
    _user("onelehr", "teacher", "one", classes=["5a"]),
]


class FakeDirectory:
    def __init__(self) -> None:
        self.users = {u["sAMAccountName"]: dict(u) for u in USERS}
        self.calls: list[str] = []

    def person(self, name: str) -> dict[str, Any] | None:
        self.calls.append(f"person {name}")
        return self.users.get(name)

    def school_users(self, school: str) -> list[dict[str, Any]]:
        self.calls.append(f"school {school}")
        # the reader returns only entries below OU=<school>
        return [u for u in self.users.values() if u["sophomorixSchoolname"] == school]

    def project_groups(self, school: str, project: str) -> list[str]:
        return ["7c"] if project == "p_robotik" else []


@pytest.fixture
def ad(webui: WebUI) -> Iterator[FakeDirectory]:
    fake = FakeDirectory()
    activity_scope.CACHE.clear()
    webui.activity.directory_factory = lambda: fake  # type: ignore[method-assign]
    yield fake
    activity_scope.CACHE.clear()


@pytest.fixture
def cp(tmp_path: Path) -> Iterator[dict[str, Any]]:
    with control_plane(tmp_path / "cp", TOKEN) as info:
        yield info


def login(webui: WebUI, user: str, role: str, granted: set[str] | None = None) -> None:
    webui.as_role(role, granted=granted, user=user)
    activity_scope.CACHE.clear()


def setup_proxy(webui: WebUI, cp: dict[str, Any], seed: bool = True) -> int:
    """One proxy with default-school-students (log on) and data of every user; returns now."""
    login(webui, "global-admin", "globaladministrator")
    body = {"name": "proxy1", "url": cp["url"], "token": TOKEN, "fingerprint": cp["fingerprint"]}
    assert webui.call("POST", "/api/lmn/squid/connections", body)[0] == 200
    inst = {
        "school": "default-school",
        "role": "students",
        "ad_group": "students",
        "realm": "DEV.LMSCHULE.DE",
        "visible_hostname": "proxy.dev.lmschule.de",
        "keytab_secret": "proxy.keytab",
        "image": "ghcr.io/faircomp/linuxmuster-squid:test",
    }
    assert webui.call("POST", "/api/lmn/squid/proxy1/instances", inst)[0] == 200
    status, data = webui.call(
        "PUT",
        f"{PREFIX}/settings/proxy1/default-school-students",
        {"enabled": True, "privacy_confirmed": True, "retention_days": 7},
    )
    assert status == 200, data
    assert data["enabled"] and data["ack_by"] == "global-admin"
    now = int(time.time())
    if seed:
        from lmnsquid import activity

        settings = cp["settings"]
        spool = activity.ensure_spool(settings.activity_spool_dir, "default-school-students")
        lines = "".join(
            f"{now - 60} {u['sAMAccountName']}@DEV.LMSCHULE.DE site-{u['sAMAccountName']}.example "
            "200 TCP_TUNNEL 100 -\n"
            for u in USERS
        )
        lines += f"{now - 30} s5a1@DEV.LMSCHULE.DE bad.example 403 TCP_DENIED 10 porn\n"
        (spool / f"act-{now:010d}-aaaa0000-000001.log").write_text(lines)
        stored = cp["store"].get("default-school-students")
        activity.collect_instance(
            stored, settings.activity_dir, settings.activity_spool_dir, ZoneInfo("Europe/Berlin")
        )
    return now


def users_of(webui: WebUI, now: int, **extra: Any) -> tuple[int, Any]:
    return webui.call(
        "POST", f"{PREFIX}/query/users", {"since": now - 3600, "until": now + 60, **extra}
    )


def proxy_bodies(cp: dict[str, Any], path: str) -> list[str]:
    return [p for (_m, p, _a) in cp["recorder"].seen if p == path]


# ------------------------------------------------------------------------- scope


def test_teacher_sees_only_students_of_own_classes_and_projects(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "dslehr01", "teacher")
    status, info = webui.call("GET", f"{PREFIX}/scope")
    assert status == 200 and info["role"] == "teacher" and info["school"] == "default-school"
    groups = {(g["kind"], g["name"]): [m["user"] for m in g["members"]] for g in info["groups"]}
    assert groups == {("class", "5a"): ["s5a1", "s5a2"], ("project", "p_robotik"): ["s7c1", "sp1"]}
    assert info["can_export"] is False and info["is_global"] is False

    status, data = users_of(webui, now)
    assert status == 200, data
    assert sorted(u["user"] for u in data["users"]) == ["s5a1", "s5a2", "s7c1", "sp1"]
    status, data = users_of(webui, now, group={"kind": "class", "name": "5a"})
    assert sorted(u["user"] for u in data["users"]) == ["s5a1", "s5a2"]
    s5a1 = next(u for u in data["users"] if u["user"] == "s5a1")
    assert (s5a1["blocked"], s5a1["display"]) == (1, "S5A1")

    # the proxy audited it with the person and the class
    login(webui, "global-admin", "globaladministrator")
    status, audit = webui.call("GET", f"{PREFIX}/audit", query={"days": "1"})
    assert status == 200
    mine = [e for e in audit["entries"] if e["actor"] == "dslehr01"]
    assert mine[0]["scope"] == "class 5a" and mine[0]["users"] == ["s5a1", "s5a2"]
    assert mine[0]["role"] == "teacher"


def test_teacher_is_refused_outside_the_scope(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "dslehr01", "teacher")
    asked = len(cp["recorder"].seen)
    for body in (
        {"group": {"kind": "class", "name": "6b"}},
        {"group": {"kind": "class", "name": "students"}},
        {"school": "one"},
    ):
        assert users_of(webui, now, **body)[0] == 403, body
    for user in ("s6b1", "dslehr03", "o5a1", "pgmadmin"):
        status, _ = webui.call(
            "POST",
            f"{PREFIX}/query/timeline",
            {"user": user, "since": now - 3600, "until": now + 60},
        )
        assert status == 403, user
        status, _ = webui.call(
            "POST",
            f"{PREFIX}/query/domains",
            {"user": user, "since": now - 3600, "until": now + 60},
        )
        assert status == 403, user
    assert webui.call("POST", f"{PREFIX}/export", {"since": now - 60, "until": now})[0] == 403
    assert webui.call("GET", f"{PREFIX}/audit")[0] == 403
    assert webui.call("GET", f"{PREFIX}/settings")[0] == 403
    status, _ = webui.call(
        "PUT", f"{PREFIX}/settings/proxy1/default-school-students", {"enabled": False}
    )
    assert status == 403
    assert len(cp["recorder"].seen) == asked, "nothing reached a proxy"


def test_teacher_search_and_domains_stay_in_scope(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "dslehr01", "teacher")
    status, data = webui.call(
        "POST",
        f"{PREFIX}/query/search",
        {"domain": "example", "since": now - 3600, "until": now + 60},
    )
    assert status == 200
    assert sorted(u["user"] for u in data["users"]) == ["s5a1", "s5a2", "s7c1", "sp1"]
    status, data = webui.call(
        "POST", f"{PREFIX}/query/domains", {"since": now - 3600, "until": now + 60}
    )
    domains = {d["domain"] for d in data["domains"]}
    assert "site-dslehr03.example" not in domains and "site-s6b1.example" not in domains
    assert "bad.example" in domains
    status, data = webui.call(
        "POST",
        f"{PREFIX}/query/timeline",
        {"user": "s7c1", "since": now - 3600, "until": now + 60, "resolution": "minute"},
    )
    assert status == 200 and data["rows"][0]["domain"] == "site-s7c1.example"


def test_school_admin_sees_the_school_and_nothing_else(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "pgmadmin", "schooladministrator")
    status, data = users_of(webui, now)
    assert status == 200
    found = {u["user"] for u in data["users"]}
    assert "dslehr03" in found and "s6b1" in found and "pgmadmin" in found
    assert not found & {"o5a1", "onelehr", "global-admin"}
    assert users_of(webui, now, school="one")[0] == 403
    status, data = webui.call(
        "POST",
        f"{PREFIX}/export",
        {"since": now - 3600, "until": now + 60, "group": {"kind": "class", "name": "6b"}},
    )
    assert status == 200
    rows = data["csv"].strip().splitlines()
    # a school administrator sees every member of the class, teachers included
    assert rows[0].startswith("time,user,domain") and len(rows) == 3
    assert {r.split(",")[1] for r in rows[1:]} == {"s6b1", "dslehr02"}
    assert webui.call("GET", f"{PREFIX}/audit")[0] == 403


def test_students_and_other_roles_get_nothing(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp, seed=False)
    asked = len(cp["recorder"].seen)
    for user, role in (("s5a1", "student"), ("dsstaff01", "staff")):
        # also with the permission granted by hand
        login(webui, user, role, granted={activity_views.PERM_ACTIVITY})
        assert webui.call("GET", f"{PREFIX}/scope")[0] == 403
        assert users_of(webui, now)[0] == 403
        assert (
            webui.call(
                "POST", f"{PREFIX}/query/timeline", {"user": user, "since": now - 60, "until": now}
            )[0]
            == 403
        )
        # and without it, aj's authorize refuses first
        login(webui, user, role)
        assert webui.call("GET", f"{PREFIX}/scope")[0] == 403
    assert len(cp["recorder"].seen) == asked


def test_the_role_comes_from_the_ad_not_from_the_session(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp, seed=False)
    # a session that claims globaladministrator for a user the AD knows as a student
    login(webui, "s5a1", "globaladministrator")
    assert users_of(webui, now)[0] == 403
    # a teacher removed from a class loses it at once (cache cleared like after its ttl)
    login(webui, "dslehr01", "teacher")
    ad.users["dslehr01"]["schoolclasses"] = []
    ad.users["dslehr01"]["projects"] = []
    activity_scope.CACHE.clear()
    assert users_of(webui, now, group={"kind": "class", "name": "5a"})[0] == 403


def test_global_admin_all_schools_and_settings(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "global-admin", "globaladministrator")
    status, info = webui.call("GET", f"{PREFIX}/scope")
    assert info["is_global"] and info["schools"] == ["default-school"] and info["groups"] == []
    status, data = users_of(webui, now)
    assert len(data["users"]) == len(USERS)
    status, info = webui.call("GET", f"{PREFIX}/scope", query={"school": "default-school"})
    assert ("class", "5a") in {(g["kind"], g["name"]) for g in info["groups"]}
    status, settings = webui.call("GET", f"{PREFIX}/settings")
    inst = settings["servers"][0]["instances"][0]
    assert inst["enabled"] and inst["usage"]["days"] == 1
    # switching on again without the confirmation: the proxy refuses (422 passed on)
    path = f"{PREFIX}/settings/proxy1/default-school-students"
    assert webui.call("PUT", path, {"enabled": False, "delete_data": True})[0] == 200
    status, data = webui.call("PUT", path, {"enabled": True})
    assert status == 422 and "privacy notice" in str(data)
    webui.as_root()
    activity_scope.CACHE.clear()
    root_status, _ = webui.call("GET", f"{PREFIX}/settings")
    assert root_status == 200


def test_a_proxy_that_does_not_answer_does_not_block(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    body = {
        "name": "down",
        "url": f"https://127.0.0.1:{free_port()}",
        "token": TOKEN,
        "fingerprint": cp["fingerprint"],
    }
    assert webui.call("POST", "/api/lmn/squid/connections", body)[0] == 200
    login(webui, "dslehr01", "teacher")
    started = time.monotonic()
    status, data = users_of(webui, now)
    assert time.monotonic() - started < 8
    assert status == 200 and len(data["users"]) == 4
    assert [u["connection"] for u in data["unreachable"]] == ["down"]


def test_state_changing_requests_need_json_from_the_same_site(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp, seed=False)
    login(webui, "dslehr01", "teacher")
    body = {"since": now - 60, "until": now}
    form = {**SAME_ORIGIN, "CONTENT_TYPE": "text/plain"}
    assert webui.call("POST", f"{PREFIX}/query/users", body, env=form)[0] == 415
    evil = {**SAME_ORIGIN, "HTTP_ORIGIN": "https://evil.example"}
    assert webui.call("POST", f"{PREFIX}/query/users", body, env=evil)[0] == 403
    login(webui, "global-admin", "globaladministrator")
    path = f"{PREFIX}/settings/proxy1/default-school-students"
    assert webui.call("PUT", path, {"enabled": False}, env=evil)[0] == 403


def test_bad_input_is_a_readable_422(webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]) -> None:
    setup_proxy(webui, cp, seed=False)
    login(webui, "dslehr01", "teacher")
    assert webui.call("POST", f"{PREFIX}/query/users", {"since": 10, "until": 5})[0] == 422
    assert webui.call("POST", f"{PREFIX}/query/users", {"since": "x", "until": 5})[0] == 422
    assert (
        webui.call("POST", f"{PREFIX}/query/timeline", {"user": "../x", "since": 1, "until": 5})[0]
        == 422
    )
    assert (
        webui.call("POST", f"{PREFIX}/query/search", {"domain": "a b", "since": 1, "until": 5})[0]
        == 422
    )
    assert webui.call("GET", f"{PREFIX}/scope", query={"school": "../x"})[0] == 422


def test_every_activity_endpoint_needs_the_permission() -> None:
    routes = [f for f in vars(activity_views.ActivityHandler).values() if hasattr(f, "url_pattern")]
    assert len(routes) == 9
    for fn in routes:
        assert fn.url_pattern.pattern.startswith("^/api/lmn/squid-activity/")
        assert fn.permission_id == activity_views.PERM_ACTIVITY


def test_an_unreadable_ad_is_a_readable_503(webui: WebUI, ad: FakeDirectory) -> None:
    def broken(_school: str) -> list[dict[str, Any]]:
        raise activity_scope.DirectoryError("the AD could not be read (SERVER_DOWN)")

    ad.school_users = broken  # type: ignore[method-assign]
    login(webui, "dslehr01", "teacher")
    status, data = webui.call("GET", f"{PREFIX}/scope")
    assert status == 503 and "AD could not be read" in data["message"]


def test_ldap_directory_wraps_reader_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    reader = types.SimpleNamespace(get=lambda url, **kw: (_ for _ in ()).throw(ValueError("x")))
    pkg = types.ModuleType("linuxmusterTools.ldapconnector")
    pkg.LMNLdapReader = reader  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "linuxmusterTools", types.ModuleType("linuxmusterTools"))
    monkeypatch.setitem(sys.modules, "linuxmusterTools.ldapconnector", pkg)
    directory = activity_scope.LdapDirectory()
    with pytest.raises(activity_scope.DirectoryError):
        directory.person("dslehr01")
    reader.get = lambda url, **kw: {"sAMAccountName": "dslehr01", "sophomorixRole": "teacher"}
    assert directory.person("dslehr01")["sophomorixRole"] == "teacher"  # type: ignore[index]
    reader.get = lambda url, **kw: {"sophomorixMemberGroups": ["7c"], "sophomorixAdminGroups": []}
    assert directory.project_groups("default-school", "p_x") == ["7c"]

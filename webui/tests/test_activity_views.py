# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The activity log view (ADR-023) against a real control plane and a fake AD shaped like
linuxmusterTools' LMNLdapReader answers (/users/<name>, /rawusers, /projects/<cn>).

Scope: a teacher sees only students of their own classes (no projects, Kevin 2026-11-26); school
and global administrators also projects (also through a project's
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

import json

from lmn_squid import activity_core, activity_scope, activity_views, bridge

pytestmark = needs_openssl

TOKEN = "cp-token-0123456789abcdef0123456789"
# A request outside the caller's classes and projects: 404, so Ajenti adds no "Security
# error" toast to the page's own message (cold check m1); refusals by aj's permission stay 403.
SCOPE_REFUSED = 404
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


# As in the lab: the WebUI runs administrators' workers as root and teachers' and students'
# workers with their own UID; the bridge learns the UID from the kernel (here: from this map).
UIDS = {
    "dslehr01": 2001,
    "dslehr02": 2002,
    "dslehr03": 2003,
    "dslehr04": 2004,
    "s5a1": 3001,
    "s6b1": 3002,
    "dsstaff01": 4001,
    "onelehr": 2101,
}
NAMES = {uid: name for name, uid in UIDS.items()}


def use_bridge(webui: WebUI, fake: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Route the view through a real Bridge (identity from the UID, scope from the fake AD)."""
    lines: list[str] = []
    service = activity_core.ActivityService(webui.handler.store, lambda: fake, lines.append)
    br = bridge.Bridge(service)
    monkeypatch.setattr(bridge, "account_name", lambda uid: NAMES.get(uid))

    def call(
        identity: str,
        method: str,
        path: str,
        query: dict,
        body: dict,
        timeout: float = 15.0,
        socket_path: str | None = None,
    ) -> tuple[int, Any]:
        raw = json.dumps(
            {
                "v": 1,
                "identity": identity,
                "method": method,
                "path": path,
                "query": query,
                "body": body,
            }
        ).encode()
        return br.handle(UIDS.get(identity, 0), raw)

    webui.activity.call = call  # type: ignore[method-assign,assignment]
    return lines


@pytest.fixture
def ad(webui: WebUI, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDirectory]:
    fake = FakeDirectory()
    activity_scope.CACHE.clear()
    activity_core.forget_instances()
    fake.audit = use_bridge(webui, fake, monkeypatch)  # type: ignore[attr-defined]
    yield fake
    activity_scope.CACHE.clear()


@pytest.fixture
def cp(tmp_path: Path) -> Iterator[dict[str, Any]]:
    with control_plane(tmp_path / "cp", TOKEN) as info:
        yield info


def login(webui: WebUI, user: str, role: str, granted: set[str] | None = None) -> None:
    webui.as_role(role, granted=granted, user=user)
    activity_scope.CACHE.clear()


def members(webui: WebUI, kind: str, name: str, **query: str) -> list[str]:
    status, data = webui.call("GET", f"{PREFIX}/group/{kind}/{name}/members", query=query)
    assert status == 200, data
    return [m["user"] for m in data["members"]]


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
        "/api/lmn/squid/proxy1/instances/default-school-students/activity",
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


def test_teacher_sees_only_students_of_own_classes(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    """Kevin 2026-11-26 (scope "own classes" = a + b): a teacher sees the classes they are a
    member or admin of, no projects, also when they are in one (dslehr01 is in p_robotik)."""
    now = setup_proxy(webui, cp)
    login(webui, "dslehr01", "teacher")
    status, info = webui.call("GET", f"{PREFIX}/scope")
    assert status == 200 and info["role"] == "teacher" and info["school"] == "default-school"
    groups = {(g["kind"], g["name"]): g["count"] for g in info["groups"]}
    assert groups == {("class", "5a"): 2}, "no project in the overview"
    assert "members" not in info["groups"][0], "the start page loads no member lists"
    assert members(webui, "class", "5a") == ["s5a1", "s5a2"]
    # the teacher's own project: the same answer as any group outside the scope
    status, data = webui.call("GET", f"{PREFIX}/group/project/p_robotik/members")
    assert status == SCOPE_REFUSED and data["error"] == "scope", data
    assert members(webui, "class", "5a", teachers="1") == ["s5a1", "s5a2"], "never teachers"
    assert info["can_export"] is False and info["is_global"] is False

    status, data = users_of(webui, now)
    assert status == 200, data
    assert sorted(u["user"] for u in data["users"]) == ["s5a1", "s5a2"], "no project students"
    status, data = users_of(webui, now, group={"kind": "project", "name": "p_robotik"})
    assert status == SCOPE_REFUSED
    # a student reached only through the project (sp1, s7c1) is outside the scope
    day = time.strftime("%Y-%m-%d")
    for student in ("sp1", "s7c1"):
        status, data = webui.call("POST", f"{PREFIX}/query/day", {"user": student, "day": day})
        assert status == SCOPE_REFUSED, (student, data)
    status, data = users_of(webui, now, group={"kind": "class", "name": "5a"})
    assert sorted(u["user"] for u in data["users"]) == ["s5a1", "s5a2"]
    s5a1 = next(u for u in data["users"] if u["user"] == "s5a1")
    assert (s5a1["blocked"], s5a1["display"]) == (1, "S5A1")

    # the proxy audited it with the person and the class
    login(webui, "global-admin", "globaladministrator")
    status, audit = webui.call("GET", "/api/lmn/squid/proxy1/activity/audit", query={"days": "1"})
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
        assert users_of(webui, now, **body)[0] == SCOPE_REFUSED, body
    for user in ("s6b1", "dslehr03", "o5a1", "pgmadmin"):
        status, _ = webui.call(
            "POST",
            f"{PREFIX}/query/timeline",
            {"user": user, "since": now - 3600, "until": now + 60},
        )
        assert status == SCOPE_REFUSED, user
        status, _ = webui.call(
            "POST",
            f"{PREFIX}/query/domains",
            {"user": user, "since": now - 3600, "until": now + 60},
        )
        assert status == SCOPE_REFUSED, user
    assert (
        webui.call("POST", f"{PREFIX}/export", {"since": now - 60, "until": now})[0]
        == SCOPE_REFUSED
    )
    assert webui.call("GET", "/api/lmn/squid/proxy1/activity/audit")[0] == 403
    assert webui.call("GET", "/api/lmn/squid/proxy1/activity")[0] == 403
    status, _ = webui.call(
        "PUT",
        "/api/lmn/squid/proxy1/instances/default-school-students/activity",
        {"enabled": False},
    )
    assert status == 403
    assert webui.call("GET", f"{PREFIX}/group/class/6b/members")[0] == SCOPE_REFUSED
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
    assert sorted(u["user"] for u in data["users"]) == ["s5a1", "s5a2"]  # own class, no project
    status, data = webui.call(
        "POST", f"{PREFIX}/query/domains", {"since": now - 3600, "until": now + 60}
    )
    domains = {d["domain"] for d in data["domains"]}
    assert "site-dslehr03.example" not in domains and "site-s6b1.example" not in domains
    assert "bad.example" in domains
    status, data = webui.call(
        "POST",
        f"{PREFIX}/query/timeline",
        {"user": "s5a2", "since": now - 3600, "until": now + 60, "resolution": "minute"},
    )
    assert status == 200 and data["rows"][0]["domain"] == "site-s5a2.example"
    # s7c1 is reached only through the teacher's project: outside the scope now
    status, data = webui.call(
        "POST",
        f"{PREFIX}/query/timeline",
        {"user": "s7c1", "since": now - 3600, "until": now + 60, "resolution": "minute"},
    )
    assert status == SCOPE_REFUSED and data["error"] == "scope"


def test_a_project_named_like_a_class_does_not_open_the_class() -> None:
    """Cold check m1: class and project are matched apart. A project whose cn equals the
    teacher's class (5a) must not bring its members into the class, for a teacher and an
    administrator alike; the project itself still lists them for the administrator."""
    fake = FakeDirectory()
    fake.users["px1"] = _user("px1", "student", classes=["9y"], projects=["5a"])
    fake.users["px2"] = _user("px2", "student", classes=["9y"], projects=["5A"])
    activity_scope.CACHE.clear()
    try:
        teacher = activity_scope.scope_for("dslehr01", fake)
        assert "px1" not in teacher.users and "px2" not in teacher.users
        assert [m["user"] for m in teacher.group("class", "5a").members] == ["s5a1", "s5a2"]
        admin = activity_scope.scope_for("pgmadmin", fake)
        assert "px1" not in [m["user"] for m in admin.group("class", "5a").members]
        assert "px1" in [m["user"] for m in admin.group("project", "5a").members]
        # the member group of a project still counts (s7c1 through 7c)
        robotik = [m["user"] for m in admin.group("project", "p_robotik").members]
        assert "s7c1" in robotik and "sp1" in robotik
    finally:
        activity_scope.CACHE.clear()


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
    assert users_of(webui, now, school="one")[0] == SCOPE_REFUSED
    status, data = webui.call(
        "POST",
        f"{PREFIX}/export",
        {"since": now - 3600, "until": now + 60, "group": {"kind": "class", "name": "6b"}},
    )
    assert status == 200
    rows = data["csv"].strip().splitlines()
    # teachers of the class only on request (E3)
    assert rows[0].startswith("time,user,domain") and [r.split(",")[1] for r in rows[1:]] == [
        "s6b1"
    ]
    assert webui.call("GET", "/api/lmn/squid/proxy1/activity/audit")[0] == 403


def test_students_and_other_roles_get_nothing(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp, seed=False)
    asked = len(cp["recorder"].seen)
    for user, role in (("s5a1", "student"), ("dsstaff01", "staff")):
        # also with the permission granted by hand
        login(webui, user, role, granted={activity_views.PERM_ACTIVITY})
        assert webui.call("GET", f"{PREFIX}/scope")[0] == SCOPE_REFUSED
        assert users_of(webui, now)[0] == SCOPE_REFUSED
        assert (
            webui.call(
                "POST", f"{PREFIX}/query/timeline", {"user": user, "since": now - 60, "until": now}
            )[0]
            == SCOPE_REFUSED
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
    assert users_of(webui, now)[0] == SCOPE_REFUSED
    # a teacher removed from a class loses it at once (cache cleared like after its ttl)
    login(webui, "dslehr01", "teacher")
    ad.users["dslehr01"]["schoolclasses"] = []
    ad.users["dslehr01"]["projects"] = []
    activity_scope.CACHE.clear()
    assert users_of(webui, now, group={"kind": "class", "name": "5a"})[0] == SCOPE_REFUSED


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
    status, settings = webui.call("GET", "/api/lmn/squid/proxy1/activity")
    inst = settings["instances"][0]
    assert inst["enabled"] and inst["usage"]["days"] == 1
    # switching on again without the confirmation: the proxy refuses (422 passed on)
    assert (
        webui.call(
            "PUT",
            "/api/lmn/squid/proxy1/instances/default-school-students/activity",
            {"enabled": False, "delete_data": True},
        )[0]
        == 200
    )
    status, data = webui.call(
        "PUT", "/api/lmn/squid/proxy1/instances/default-school-students/activity", {"enabled": True}
    )
    assert status == 422 and "privacy notice" in str(data)
    webui.as_root()
    activity_scope.CACHE.clear()
    root_status, _ = webui.call("GET", "/api/lmn/squid/proxy1/activity")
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
    assert status == 200 and len(data["users"]) == 2  # 5a (no project)
    assert [(u["connection"], u["kind"]) for u in data["unreachable"]] == [("down", "unreachable")]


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
    assert (
        webui.call(
            "PUT",
            "/api/lmn/squid/proxy1/instances/default-school-students/activity",
            {"enabled": False},
            env=evil,
        )[0]
        == 403
    )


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
    assert len(routes) == 10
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


# ------------------------------------------------------------- round 2 (spec + lab findings)


def test_people_search_stays_in_the_scope_and_asks_no_proxy(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    setup_proxy(webui, cp, seed=False)
    login(webui, "dslehr01", "teacher")
    webui.call("GET", f"{PREFIX}/scope")  # warms the instance cache
    asked = len(cp["recorder"].seen)
    status, data = webui.call("GET", f"{PREFIX}/people", query={"q": "s"})
    assert (status, data) == (200, {"people": []}), "at least two characters"
    status, data = webui.call("GET", f"{PREFIX}/people", query={"q": "S5"})
    assert [p["user"] for p in data["people"]] == ["s5a1", "s5a2"]
    assert data["people"][0]["classes"] == ["5a"]
    for q in ("lehr", "s6b", "o5a"):
        assert webui.call("GET", f"{PREFIX}/people", query={"q": q})[1]["people"] == [], q
    assert len(cp["recorder"].seen) == asked, "no proxy request"


def test_teachers_in_a_class_only_on_request_for_admins(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "pgmadmin", "schooladministrator")
    assert members(webui, "class", "5a") == ["s5a1", "s5a2"]
    assert members(webui, "class", "5a", teachers="1") == ["dslehr01", "dslehr03", "s5a1", "s5a2"]
    group = {"kind": "class", "name": "5a"}
    found = {u["user"] for u in users_of(webui, now, group=group)[1]["users"]}
    assert found == {"s5a1", "s5a2"}
    found = {u["user"] for u in users_of(webui, now, group=group, teachers=True)[1]["users"]}
    assert found == {"s5a1", "s5a2", "dslehr01", "dslehr03"}
    # a teacher asking for teachers gets students only
    login(webui, "dslehr01", "teacher")
    found = {u["user"] for u in users_of(webui, now, group=group, teachers=True)[1]["users"]}
    assert found == {"s5a1", "s5a2"}


def test_student_day_merged_and_revalidated(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    import datetime

    now = setup_proxy(webui, cp)
    login(webui, "dslehr01", "teacher")
    day = datetime.datetime.fromtimestamp(now, ZoneInfo("Europe/Berlin")).date().isoformat()
    status, data = webui.call("POST", f"{PREFIX}/query/day", {"user": "s5a1", "day": day})
    assert status == 200, data
    assert data["display"] == "S5A1" and data["classes"] == ["5a"]
    assert data["totals"]["blocked"] == 1 and data["totals"]["domains"] == 2
    assert {d["domain"] for d in data["domains"]} == {"site-s5a1.example", "bad.example"}
    etags = data["etags"]
    assert etags["proxy1"]
    status, again = webui.call(
        "POST", f"{PREFIX}/query/day", {"user": "s5a1", "day": day, "etags": etags}
    )
    assert status == 200 and again["not_modified"] is True
    # the drill-down of one domain, and the heat map
    status, rows = webui.call(
        "POST",
        f"{PREFIX}/query/timeline",
        {
            "user": "s5a1",
            "since": now - 3600,
            "until": now + 60,
            "resolution": "minute",
            "domain": "bad.example",
        },
    )
    assert [r["domain"] for r in rows["rows"]] == ["bad.example"]
    # out of scope
    for user in ("s6b1", "dslehr03"):
        assert (
            webui.call("POST", f"{PREFIX}/query/day", {"user": user, "day": day})[0]
            == SCOPE_REFUSED
        )


def test_blocked_attempts_of_a_class(webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]) -> None:
    now = setup_proxy(webui, cp)
    login(webui, "dslehr01", "teacher")
    body = {"since": now - 3600, "until": now + 60, "group": {"kind": "class", "name": "5a"}}
    status, data = webui.call("POST", f"{PREFIX}/query/blocked", body)
    assert status == 200
    assert data["domains"] == [
        {"domain": "bad.example", "blocked": 1, "users": 1, "category": "porn"}
    ]


def test_limits_are_named_not_unreachable(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any]
) -> None:
    """Lab A2: a limit of the proxy was shown as "not reachable" and 422."""
    now = setup_proxy(webui, cp)
    login(webui, "global-admin", "globaladministrator")
    import lmnsquid.activity_query as aq

    old = aq.MAX_SEARCH_CANDIDATES
    aq.MAX_SEARCH_CANDIDATES = 1
    try:
        status, data = webui.call(
            "POST",
            f"{PREFIX}/query/search",
            {"since": now - 3600, "until": now + 60, "domain": "example"},
        )
    finally:
        aq.MAX_SEARCH_CANDIDATES = old
    assert status == 200
    (fail,) = data["unreachable"]
    assert (fail["kind"], fail["code"]) == ("limit", "too_many_hits")
    assert "too many hits" in fail["message"]


def test_export_is_refused_when_a_proxy_cannot_deliver(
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
    login(webui, "pgmadmin", "schooladministrator")
    status, data = webui.call("POST", f"{PREFIX}/export", {"since": now - 3600, "until": now + 60})
    assert status == 409 and data["error"] == "export_incomplete"
    assert data["unreachable"][0]["connection"] == "down"


def test_refusals_and_empty_scopes_are_audited(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lab A4: refused requests and those without a proxy request were in no log."""
    lines: list[str] = ad.audit  # type: ignore[attr-defined]
    now = setup_proxy(webui, cp, seed=False)
    login(webui, "dslehr02", "teacher")
    ad.users["dslehr02"]["schoolclasses"] = []
    activity_scope.CACHE.clear()
    assert users_of(webui, now)[1]["users"] == []
    assert (
        webui.call("POST", f"{PREFIX}/query/day", {"user": "s5a1", "day": "2026-11-25"})[0]
        == SCOPE_REFUSED
    )
    assert any("dslehr02" in ln and "empty scope" in ln for ln in lines), lines
    assert any("dslehr02" in ln and "refused" in ln and "query/day" in ln for ln in lines), lines
    login(webui, "dslehr01", "teacher")
    users_of(webui, now, group={"kind": "class", "name": "5a"})
    assert any("dslehr01" in ln and "class 5a" in ln for ln in lines)


def test_a_hanging_proxy_costs_at_most_the_deadline(
    webui: WebUI, ad: FakeDirectory, cp: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import threading

    now = setup_proxy(webui, cp)
    hang = socket.socket()
    hang.bind(("127.0.0.1", 0))
    hang.listen(5)
    port = hang.getsockname()[1]
    stop = threading.Event()

    def accept() -> None:
        held = []
        while not stop.is_set():
            try:
                hang.settimeout(0.2)
                held.append(hang.accept()[0])  # accept, never answer the TLS handshake
            except OSError:
                pass

    threading.Thread(target=accept, daemon=True).start()
    try:
        body = {
            "name": "hang",
            "url": f"https://127.0.0.1:{port}",
            "token": TOKEN,
            "fingerprint": cp["fingerprint"],
        }
        assert webui.call("POST", "/api/lmn/squid/connections", body)[0] == 200
        monkeypatch.setattr(activity_core, "DEADLINE", 1.0)
        login(webui, "dslehr01", "teacher")
        started = time.monotonic()
        status, data = users_of(webui, now)
        took = time.monotonic() - started
    finally:
        stop.set()
        hang.close()
    assert status == 200 and len(data["users"]) == 2  # 5a (no project)
    assert took < 2.5, took
    assert data["unreachable"][0]["connection"] == "hang"
    assert data["unreachable"][0]["kind"] in ("timeout", "unreachable")
    assert set(data["timing"]["proxies"]) == {"proxy1"}


def test_scope_of_a_large_school_is_fast_and_small(
    webui: WebUI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fake AD: 1000 users, 40 classes, 20 projects; /scope without LDAP < 50 ms, < 20 KB."""
    import json as jsonlib

    fake = FakeDirectory()
    fake.users = {"pgmadmin": _user("pgmadmin", "schooladministrator")}
    for i in range(1000):
        fake.users[f"s{i:04d}"] = _user(
            f"s{i:04d}", "student", classes=[f"k{i % 40:02d}"], projects=[f"p{i % 20:02d}"]
        )
    activity_scope.CACHE.clear()
    use_bridge(webui, fake, monkeypatch)
    login(webui, "pgmadmin", "schooladministrator")
    status, info = webui.call("GET", f"{PREFIX}/scope")  # cold: builds the scope
    assert status == 200 and len(info["groups"]) == 60
    started = time.monotonic()
    for _ in range(10):
        webui.call("GET", f"{PREFIX}/scope")
    warm_ms = (time.monotonic() - started) * 100
    assert warm_ms < 50, warm_ms
    assert len(jsonlib.dumps(info)) < 20_000
    started = time.monotonic()
    status, data = webui.call("GET", f"{PREFIX}/people", query={"q": "s09"})
    assert status == 200 and len(data["people"]) == 10
    assert (time.monotonic() - started) * 1000 < 50

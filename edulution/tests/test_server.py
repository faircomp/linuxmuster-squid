# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The plugin's HTTP server end to end: identity, roles, CSRF, scope, secrets, and the
management routes against a real control plane."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import configure, control_plane, needs_openssl

API = "/api/lmn/squid"
ACT = "/api/lmn/squid-activity"
CP_TOKEN = "cp-token-0123456789abcdef0123456789"


# ------------------------------------------------------------------ identity (auth.py)
def test_without_x_auth_user_nothing_is_answered(app: dict[str, Any]) -> None:
    """Reached past Traefik (no header): 401, the token alone is not enough."""
    c = app["client"]
    status, data = c.call("GET", API + "/connections", token="tok-global", user="")
    assert status == 401 and data["error"] == "auth"


def test_forged_header_without_a_matching_token_is_refused(app: dict[str, Any]) -> None:
    """A container on edulution's network can send any X-Auth-User; it has no token of that
    person: the plugin's own check with edu-api refuses it."""
    c = app["client"]
    assert c.call("GET", API + "/connections", token=None, user="global-admin")[0] == 401
    assert c.call("GET", API + "/connections", token="forged", user="global-admin")[0] == 401
    # a student's own valid token with the global admin's name in the header
    status, data = c.call("GET", API + "/connections", token="tok-student", user="global-admin")
    assert status == 401 and "selben Person" in data["message"]


def test_root_and_odd_names_are_refused(app: dict[str, Any]) -> None:
    c = app["client"]
    assert c.call("GET", API + "/whoami", token="tok-global", user="root")[0] == 401
    assert c.call("GET", API + "/whoami", token="tok-global", user="a b")[0] == 401


def test_token_from_bearer_header_and_cookie_and_cache(app: dict[str, Any]) -> None:
    c = app["client"]
    assert c.call("GET", API + "/whoami", cookie=False)[0] == 200
    assert c.call("GET", API + "/whoami")[0] == 200
    assert c.call("GET", API + "/whoami")[0] == 200
    assert app["probe"].calls == 1  # cached by the token's hash for 30 s


def test_url_encoded_user_header(app: dict[str, Any]) -> None:
    status, data = app["client"].call("GET", API + "/whoami", user="global%2Dadmin")
    assert status == 200 and data["user"] == "global-admin"


# ------------------------------------------------------------------ roles
@pytest.mark.parametrize("token", ["tok-pgm", "tok-lehr01", "tok-student"])
def test_management_is_global_admins_only(app: dict[str, Any], token: str) -> None:
    c = app["client"]
    for method, path in (
        ("GET", "/connections"),
        ("GET", "/settings"),
        ("POST", "/connections"),
        ("GET", "/jobs"),
        ("POST", "/dc/hostkey"),
        ("PUT", "/settings"),
        ("GET", "/x/overview"),
    ):
        status, data = c.call(method, API + path, token=token)
        assert status == 403 and data["error"] == "role", (method, path)


def test_ad_role_overrides_a_stale_session_group(app: dict[str, Any]) -> None:
    """The session says global admin, the AD (configured) says teacher: refused."""
    configure(app["settings"])
    app["dir"]._entry  # noqa: B018 - the fake reads USERS
    import conftest

    conftest.TOKENS["tok-stale"] = ("dslehr01", {"role-globaladministrator"})
    try:
        status, data = app["client"].call("GET", API + "/connections", token="tok-stale")
        assert status == 403 and "laut AD" in data["message"]
    finally:
        del conftest.TOKENS["tok-stale"]


def test_whoami(app: dict[str, Any]) -> None:
    c = app["client"]
    status, data = c.call("GET", API + "/whoami")
    assert status == 200 and data["manage"] is True and data["activity"] is False  # no AD yet
    configure(app["settings"])
    assert c.call("GET", API + "/whoami")[1]["activity"] is True
    me = c.call("GET", API + "/whoami", token="tok-student")[1]
    assert me["manage"] is False and me["activity"] is False and me["role"] == "student"


# ------------------------------------------------------------------ CSRF
def test_state_changing_requests_need_json_and_same_origin(app: dict[str, Any]) -> None:
    c = app["client"]
    body = {"name": "a", "url": "https://10.0.0.2:8443", "token": "x" * 32}
    status, data = c.call(
        "POST", API + "/connections", body, headers={"Content-Type": "text/plain"}
    )
    assert status == 415
    status, data = c.call(
        "POST", API + "/connections", body, headers={"Origin": "https://evil.example"}
    )
    assert status == 403 and data["error"] == "origin"
    status, data = c.call("POST", API + "/connections", body, headers={"Origin": None})
    assert status == 403 and "without Origin" in data["message"]
    status, _ = c.call(
        "POST",
        API + "/connections",
        body,
        headers={"Origin": None, "Referer": "https://evil.example/x"},
    )
    assert status == 403
    # the activity view's queries are POSTs too
    status, _ = c.call("POST", ACT + "/query/users", {}, headers={"Origin": "https://evil.example"})
    assert status == 403
    # same origin, the Referer alone is enough
    status, _ = c.call(
        "POST", API + "/connections", body, headers={"Origin": None, "Referer": c.ORIGIN + "/x"}
    )
    assert status != 403


def test_get_is_never_state_changing(app: dict[str, Any]) -> None:
    """No route changes anything on GET (a cross-site <img> could send one)."""
    from lmn_squid import manage_core
    from lmnsquid_edu import server

    assert all(name.endswith(("_get", "s", "test", "overview", "schema", "status", "logs",
                              "catalog", "lookup", "stats", "activity", "audit"))
               for m, _, name, change in manage_core.ROUTES if m == "GET")  # fmt: skip
    assert all(not change for m, _, _, change in manage_core.ROUTES if m == "GET")
    assert {n for m, _, n in server.EDU_ROUTES if m == "GET"} == {
        "whoami", "settings_get", "site", "jobs_list", "job",
    }  # fmt: skip


# ------------------------------------------------------------------ settings and secrets
def test_settings_password_is_write_only(app: dict[str, Any]) -> None:
    c = app["client"]
    status, data = c.call(
        "PUT",
        API + "/settings",
        {
            "dc_host": "10.0.0.1",
            "ldap_url": "ldaps://10.0.0.1",
            "base_dn": "DC=dev,DC=lmschule,DC=de",
            "bind_dn": "CN=x,OU=Management,OU=GLOBAL,DC=dev,DC=lmschule,DC=de",
            "password": "very-secret-bind-pw",
            "ldap_fingerprint": "AB:" * 31 + "AB",
        },
    )
    assert status == 200 and data["password_set"] and data["configured"]
    status, data = c.call("PUT", API + "/settings", {"timezone": "Europe/Berlin", "password": ""})
    assert status == 200 and data["password_set"]  # empty keeps it
    assert app["settings"].load().bind_password == "very-secret-bind-pw"
    status, data = c.call("PUT", API + "/settings", {"ldap_url": "ldap://10.0.0.1"})
    assert status == 422 and data["field"] == "ldap_url"  # never in clear
    assert all("very-secret-bind-pw" not in seen for seen in c.seen)
    mode = Path(app["settings"].path).stat().st_mode & 0o777
    assert mode == 0o600


def test_another_ldap_server_needs_its_certificate_confirmed_again(app: dict[str, Any]) -> None:
    configure(app["settings"])
    c = app["client"]
    status, data = c.call("PUT", API + "/settings", {"ldap_url": "ldaps://10.0.0.9"})
    assert status == 200 and data["ldap_fingerprint"] == "" and not data["configured"]


def test_dc_actions_need_a_confirmed_host_key(app: dict[str, Any]) -> None:
    configure(app["settings"])
    c = app["client"]
    status, data = c.call(
        "POST",
        API + "/setup/precheck",
        {"school": "default-school", "fqdn": "p.dev.lmschule.de", "ip": "10.0.0.5",
         "dc": {"user": "root", "password": "pw", "fingerprint": "SHA256:x"}},
    )  # fmt: skip
    assert status == 409 and data["error"] == "dc_hostkey"
    status, data = c.call("POST", API + "/a/keytab", {"dc": {"user": "root", "password": "pw"}})
    assert status == 404  # no such connection, before anything else


def test_dc_hostkey_needs_settings(app: dict[str, Any]) -> None:
    status, data = app["client"].call("POST", API + "/dc/hostkey", {})
    assert status == 409 and data["error"] == "settings"


# ------------------------------------------------------------------ against a real control plane
@needs_openssl
def test_management_through_the_plugin(app: dict[str, Any], tmp_path: Path) -> None:
    c = app["client"]
    with control_plane(tmp_path / "cp", CP_TOKEN) as cp:
        status, conn = c.call(
            "POST",
            API + "/connections",
            {"name": "lab", "url": cp["url"], "token": CP_TOKEN, "fingerprint": cp["fingerprint"],
             "schools": ["default-school"], "display_name": "Lab-Proxy"},
        )  # fmt: skip
        assert status == 200 and conn["token_set"] is True and "token" not in conn
        status, data = c.call("GET", API + "/lab/test")
        assert status == 200 and data["version"]
        status, inst = c.call(
            "POST",
            API + "/lab/instances",
            {"school": "default-school", "role": "students", "ad_group": "students",
             "realm": "DEV.LMSCHULE.DE", "visible_hostname": "proxy.dev.lmschule.de",
             "keytab_secret": "proxy.keytab", "image": "x/y:1"},
        )  # fmt: skip
        assert status == 200, inst
        name = "default-school-students"
        status, data = c.call("GET", API + "/lab/overview")
        assert status == 200 and [i["name"] for i in data["instances"]] == [name]
        for kind in ("blocklist", "noauth", "allowlist"):
            assert (
                c.call("POST", API + f"/lab/instances/{name}/{kind}", {"domain": "ex.org"})[0]
                == 200
            )
            status, data = c.call("GET", API + f"/lab/instances/{name}/{kind}")
            assert status == 200 and "ex.org" in str(data)
            assert c.call("DELETE", API + f"/lab/instances/{name}/{kind}/ex.org")[0] == 200
        status, data = c.call(
            "PUT", API + f"/lab/instances/{name}/filter", {"categories": [], "x": 1}
        )
        assert status == 200, data
        status, data = c.call(
            "POST",
            API + "/filter/bulk",
            {"targets": [{"conn": "lab", "name": name}, {"conn": "nope", "name": name}],
             "settings": {"categories": []}},
        )  # fmt: skip
        assert status == 200 and [r["ok"] for r in data["results"]] == [True, False]
        for action in ("restart", "stop", "start"):
            assert c.call("POST", API + f"/lab/instances/{name}/{action}")[0] == 200
        status, data = c.call("GET", API + f"/lab/instances/{name}/logs?tail=10")
        assert status == 200 and "logs" in data
        assert c.call("GET", API + f"/lab/instances/{name}/logs?tail=abc")[1]["field"] == "tail"
        assert c.call("POST", API + "/lab/reconcile")[0] == 200
        status, data = c.call("PUT", API + f"/lab/instances/{name}/activity",
                              {"enabled": True, "privacy_confirmed": True, "retention_days": 7})  # fmt: skip
        assert status == 200, data
        inst_def = cp["store"].get(name)
        assert inst_def.activity_ack_by == "global-admin"  # the checked identity, not the browser's
        status, data = c.call("GET", API + "/lab/activity/audit")
        assert status == 200
        # an unknown connection is 404, never another server
        assert c.call("GET", API + "/other/overview")[0] == 404
        # a bad instance name never reaches the API
        assert c.call("GET", API + "/lab/instances/..%2F..%2Fetc/status")[0] in (404, 422)
        assert c.call("DELETE", API + f"/lab/instances/{name}", {})[0] == 200
        status, data = c.call("DELETE", API + "/connections/lab", {})
        assert status == 200 and data == {"removed": "lab"}
    assert all(CP_TOKEN not in seen for seen in c.seen), "the proxy token reached the browser"


@needs_openssl
def test_activity_scope_for_every_role(app: dict[str, Any], tmp_path: Path) -> None:
    """Scope from the AD (fake directory with linuxmusterTools' shapes) for every role; only
    the users of the scope go to the proxy, which audits the read with the checked identity."""
    from lmnsquid import activity
    from lmnsquid.models import Instance

    configure(app["settings"])
    c = app["client"]
    with control_plane(tmp_path / "cp", CP_TOKEN) as cp:
        inst = Instance(
            school="default-school", role="students", ad_group="students",
            realm="DEV.LMSCHULE.DE", visible_hostname="proxy.dev.lmschule.de",
            keytab_secret="proxy.keytab", image="x/y:1", activity_log_enabled=True,
            activity_ack_by="it", activity_ack_at="now",
        )  # fmt: skip
        cp["store"].put(inst)
        cp["docker"].ensure_running(inst)
        settings = cp["settings"]
        now = int(time.time())
        spool = activity.ensure_spool(settings.activity_spool_dir, inst.name)
        lines = "".join(
            f"{now - 120} {u}@DEV.LMSCHULE.DE site-{u}.example 200 TCP_TUNNEL 100 -\n"
            for u in ("dstest01", "s5a2", "dsextra01", "s7c1", "otherlehr")
        )
        (spool / f"act-{now:010d}-it000000-000001.log").write_text(lines)
        activity.collect_instance(
            inst, settings.activity_dir, settings.activity_spool_dir, ZoneInfo("Europe/Berlin")
        )
        assert c.call(
            "POST", API + "/connections",
            {"name": "lab", "url": cp["url"], "token": CP_TOKEN, "fingerprint": cp["fingerprint"],
             "schools": ["default-school"]},
        )[0] == 200  # fmt: skip
        span = {"since": now - 3600, "until": now + 60}

        def users(token: str, **extra: Any) -> tuple[int, Any]:
            return c.call("POST", ACT + "/query/users", {**span, **extra}, token=token)

        # teacher: only students of their own classes, no projects (Kevin 2026-11-26), also
        # when they are in one (dslehr01 is in p_robotik, whose member group 7c holds s7c1)
        status, scope = c.call("GET", ACT + "/scope", token="tok-lehr01")
        assert status == 200, scope
        assert [(g["kind"], g["name"]) for g in scope["groups"]] == [("class", "5a")]
        status, data = users("tok-lehr01")
        assert status == 200, data
        seen = {row["user"] for row in data["users"]}
        assert seen == {"dstest01", "s5a2"}, seen
        status, data = c.call("GET", ACT + "/group/project/p_robotik/members", token="tok-lehr01")
        assert status == 404 and data["error"] == "scope"
        day = time.strftime("%Y-%m-%d")
        status, data = c.call(
            "POST", ACT + "/query/day", {"user": "s7c1", "day": day}, token="tok-lehr01"
        )
        assert status == 404 and data["error"] == "scope"
        # the school administrator keeps the projects
        status, scope = c.call("GET", ACT + "/scope", token="tok-pgm")
        assert ("project", "p_robotik") in [(g["kind"], g["name"]) for g in scope["groups"]]
        # a class the teacher is not in: 404 like a person that does not exist for them
        status, data = c.call("GET", ACT + "/group/class/6b/members", token="tok-lehr01")
        assert status == 404 and data["error"] == "scope"
        # a teacher without classes sees nobody
        status, data = users("tok-lehr02")
        assert status == 200 and data["users"] == []
        # school administrator: the school (other schools never)
        status, data = users("tok-pgm", show_teachers=True)
        assert status == 200
        seen = {row["user"] for row in data["users"]}
        assert {"dstest01", "dsextra01", "s7c1", "otherlehr"} <= seen and "fremd1" not in seen
        # students: 403 before anything is asked
        for token in ("tok-student", "tok-extra"):
            status, data = c.call("GET", ACT + "/scope", token=token)
            assert status == 403 and data["error"] == "role", data
            assert users(token)[0] == 403
        # the proxy audited the reads with the identity the plugin checked
        audit = c.call("GET", API + "/lab/activity/audit")[1]
        actors = {e.get("actor") for e in audit.get("entries", [])}
        assert {"dslehr01", "pgmadmin"} <= actors and "dstest01" not in actors
    assert all(CP_TOKEN not in seen for seen in c.seen)


def test_pages_and_static_files(app: dict[str, Any]) -> None:
    """Pages are served with the CSP; nothing outside the static directory."""
    from http.client import HTTPConnection

    port = app["client"].port

    def get(path: str) -> tuple[int, dict[str, str], bytes]:
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", path)
        res = conn.getresponse()
        return res.status, dict(res.getheaders()), res.read()

    status, headers, _ = get("/healthz")
    assert status == 200
    status, headers, _ = get("/static/../lmnsquid_edu/server.py")
    assert status == 404
    status, headers, _ = get("/static/%2e%2e/app/lmnsquid_edu/server.py")
    assert status == 404
    status, headers, _ = get("/manage")
    assert status == 302 and headers["Location"] == "/manage/"
    status, headers, body = get("/manage/")
    if status == 200:  # the pages exist once edulution/static is there
        assert "script-src 'self'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("outcome", ["failed", "ok"])
def test_keytab_answers_a_wrong_dc_login_at_once(app: dict[str, Any], outcome: str) -> None:
    """Recheck finding 3: the job logs in to the DC first; the route waits for that and
    answers a refused login with 409 dc_auth (German), in the job's own session."""
    import time as _time

    from lmn_squid import jobs
    from lmnsquid_edu import dc

    configure(app["settings"])
    app["store"].add({"name": "lab", "url": "https://10.0.0.5:8443", "token": "t" * 32,
                      "fingerprint": "ab" * 32, "fqdn": "proxy.dev.lmschule.de"})  # fmt: skip
    job_dir = app["app"].job_dir

    def spawn(kind: str, target: str, steps: Any, payload: dict[str, Any], **kw: Any) -> str:
        assert payload["dc"]["password"] == "pw"  # the login goes to the job, on stdin
        job = jobs.create(kind, target, steps, job_dir, locks=kw.get("locks"))
        _time.sleep(0.3)  # the runner logs in
        state = jobs.load(job, job_dir)
        assert state is not None
        state["result"] = {
            "dc_login": outcome,
            "dc_message": "SSH-Anmeldung am Schulserver: falsch",
        }
        jobs._write(Path(job_dir) / f"{job}.json", state)
        return job

    app["app"].spawn = spawn
    dc._HOSTKEYS["10.0.0.1"] = (_time.monotonic(), {"keytype": "ssh-ed25519", "key": "AAAA",
                                                    "fingerprint": "SHA256:x"})  # fmt: skip
    status, data = app["client"].call(
        "POST", API + "/lab/keytab",
        {"fqdn": "proxy.dev.lmschule.de", "dc": {"user": "root", "password": "pw", "fingerprint": "SHA256:x"}},
    )  # fmt: skip
    if outcome == "failed":
        assert status == 409 and data["error"] == "dc_auth" and "Schulserver" in data["message"]
        assert data["job"]
    else:
        assert status == 200 and data["job"]


def test_pages_get_a_fresh_style_nonce_and_their_assets(
    app: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ui-kit pages (ADR-024, revised): each page answer carries one fresh nonce in its
    <meta> and in style-src of its CSP; never in script-src. Assets are served relative to
    the page (vite base './'), nothing outside the static directory."""
    import re
    from http.client import HTTPConnection

    from lmnsquid_edu import server

    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "manage.html").write_text('<meta property="csp-nonce" content="__CSP_NONCE__">')
    (static / "activity.html").write_text("<p>activity</p>")
    (static / "assets" / "manage-x.js").write_text("console.log(1)")
    (tmp_path / "secret.txt").write_text("no")
    monkeypatch.setattr(server, "STATIC_DIR", static)
    port = app["client"].port

    def get(path: str) -> tuple[int, dict[str, str], str]:
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", path)
        res = conn.getresponse()
        return res.status, dict(res.getheaders()), res.read().decode()

    nonces = []
    for _ in range(2):
        status, headers, body = get("/manage/")
        nonce = re.search(r'content="([^"]+)"', body).group(1)  # type: ignore[union-attr]
        csp = headers["Content-Security-Policy"]
        assert status == 200 and f"style-src 'self' 'nonce-{nonce}'" in csp
        assert "script-src 'self';" in csp and "unsafe" not in csp
        nonces.append(nonce)
    assert nonces[0] != nonces[1] and "__CSP_NONCE__" not in nonces
    status, headers, body = get("/manage/assets/manage-x.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript")
    assert "nonce-" not in headers["Content-Security-Policy"]
    assert get("/activity/assets/manage-x.js")[0] == 200
    assert get("/manage/assets/../../secret.txt")[0] == 404
    assert get("/manage/assets/%2e%2e/%2e%2e/secret.txt")[0] == 404

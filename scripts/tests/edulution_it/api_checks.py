# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The header contract through a real Traefik and past it, then the plugin's setup over its
own API (directory settings with the pinned LDAPS certificate, a connection to the control
plane) as the browser test needs it. Exit code = failed checks."""

import json
import os
import ssl
import sys
import urllib.error
import urllib.request

EDU = "https://edu.example"  # Traefik
DIRECT = "http://edulution-plugin-lmn-squid:8080"  # past Traefik (another container)
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
FAILS: list[str] = []


def call(base, method, path, token=None, body=None, headers=None):
    h = {"Origin": base} if method != "GET" else {}
    if token:
        h["Cookie"] = f"authToken={token}"
    data = None
    if body is not None or method != "GET":
        data = json.dumps(body or {}).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=60) as res:
            raw = res.read()
            return res.status, json.loads(raw) if raw[:1] in (b"{", b"[") else raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def check(label, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + label + ("" if ok else f": {detail}"))
    if not ok:
        FAILS.append(label)


API = "/plugin/lmn-squid/api/lmn/squid"
ACT = "/plugin/lmn-squid/api/lmn/squid-activity"

# 1. Traefik's forwardAuth: no session, no way in (not even to the pages)
status, _ = call(EDU, "GET", "/plugin/lmn-squid/manage/")
check("Traefik: page without login is 401", status == 401, status)
status, _ = call(EDU, "GET", API + "/whoami", headers={"X-Auth-User": "global-admin"})
check("Traefik: forged X-Auth-User without session is 401", status == 401, status)
status, data = call(
    EDU,
    "GET",
    API + "/whoami",
    token="tok-dstest01",
    headers={"X-Auth-User": "global-admin"},
)
check(
    "Traefik overwrites a forged X-Auth-User with the session's user",
    status == 200 and data.get("user") == "dstest01",
    (status, data),
)
status, data = call(
    EDU,
    "GET",
    API + "/connections",
    token="tok-dstest01",
    headers={"X-Auth-User": "global-admin"},
)
check("student with forged header: management 403", status == 403, (status, data))
status, _ = call(EDU, "GET", "/plugin/lmn-squid/manage/", token="tok-dslehr01")
check("Traefik: page with login is 200", status == 200, status)
status, _ = call(EDU, "GET", "/plugin/lmn-squidx/manage/", token="tok-global-admin")
check("route matches /plugin/lmn-squid/ only", status == 404, status)

# 2. past Traefik (a container on the same network): the header alone gets nothing
status, data = call(
    DIRECT,
    "GET",
    API[len("/plugin/lmn-squid") :] + "/whoami",
    headers={"X-Auth-User": "global-admin"},
)
check("direct: X-Auth-User without token is 401", status == 401, (status, data))
status, data = call(
    DIRECT,
    "GET",
    API[len("/plugin/lmn-squid") :] + "/connections",
    token="tok-dstest01",
    headers={"X-Auth-User": "global-admin"},
)
check(
    "direct: a student's token with the admin's name is 401",
    status == 401,
    (status, data),
)

# 3. CSRF through Traefik
status, data = call(
    EDU,
    "PUT",
    API + "/settings",
    token="tok-global-admin",
    body={"timezone": "Europe/Berlin"},
    headers={"Origin": "https://evil.example"},
)
check(
    "foreign Origin refused",
    status == 403 and data.get("error") == "origin",
    (status, data),
)
status, data = call(
    EDU,
    "PUT",
    API + "/settings",
    token="tok-global-admin",
    body={"timezone": "Europe/Berlin"},
    headers={"Content-Type": "text/plain"},
)
check("text/plain refused", status == 415, (status, data))

# 4. set the plugin up through its own API, like the global admin in the settings page
status, cert = call(
    EDU,
    "POST",
    API + "/settings/ldap-cert",
    token="tok-global-admin",
    body={"ldap_url": "ldaps://ldap:636"},
)
check(
    "LDAPS certificate fetched",
    status == 200 and cert.get("fingerprint") == os.environ["LDAP_FP"],
    (status, cert),
)
status, data = call(
    EDU,
    "PUT",
    API + "/settings",
    token="tok-global-admin",
    body={
        "dc_host": "10.0.0.1",
        "ldap_url": "ldaps://ldap:636",
        "base_dn": "DC=dev,DC=lmschule,DC=de",
        "bind_dn": "CN=edulutionui-binduser,OU=Management,OU=GLOBAL,DC=dev,DC=lmschule,DC=de",
        "password": "bind-pw-0815",
        "ldap_fingerprint": os.environ["LDAP_FP"],
        "timezone": "Europe/Berlin",
    },
)
check(
    "settings saved",
    status == 200 and data.get("configured") and "bind-pw" not in json.dumps(data),
    (status, data),
)
status, data = call(
    EDU, "POST", API + "/settings/test", token="tok-global-admin", body={}
)
check(
    "directory test against LDAPS",
    status == 200 and data.get("ok") and data.get("users", 0) >= 6,
    (status, data),
)
status, data = call(
    EDU,
    "POST",
    API + "/connections",
    token="tok-global-admin",
    body={
        "name": "lab",
        "display_name": "proxygesamtschulemusterstadt.gebaeudenord.schulnetz.example",
        "url": "https://cp:18443",
        "token": "it-token-0123456789abcdef0123456789",
        "fingerprint": os.environ["CP_FP"],
        "schools": ["default-school"],
    },
)
check(
    "connection to the control plane",
    status == 200 and "token" not in data,
    (status, data),
)
status, data = call(EDU, "GET", API + "/lab/overview", token="tok-global-admin")
check(
    "overview through the pinned connection",
    status == 200 and data.get("instances"),
    (status, data),
)

# 5. roles and scope through Traefik with the AD stand-in
status, data = call(EDU, "GET", API + "/connections", token="tok-pgmadmin")
check("school admin: management 403", status == 403, status)
for tok in ("tok-dstest01", "tok-dsextra01"):
    status, data = call(EDU, "GET", ACT + "/scope", token=tok)
    check(f"{tok}: activity 403", status == 403, (status, data))
status, data = call(EDU, "GET", ACT + "/scope", token="tok-dslehr01")
groups = sorted(g["name"] for g in data.get("groups", [])) if status == 200 else data
check(
    "teacher's scope: class 5a only, not their project p_robotik",
    groups == ["5a"],
    groups,
)
status, data = call(
    EDU, "GET", ACT + "/group/project/p_robotik/members", token="tok-dslehr01"
)
check(
    "teacher: own project is 404 scope",
    status == 404 and data.get("error") == "scope",
    (status, data),
)
status, data = call(EDU, "GET", ACT + "/scope", token="tok-pgmadmin")
pgm = sorted(g["name"] for g in data.get("groups", [])) if status == 200 else data
check(
    "school admin keeps the projects", isinstance(pgm, list) and "p_robotik" in pgm, pgm
)
status, data = call(EDU, "GET", ACT + "/group/class/6b/members", token="tok-dslehr01")
check("teacher: other class is 404", status == 404, (status, data))
import time

now = int(time.time())
status, data = call(
    EDU,
    "POST",
    ACT + "/query/users",
    token="tok-dslehr01",
    body={"since": now - 3600, "until": now + 60},
)
users = sorted(r["user"] for r in data.get("users", [])) if status == 200 else data
check(
    "teacher sees only own students' activity",
    users == ["dstest01", "s5a2"],
    users,
)
status, data = call(EDU, "GET", API + "/lab/activity/audit", token="tok-global-admin")
actors = {e.get("actor") for e in data.get("entries", [])} if status == 200 else data
check(
    "proxy audit names the checked identity",
    isinstance(actors, set) and "dslehr01" in actors,
    actors,
)

print(f"api_checks: {len(FAILS)} failed")
sys.exit(len(FAILS))

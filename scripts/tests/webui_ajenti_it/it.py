# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The plugin in the real WebUI core (aj 2.2.16 as in the lab), run by webui_ajenti_it.sh.

Loads core, ace, filesystem, the real upstream lmn_common (with the real linuxmusterTools),
the test authentication provider and lmn_squid the way ajenti-panel does, then opens real
sessions through the gate: every session is a forked gevent worker (gipc) that logs in and is
demoted like lmn_auth does it (administrators stay root, the teacher and the student run with
their own UIDs). Checks: the sidebar builds for every role (lab A5); the activity endpoints
answer in the forked workers, several times in a row (A6); a teacher's worker, which cannot read
the proxies' tokens, gets its students' data through the bridge, which saw the teacher's UID
(A7); the student gets nothing.

``--broken-lmn-common``: lmn_common fails at import (it does when the server's files are
missing); lmn_squid still loads, its entry falls back to Software instead of breaking the sidebar.
"""

import io
import json
import os
import sys
import time

import aj
import aj.core  # gevent monkey patch, as ajenti-panel does
from aj.config import AjentiUsers, BaseConfig, TFAConfig
from aj.gate.middleware import GateMiddleware
from aj.http import HttpContext
from aj.plugins import DirectoryPluginProvider, PluginManager, PythonPathPluginProvider
from jadi import Context

FAILS = []


def check(cond, what):
    print(("  [PASS] " if cond else "  [FAIL] ") + what, flush=True)
    if not cond:
        FAILS.append(what)


class Config(BaseConfig):
    def load(self):
        self.data = {
            "auth": {"provider": "it", "users_file": "/var/tmp/users.yml"},
            "bind": {"mode": "tcp", "host": "127.0.0.1", "port": 0},
        }

    def save(self):
        pass


def setup():
    aj.product = "ajenti"
    aj.debug = False
    aj.dev = False
    aj.dev_autologin = False
    aj.init()
    aj.context = Context()
    aj.config = Config()
    aj.config.load()
    aj.config.ensure_structure()
    with open("/var/tmp/users.yml", "w") as fh:
        fh.write("users: {}\n")
    aj.users = AjentiUsers("/var/tmp/users.yml")
    aj.users.load()
    aj.tfa_config = TFAConfig()
    aj.tfa_config.data = {"users": {}}
    import builtins

    builtins._ = lambda x: x
    aj.plugin_providers = [
        DirectoryPluginProvider("/plugins"),
        PythonPathPluginProvider(),
    ]
    PluginManager.get(aj.context).load_all_from(aj.plugin_providers)


def request(gm, session, method, path, body=None, query=""):
    raw = json.dumps(body).encode() if body is not None else b""
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "HTTP_COOKIE": f"session={session.key}",
        "HTTP_HOST": "server.lmn.lan",
        "SERVER_NAME": "server.lmn.lan",
        "SERVER_PORT": 443,
        "HTTP_ORIGIN": "https://server.lmn.lan",
        "SSL": True,
        "SSL_CLIENT_AUTH_FORCE": False,  # what aj's RequestHandler sets for every request
        "SSL_CLIENT_VALID": False,
        "SSL_CLIENT_USER": None,
        "wsgi.url_scheme": "https",
        "REMOTE_ADDR": "127.0.0.1",
        "CONTENT_TYPE": "application/json;charset=utf-8",
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": io.BytesIO(raw),
    }
    ctx = HttpContext(env)
    content = gm.handle(ctx)
    status = int(str(ctx.status).split()[0])
    text = b"".join(c if isinstance(c, bytes) else c.encode() for c in content).decode()
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    return status, data


def find_entry(tree, url, path=()):
    for child in tree.get("children", []):
        here = path + (child.get("id") or child.get("name"),)
        if child.get("url") == url:
            return here
        found = find_entry(child, url, here)
        if found:
            return found
    return None


def main():
    without = "--broken-lmn-common" in sys.argv
    setup()
    pm = PluginManager.get(aj.context)
    order = list(pm)
    print("load order:", order, flush=True)
    check("lmn_squid" in order, "lmn_squid loaded")
    if without:
        check("lmn_common" not in order, "lmn_common failed at import (as intended)")
    else:
        check("lmn_common" in order, "the real lmn_common loaded")
        check(
            order.index("lmn_common") < order.index("lmn_squid"),
            "lmn_common loads first",
        )
    gm = GateMiddleware.get(aj.context)
    sessions = {}
    for user in ("global-admin", "pgmadmin", "dslehr01", "dsextra01"):
        sessions[user] = gm.open_session(
            {"REMOTE_ADDR": "127.0.0.1"}, initial_identity=user
        )
    time.sleep(2)

    # --- A5: the sidebar for every role
    for user, session in sessions.items():
        status, data = request(gm, session, "GET", "/api/core/sidebar")
        check(
            status == 200,
            f"sidebar for {user}: {status} {str(data)[:200] if status != 200 else ''}",
        )
        if status != 200:
            continue
        where = find_entry(data.get("sidebar", {}), "/view/lmn/squid-activity")
        if user == "dsextra01":
            check(where is None, "student: no Internetnutzung entry")
        else:
            want = "category:software" if without else "category:class"
            check(
                where is not None and where[0] == want,
                f"{user}: entry under {want} ({where})",
            )
    if without:
        return

    # --- A6/A7: the activity view in forked workers, through the bridge
    now = int(time.time())
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    t = sessions["dslehr01"]
    status, data = request(gm, t, "GET", "/api/lmn/squid-activity/scope")
    check(
        status == 200 and data.get("role") == "teacher",
        f"teacher /scope: {status} {str(data)[:200]}",
    )
    for i in range(3):  # the second request after the fork failed in the lab
        status, data = request(
            gm,
            t,
            "POST",
            "/api/lmn/squid-activity/query/users",
            {
                "since": now - 3600,
                "until": now + 60,
                "group": {"kind": "class", "name": "5a"},
            },
        )
        users = (
            sorted(u["user"] for u in data.get("users", [])) if status == 200 else data
        )
        check(
            status == 200 and users == ["dsextra01", "s5a1", "s5a2"],
            f"teacher class list #{i + 1}: {status} {users}",
        )
    status, data = request(
        gm, t, "POST", "/api/lmn/squid-activity/query/day", {"user": "s5a1", "day": day}
    )
    check(
        status == 200 and data.get("totals", {}).get("blocked") == 1,
        f"teacher: own student's day: {status} {str(data)[:160]}",
    )
    status, data = request(
        gm, t, "POST", "/api/lmn/squid-activity/query/day", {"user": "s6b1", "day": day}
    )
    check(
        status == 404,
        f"teacher: another class's student (404, no Ajenti toast): {status}",
    )
    status, data = request(
        gm,
        t,
        "POST",
        "/api/lmn/squid-activity/export",
        {"since": now - 3600, "until": now + 60},
    )
    check(status == 404, f"teacher: no export (404): {status}")
    # the teacher's worker cannot read the tokens (why the bridge exists)
    status, data = request(gm, t, "GET", "/api/lmn/squid/connections")
    check(status == 403, f"teacher: management refused: {status}")

    a = sessions["pgmadmin"]
    for i in range(3):
        status, data = request(
            gm,
            a,
            "POST",
            "/api/lmn/squid-activity/query/users",
            {
                "since": now - 3600,
                "until": now + 60,
                "group": {"kind": "class", "name": "6b"},
            },
        )
        users = (
            sorted(u["user"] for u in data.get("users", [])) if status == 200 else data
        )
        check(
            status == 200 and users == ["s6b1"],
            f"school admin class list #{i + 1}: {status} {users}",
        )
    status, data = request(
        gm,
        a,
        "POST",
        "/api/lmn/squid-activity/export",
        {
            "since": now - 3600,
            "until": now + 60,
            "group": {"kind": "class", "name": "5a"},
        },
    )
    check(
        status == 200 and "lotto.example" in data.get("csv", ""),
        f"school admin export: {status}",
    )

    s = sessions["dsextra01"]
    status, data = request(gm, s, "GET", "/api/lmn/squid-activity/scope")
    check(status == 403, f"student /scope: {status}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - the workers must not keep the test alive
        import traceback

        traceback.print_exc()
        FAILS.append(f"crashed: {exc!r}")
    print(f"{len(FAILS)} failed", flush=True)
    os._exit(1 if FAILS else 0)

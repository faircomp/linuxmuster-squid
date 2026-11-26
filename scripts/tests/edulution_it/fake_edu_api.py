# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""edu-api as the plugin and Traefik's forwardAuth use it (edulution 2.3.117, lab-verified):
GET /edu-api/auth/verify with the token in `Authorization: Bearer`, the cookie `authToken` or
`?token=` answers 204 with X-Auth-User / X-Auth-Groups, else 401; GET /edu-api/health/version.
Tokens are fixed per test user (no Keycloak in the test)."""

import json
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

USERS = {
    "tok-global-admin": ("global-admin", ["role-globaladministrator", "SCHOOLS"]),
    "tok-pgmadmin": ("pgmadmin", ["role-schooladministrator", "default-school"]),
    "tok-dslehr01": ("dslehr01", ["role-teacher", "teachers", "5a"]),
    "tok-dslehr02": ("dslehr02", ["role-teacher", "teachers"]),
    "tok-dstest01": ("dstest01", ["role-student", "students", "5a"]),
    "tok-dsextra01": ("dsextra01", ["role-student", "students", "6b"]),
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        parts = urlsplit(self.path)
        if parts.path == "/edu-api/health/version":
            body = json.dumps({"version": "2.3.117"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parts.path != "/edu-api/auth/verify":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        token = ""
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            token = auth[7:]
        if not token:
            jar = SimpleCookie(self.headers.get("Cookie") or "")
            token = jar["authToken"].value if "authToken" in jar else ""
        if not token:
            token = (parse_qs(parts.query).get("token") or [""])[0]
        found = USERS.get(token)
        if not found:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("X-Auth-User", quote(found[0]))
        self.send_header("X-Auth-Groups", ",".join(quote(g) for g in found[1]))
        self.end_headers()


ThreadingHTTPServer(("0.0.0.0", 3000), H).serve_forever()

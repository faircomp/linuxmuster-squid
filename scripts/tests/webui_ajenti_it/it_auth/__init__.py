# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Authentication provider of the integration test: like lmn_auth for what matters here.

Permissions per role from the plugins' permissions.yml (as merge-permissions.py and
sophomorix-ui would write them to LDAP); workers of administrators stay root, workers of
teachers and students are demoted to the person's own UID (lmn_auth's get_isolation_uid).
"""

import os
import pwd

import yaml
from aj.auth import AuthenticationProvider
from jadi import component

ROLES = {
    "global-admin": "globaladministrator",
    "pgmadmin": "schooladministrator",
    "dslehr01": "teacher",
    "dsextra01": "student",
}


def _permissions():
    out = {}
    for name in ("lmn_squid",):
        path = os.path.join("/plugins", name, "permissions.yml")
        with open(path) as fh:
            for role, entries in (yaml.safe_load(fh) or {}).items():
                for entry in entries:
                    key, value = entry.split(": ")
                    out.setdefault(role, {})[key] = value == "true"
    return out


PERMS = _permissions()


@component(AuthenticationProvider)
class ItAuthenticationProvider(AuthenticationProvider):
    id = "it"
    name = "integration test"

    def __init__(self, context):
        self.context = context

    def authenticate(self, username, password):
        return username in ROLES

    def authorize(self, username, permission):
        # as lmn_auth: the permission comes as a dict, unknown permissions are refused
        if username == "root":
            return True
        return PERMS.get(ROLES.get(username, ""), {}).get(permission["id"], False)

    def get_isolation_uid(self, username):
        # as lmn_auth: administrators' workers stay root, everybody else runs with the own UID
        if username == "root" or ROLES.get(username, "").endswith("administrator"):
            return 0
        try:
            return pwd.getpwnam(username).pw_uid
        except KeyError:
            return pwd.getpwnam("nobody").pw_uid

    def get_isolation_gid(self, username):
        if self.get_isolation_uid(username) == 0:
            return 0
        try:
            return pwd.getpwnam(username).pw_gid
        except KeyError:
            return pwd.getpwnam("nobody").pw_gid

    def get_profile(self, username):
        return {"sophomorixRole": ROLES.get(username, "")}

    def prepare_environment(self, username):
        self.context.profile = self.get_profile(username)

    def signout(self):
        pass

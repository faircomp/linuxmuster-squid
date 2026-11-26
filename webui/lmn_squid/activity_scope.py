# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Who may see whose activity data (ADR-023), computed on the school server from the AD.

- ``globaladministrator`` (and the WebUI's ``root``): everyone; optionally one school.
- ``schooladministrator``: every user of their own school (``sophomorixSchoolname``).
- ``teacher``: only **students** (``sophomorixRole`` student) of their own school who are in a
  **class** the teacher is a member or admin of (sophomorix writes members and admins of a
  class into the group's ``member``, so both are in the teacher's ``memberOf``). No projects,
  also when the teacher is in one (Kevin 2026-11-26, scope "own classes" = a + b): a project
  is neither in the overview nor reachable, and a student reached only through a project is
  outside the scope. Never other teachers, also when they are in the same class.
- every other role: nothing (403).

The role, school and groups are read from the AD on every request (cached for a few seconds),
not from the session, so a role or a class membership changed in the AD applies at once. The
data are read the way the official plugins read them (``linuxmusterTools`` ``LMNLdapReader``:
``/users/<name>`` for the person, ``/rawusers`` for the users of a school, ``/projects/<cn>``
for a project's member groups); tests use a fake directory with the same shape.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

ROLES = ("globaladministrator", "schooladministrator", "teacher")
ADMIN_ROLES = ("globaladministrator", "schooladministrator")
# sAMAccountName as linuxmusterTools' /users/<name> route accepts it ([\w\-]*)
USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GROUP_RE = re.compile(r"^[A-Za-z0-9][\w\-]{0,63}$")
SCHOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,30}$")
# sophomorix's role groups (all students/teachers/parents of a school) are never a "class" for
# the scope, even if a reader lists one among a user's classes.
ROLE_GROUP_RE = re.compile(r"^(?:[a-z0-9-]+-)?(?:students|teachers|parents)$")
CACHE_SECONDS = 60.0
PERSON_CACHE_SECONDS = 10.0
SCOPE_CACHE_SECONDS = 10.0
PROJECT_CACHE_SECONDS = 300.0


class ScopeDenied(Exception):
    """The person may not see activity data (or not this user/group)."""


logger = logging.getLogger("lmn_squid.activity")

# What the page shows when the AD cannot be read (the reason is in the bridge's journal)
DIRECTORY_MESSAGE = (
    "Das Benutzerverzeichnis (AD) konnte nicht gelesen werden; Einzelheiten im Journal "
    "(journalctl -u linuxmuster-squid-webui-activity)."
)


class DirectoryError(Exception):
    """The AD could not be read (the page says so instead of showing anyone's data)."""


class Directory(Protocol):
    """The AD as the plugin reads it (linuxmusterTools; a fake in the tests)."""

    def person(self, name: str) -> dict[str, Any] | None:
        """LMNUserModel fields of one user: sAMAccountName, sophomorixRole,
        sophomorixSchoolname, schoolclasses, projects; ``None`` if unknown."""

    def school_users(self, school: str) -> list[dict[str, Any]]:
        """Every user of one school (sAMAccountName, sophomorixRole, sophomorixSchoolname,
        schoolclasses, projects, displayName)."""

    def project_groups(self, school: str, project: str) -> list[str]:
        """The groups that are members or admin groups of a project (cn)."""


@dataclass
class Group:
    kind: str  # "class" | "project"
    name: str
    members: list[dict[str, str]] = field(default_factory=list)  # visible members only

    def brief(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "count": len(self.members)}


@dataclass
class Scope:
    user: str
    role: str
    school: str | None  # None: all schools (global administrator without a choice)
    users: set[str] | None  # None: everyone
    groups: list[Group]
    names: dict[str, str]  # user -> display name of the visible users
    classes_of: dict[str, list[str]] = field(default_factory=dict)  # user -> groups in scope

    @property
    def can_export(self) -> bool:
        return self.role in ADMIN_ROLES

    @property
    def is_global(self) -> bool:
        return self.role == "globaladministrator"

    def group(self, kind: str, name: str) -> Group:
        for g in self.groups:
            if g.kind == kind and g.name == name:
                return g
        raise ScopeDenied(f"{kind} {name!r} is not in your scope")

    def check_user(self, user: str) -> None:
        if self.users is not None and user.lower() not in self.users:
            raise ScopeDenied("user not in your scope")

    def restrict(self, users: list[str]) -> list[str]:
        found = {u.lower() for u in users}
        return sorted(found if self.users is None else found & self.users)


def _str(value: Any) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "")


def _names(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    return [str(v) for v in value or [] if v]


def _display(entry: dict[str, Any]) -> str:
    shown = _str(entry.get("displayName"))
    if not shown:
        shown = " ".join(x for x in (_str(entry.get("givenName")), _str(entry.get("sn"))) if x)
    return shown or _str(entry.get("sAMAccountName"))


class _Cache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.data: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any, ttl: float, load: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self.lock:
            hit = self.data.get(key)
            if hit is not None and now - hit[0] < ttl:
                return hit[1]
        value = load()
        with self.lock:
            self.data[key] = (now, value)
        return value

    def clear(self) -> None:
        with self.lock:
            self.data.clear()


CACHE = _Cache()


def _role_of(entry: dict[str, Any]) -> str:
    return _str(entry.get("sophomorixRole"))


def _classes_of(entry: dict[str, Any]) -> set[str]:
    return set(_names(entry.get("schoolclasses")))


def _projects_of(entry: dict[str, Any]) -> set[str]:
    return set(_names(entry.get("projects")))


def _school_users(directory: Directory, school: str) -> list[dict[str, Any]]:
    users = CACHE.get(("school", school), CACHE_SECONDS, lambda: directory.school_users(school))
    # defense in depth: the reader filters by the school's OU already
    return [
        u
        for u in users
        if _str(u.get("sophomorixSchoolname")) == school
        and USER_RE.match(_str(u.get("sAMAccountName")))
    ]


def _members(
    directory: Directory,
    school: str,
    kind: str,
    name: str,
    users: list[dict[str, Any]],
    keep: Callable[[dict[str, Any]], bool],
) -> list[dict[str, str]]:
    # The kinds stay apart (cold check m1): a class is matched against the users' classes only, so
    # a project with the cn of a class never adds its members to that class. A project is matched
    # by its own cn against the users' projects; its member and admin groups (classes or other
    # projects) against both.
    if kind == "project":
        groups = set(
            CACHE.get(
                ("project", school, name),
                PROJECT_CACHE_SECONDS,
                lambda: directory.project_groups(school, name),
            )
        )

        def inside(u: dict[str, Any]) -> bool:
            return bool(_projects_of(u) & (groups | {name}) or _classes_of(u) & groups)

    else:

        def inside(u: dict[str, Any]) -> bool:
            return name in _classes_of(u)

    found = [
        {"user": _str(u["sAMAccountName"]).lower(), "display": _display(u), "role": _role_of(u)}
        for u in users
        if keep(u) and inside(u)
    ]
    return sorted(found, key=lambda m: (m["display"].lower(), m["user"]))


def scope_for(identity: str | None, directory: Directory, school: str | None = None) -> Scope:
    """The scope of ``identity``; ``school`` chooses one school for a global administrator."""
    if not identity:
        raise ScopeDenied("not logged in")
    if school is not None and not SCHOOL_RE.match(school):
        raise ScopeDenied("invalid school")
    person: dict[str, Any] = {}
    own_school: str | None = None
    if identity == "root":
        role = "globaladministrator"
    else:
        if not USER_RE.match(identity):
            raise ScopeDenied("invalid user")
        person = (
            CACHE.get(
                ("person", identity), PERSON_CACHE_SECONDS, lambda: directory.person(identity)
            )
            or {}
        )
        role = _role_of(person)
        own_school = _str(person.get("sophomorixSchoolname")) or None
    if role not in ROLES:
        raise ScopeDenied("your role has no access to the activity log")

    if role == "globaladministrator":
        if school is None:
            return Scope(identity, role, None, None, [], {})
        target = school
        keep: Callable[[dict[str, Any]], bool] = lambda _u: True  # noqa: E731
    elif role == "schooladministrator":
        if not own_school or (school is not None and school != own_school):
            raise ScopeDenied("only your own school")
        target = own_school
        keep = lambda _u: True  # noqa: E731
    else:
        if not own_school or (school is not None and school != own_school):
            raise ScopeDenied("only your own school")
        target = own_school
        keep = lambda u: _role_of(u) == "student"  # noqa: E731

    users = _school_users(directory, target)
    if role == "teacher":
        # own classes only, no projects (Kevin 2026-11-26)
        mine = [("class", c) for c in _names(person.get("schoolclasses"))]
    else:
        classes = sorted({c for u in users for c in _names(u.get("schoolclasses"))})
        projects = sorted({p for u in users for p in _names(u.get("projects"))})
        mine = [("class", c) for c in classes] + [("project", p) for p in projects]
    groups = [
        Group(kind, name, _members(directory, target, kind, name, users, keep))
        for kind, name in mine
        if GROUP_RE.match(name) and not ROLE_GROUP_RE.match(name.lower())
    ]
    if role == "teacher":
        visible = {m["user"] for g in groups for m in g.members}
    else:
        visible = {_str(u["sAMAccountName"]).lower() for u in users}
    names = {
        _str(u["sAMAccountName"]).lower(): _display(u)
        for u in users
        if _str(u["sAMAccountName"]).lower() in visible
    }
    classes_of: dict[str, list[str]] = {}
    for g in groups:
        for m in g.members:
            classes_of.setdefault(m["user"], []).append(g.name)
    return Scope(identity, role, target, visible, groups, names, classes_of)


def cached_scope(identity: str | None, directory: Directory, school: str | None = None) -> Scope:
    """:func:`scope_for`, computed at most every 10 s per person and school (no activity data;
    a refusal is never cached)."""
    return CACHE.get(
        ("scope", identity, school),
        SCOPE_CACHE_SECONDS,
        lambda: scope_for(identity, directory, school),
    )


class LdapDirectory:
    """:class:`Directory` over linuxmusterTools, the way the official WebUI plugins read it."""

    ATTRS = [
        "sAMAccountName",
        "sophomorixRole",
        "sophomorixSchoolname",
        "schoolclasses",
        "projects",
        "displayName",
        "givenName",
        "sn",
    ]

    def __init__(self) -> None:
        try:
            from linuxmusterTools.ldapconnector import LMNLdapReader
        except Exception as exc:  # noqa: BLE001 - missing, or failing at import (lab B1: net conf list)
            logger.error("linuxmusterTools cannot be imported: %s: %s", type(exc).__name__, exc)
            raise DirectoryError(DIRECTORY_MESSAGE) from None
        self.lr = LMNLdapReader

    def _get(self, url: str, **kwargs: Any) -> Any:
        try:
            return self.lr.get(url, **kwargs)
        except Exception as exc:  # noqa: BLE001 - ldap errors, an unknown route: one message
            logger.error("the AD could not be read (%s): %s: %s", url, type(exc).__name__, exc)
            raise DirectoryError(DIRECTORY_MESSAGE) from None

    def person(self, name: str) -> dict[str, Any] | None:
        found = self._get(f"/users/{name}", attributes=self.ATTRS)
        return found if isinstance(found, dict) and found.get("sAMAccountName") else None

    def school_users(self, school: str) -> list[dict[str, Any]]:
        found = self._get("/rawusers", school=school, attributes=self.ATTRS)
        return [u for u in found or [] if isinstance(u, dict)]

    def project_groups(self, school: str, project: str) -> list[str]:
        found = self._get(
            f"/projects/{project}",
            school=school,
            attributes=["sophomorixMemberGroups", "sophomorixAdminGroups"],
        )
        if not isinstance(found, dict):
            return []
        return _names(found.get("sophomorixMemberGroups")) + _names(
            found.get("sophomorixAdminGroups")
        )

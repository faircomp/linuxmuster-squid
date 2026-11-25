# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sidebar entries and permissions of the plugin (permissions.yml): the management for global
administrators, the activity log view "Internetprotokoll" for teachers and administrators."""

from __future__ import annotations

from typing import Any

from aj.auth import PermissionProvider
from aj.plugins.core.api.sidebar import SidebarItemProvider
from jadi import component

URL = "/view/lmn/squid"
ACTIVITY_URL = "/view/lmn/squid-activity"


@component(SidebarItemProvider)
class ItemProvider(SidebarItemProvider):
    def __init__(self, context: Any) -> None:
        self.context = context

    def provide(self) -> list[dict[str, Any]]:
        return [
            {
                "attach": "category:software",
                "name": "Squid proxy",
                "icon": "fas fa-shield-alt",
                "url": URL,
                "children": [],
            },
            {
                "attach": "category:software",
                "name": "Internetprotokoll",
                "icon": "fas fa-history",
                "url": ACTIVITY_URL,
                "children": [],
            },
        ]


@component(PermissionProvider)
class Permissions(PermissionProvider):
    def provide(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "lm:squid:list",
                "name": "linuxmuster-squid: show proxy servers, instances, logs and lists",
                "default": False,
            },
            {
                "id": "lm:squid:change",
                "name": "linuxmuster-squid: change connections, instances and lists",
                "default": False,
            },
            {
                "id": "lm:squid:activity",
                "name": "linuxmuster-squid: activity log (what each role sees is decided by the "
                "server: teachers their classes' students, school administrators their school)",
                "default": False,
            },
        ]

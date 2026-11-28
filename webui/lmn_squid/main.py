# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sidebar entries and permissions of the plugin (permissions.yml): the management for global
administrators under Software, the activity view "Internetnutzung" for teachers and
administrators under Klassenzimmer."""

from __future__ import annotations

import builtins
from typing import Any, Callable

from aj.auth import PermissionProvider
from aj.plugins.core.api.sidebar import SidebarItemProvider
from jadi import component

URL = "/view/lmn/squid"
ACTIVITY_URL = "/view/lmn/squid-activity"

# the WebUI installs gettext's _ as a builtin; tests and tools have none
_: Callable[[str], str] = getattr(builtins, "_", lambda text: text)


# The activity view sits with what teachers do with their classes: upstream's category
# "Klassenzimmer" (category:class of lmn_common; Kevin E2, 2026-11-25). Its name cannot be
# changed here; to move the entry, change only these two lines. weight 30: after "Einschreiben"
# (25), before "Passwörter drucken" (40). The names are msgids translated by the WebUI
# (locale/de/LC_MESSAGES/app.po).
ACTIVITY_CATEGORY = "category:class"
ACTIVITY_NAME = _("Internet use")
ACTIVITY_WEIGHT = 30
MANAGEMENT_NAME = _("Squid proxy")


def _classroom_available() -> bool:
    """Whether category:class exists when the core reaches this plugin's sidebar items: lmn_common
    defines it and must have been imported before lmn_squid (the core builds the sidebar in load
    order and raises on a missing attachment point, lab A5; lmn_common can fail at import while
    its dependents still load)."""
    try:
        import aj
        from aj.plugins import PluginManager

        loaded = list(PluginManager.get(aj.context).get_loaded_plugins_list())
        return "lmn_common" in loaded and (
            "lmn_squid" not in loaded or loaded.index("lmn_common") < loaded.index("lmn_squid")
        )
    except Exception:  # noqa: BLE001 - tests and tools without the WebUI core
        return False


@component(SidebarItemProvider)
class ItemProvider(SidebarItemProvider):
    def __init__(self, context: Any) -> None:
        self.context = context

    def provide(self) -> list[dict[str, Any]]:
        return [
            {
                "attach": "category:software",
                "name": MANAGEMENT_NAME,
                "icon": "fas fa-shield-alt",
                "url": URL,
                "children": [],
            },
            {
                "attach": ACTIVITY_CATEGORY if _classroom_available() else "category:software",
                "name": ACTIVITY_NAME,
                "icon": "fas fa-globe",
                "url": ACTIVITY_URL,
                "weight": ACTIVITY_WEIGHT,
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

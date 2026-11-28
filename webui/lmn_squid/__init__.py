# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""linuxmuster-squid plugin for the linuxmuster.net WebUI (lmn73): manage the proxy servers."""

from .main import ItemProvider, Permissions
from .activity_views import ActivityHandler
from .views import Handler

__all__ = ["ActivityHandler", "Handler", "ItemProvider", "Permissions"]

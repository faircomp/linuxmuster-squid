# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""linuxmuster-squid plugin for the linuxmuster.net WebUI (lmn73): manage the proxy servers."""

from .main import ItemProvider, Permissions
from .views import Handler

__all__ = ["Handler", "ItemProvider", "Permissions"]

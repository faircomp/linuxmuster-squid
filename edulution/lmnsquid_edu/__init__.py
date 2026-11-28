# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""edulution container plugin of linuxmuster-squid (ADR-024).

The backend of the two edulution apps "Squid-Proxy" (management, global administrators) and
"Internetnutzung" (activity view). It serves the same routes as the WebUI plugin from the
shared modules of ``lmn_squid`` (``manage_core``, ``activity_core``, ``sshsetup``, ``jobs``),
behind edulution's Traefik with the forwardAuth middleware ``edulution-keycloak-auth``.
"""

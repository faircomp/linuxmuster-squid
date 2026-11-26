# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
# Support container of edulution_it.sh: the browser (playwright/chromium), the control plane's
# Python (from the WebUI IT image, built by webui_ajenti_it.sh) and an OpenLDAP stand-in of the AD.
FROM lmnsquid-ajenti-it:aj2.2.16
RUN apt-get update -qq \
 && echo "slapd slapd/no_configuration boolean true" | debconf-set-selections \
 && apt-get install -y -qq --no-install-recommends slapd ldap-utils openssl curl >/dev/null \
 && rm -rf /var/lib/apt/lists/*

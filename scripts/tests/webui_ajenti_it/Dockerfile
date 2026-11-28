# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The WebUI core as on a linuxmuster.net 7.3 server (lab: aj 2.2.16), for
# scripts/tests/webui_ajenti_it.sh: a venv like /opt/linuxmuster (system site packages) with aj,
# the core, ace and filesystem plugins (lmn_common depends on them) and what lmn_common and
# linuxmusterTools import; the control plane's dependencies for a real proxy API in the test.
FROM ubuntu:24.04@sha256:008173c23f95b170204355c12626cb5a965d779a7e1283b09e9cffbb1bf33ca3
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends python3-venv python3-dev gcc \
      libldap2-dev libsasl2-dev libmagic1 libffi-dev libssl-dev python3-ldap ca-certificates \
      >/dev/null \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/linuxmuster \
 && /opt/linuxmuster/bin/pip install -q --no-cache-dir \
      aj==2.2.16 ajenti-panel==2.2.16 ajenti.plugin.core==0.116 ajenti.plugin.ace==0.32 \
      ajenti.plugin.filesystem==0.51 configobj dpath==2.0.6 paramiko python-magic pexpect \
      pyyaml simplejson pytest \
      fastapi uvicorn pydantic pydantic-settings docker httpx typer
# The browser check (browser.py): headless Chromium driven by Playwright, the real ajenti-panel
# serving the real frontend bundles (core, lmn_common, this plugin).
RUN /opt/linuxmuster/bin/pip install -q --no-cache-dir playwright==1.49.1 \
 && PLAYWRIGHT_BROWSERS_PATH=/opt/pw /opt/linuxmuster/bin/playwright install --with-deps chromium >/dev/null \
 && rm -rf /var/lib/apt/lists/*
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw

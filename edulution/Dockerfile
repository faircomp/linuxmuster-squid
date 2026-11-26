# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# linuxmuster-squid-edulution — the edulution container plugin (ADR-024).
# Build from the repository root (the shared modules live in webui/lmn_squid/), with the
# linuxmuster-squid .deb of the same build in edulution/build/packages/ (edulution/build-image.sh
# puts it there; the setup assistant installs exactly that package on a new proxy VM):
#   edulution/build-image.sh <dir with linuxmuster-squid_<version>_amd64.deb> [tag]
# Python dependencies only from edulution/requirements.lock (hashes, ADR-015); the base by digest.
# Stage 1: the pages (React + @edulution-io/ui-kit, ADR-015 addendum). node:22-slim (Debian 12,
# Node 22.23.2) by digest; dependencies only from package-lock.json (integrity hashes), no
# install scripts; the output is static files, nothing of Node goes into the final image.
FROM node:22-slim@sha256:83f487e0a63425e5b4d146fb5e5be574bcbe1b7b843d3ebafdd95eaf7767a7e5 AS frontend
ENV NODE_ENV=production npm_config_update_notifier=false npm_config_fund=false npm_config_audit=false
WORKDIR /src
COPY edulution/frontend/package.json edulution/frontend/package-lock.json ./
RUN npm ci --ignore-scripts --include=dev
COPY edulution/frontend/ ./
RUN npm run build

# Stage 2: the plugin
FROM ubuntu:24.04@sha256:008173c23f95b170204355c12626cb5a965d779a7e1283b09e9cffbb1bf33ca3

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY edulution/requirements.lock /tmp/requirements.lock
RUN python3 -m venv /opt/lmn-squid-edu/venv \
 && /opt/lmn-squid-edu/venv/bin/pip install --no-cache-dir --require-hashes --no-deps \
      --only-binary :all: -r /tmp/requirements.lock \
 && rm /tmp/requirements.lock

COPY edulution/build_app.py /src/edulution/build_app.py
COPY edulution/lmnsquid_edu /src/edulution/lmnsquid_edu
COPY --from=frontend /src/dist /src/edulution/frontend/dist
COPY webui/lmn_squid /src/webui/lmn_squid
COPY scripts/provision-keytab.sh /src/scripts/provision-keytab.sh
RUN python3 -I /src/edulution/build_app.py /src /opt/lmn-squid-edu \
 && rm -rf /src \
 && python3 -I -m compileall -q /opt/lmn-squid-edu/app
COPY edulution/build/packages/ /opt/lmn-squid-edu/packages/

# One unprivileged user; its data (settings, connections: tokens, bind password) in the volume
# /var/lib/lmn-squid-edu (0700), job state on a tmpfs at /run/lmn_squid (compose file).
RUN useradd --system --uid 10001 --home-dir /var/lib/lmn-squid-edu --shell /usr/sbin/nologin lmnsquid \
 && install -d -m 0700 -o lmnsquid -g lmnsquid /var/lib/lmn-squid-edu /run/lmn_squid
USER 10001
ENV LMNSQUID_EDU_DATA=/var/lib/lmn-squid-edu \
    LMNSQUID_EDU_STATIC=/opt/lmn-squid-edu/static \
    LMNSQUID_EDU_PACKAGES=/opt/lmn-squid-edu/packages \
    LMNSQUID_EDU_PROVISION=/opt/lmn-squid-edu/share/provision-keytab.sh \
    LMNSQUID_EDU_JOBS=/run/lmn_squid/jobs \
    PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=30s --start-interval=2s \
  CMD ["/opt/lmn-squid-edu/venv/bin/python", "-I", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"]
LABEL org.opencontainers.image.title="linuxmuster-squid-edulution" \
      org.opencontainers.image.source="https://github.com/faircomp/linuxmuster-squid" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"
CMD ["/opt/lmn-squid-edu/venv/bin/python", "-I", "/opt/lmn-squid-edu/app/lmnsquid_edu/serve.py"]

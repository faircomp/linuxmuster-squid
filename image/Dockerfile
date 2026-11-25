# SPDX-FileCopyrightText: Kevin Stenzel
#
# SPDX-License-Identifier: GPL-3.0-or-later

# linuxmuster-squid — data-plane image
# One generic image, driven entirely by env + mounted secrets. N instances
# (one per school x role) are just N containers of this image.
#
# We install `squid-openssl` (NOT the default `squid`): on Ubuntu 24.04 the plain
# `squid` package is built WITHOUT OpenSSL, so ssl_bump / peek-splice (needed for
# SNI filtering in P2) are impossible with it. `squid-openssl` provides the full
# SSL feature set AND still ships every Kerberos/LDAP helper we use. `squidclient`
# is a separate package (used by the healthcheck).
# The base is pinned by digest; Renovate proposes new digests as PRs (docker:pinDigests).
FROM ubuntu:24.04@sha256:008173c23f95b170204355c12626cb5a965d779a7e1283b09e9cffbb1bf33ca3

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      squid-openssl \
      squidclient \
      krb5-user \
      gettext-base \
      ca-certificates \
      libsasl2-modules-gssapi-mit \
      openssl \
      logrotate \
      python3 \
      tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /etc/squid/lists /etc/squid/templates /var/log/squid /var/spool/squid \
 && chown -R proxy:proxy /var/log/squid /var/spool/squid \
 && : > /etc/squid/lists/blocked.domains \
 && : > /etc/squid/lists/noauth.domains \
 && mkdir -p /etc/squid/catalog

# Fail the build early if a helper we rely on is missing (all verified present in
# the noble squid-openssl / squidclient packages). NOTE: ntlm_auth (if ever needed
# for a fallback) is /usr/bin/ntlm_auth from the `winbind` package — it does NOT
# live under /usr/lib/squid, so do not assert it here.
RUN set -eu; for b in \
      /usr/lib/squid/negotiate_kerberos_auth \
      /usr/lib/squid/ext_kerberos_ldap_group_acl \
      /usr/lib/squid/ext_ldap_group_acl \
      /usr/lib/squid/security_file_certgen \
      /usr/bin/squidclient ; do \
      test -x "$b" || { echo "MISSING helper: $b" >&2; exit 1; }; \
    done

COPY templates/squid.conf.template /etc/squid/templates/squid.conf.template
COPY entrypoint.sh   /usr/local/bin/entrypoint.sh
COPY healthcheck.sh  /usr/local/bin/healthcheck.sh
COPY sni-sent.sh     /usr/local/bin/sni-sent.sh
COPY lists-sync.sh   /usr/local/bin/lists-sync.sh
# Category filter (ADR-022): the external ACL helper, its decision module (a byte-identical copy
# of controlplane/lmnsquid/filterdecision.py) and the HTTP block page. python3 brings sqlite3;
# tzdata the zones for the schedules.
# The control plane reads this label to tell an instance that its image cannot filter.
LABEL org.faircomp.linuxmuster-squid.filter="2"
COPY lmn-filter-acl  /usr/local/bin/lmn-filter-acl
COPY lmn_filterdecision.py /usr/local/bin/lmn_filterdecision.py
COPY errors/ERR_LMN_BLOCKED /usr/share/squid/errors/templates/ERR_LMN_BLOCKED
# Activity log (ADR-023): squid's logfile daemon writing finished files into the instance's spool.
LABEL org.faircomp.linuxmuster-squid.activity="1"
COPY lmn-activity-logd /usr/local/bin/lmn-activity-logd
RUN chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.sh /usr/local/bin/sni-sent.sh \
      /usr/local/bin/lists-sync.sh /usr/local/bin/lmn-filter-acl /usr/local/bin/lmn-activity-logd \
 && chmod 0644 /usr/local/bin/lmn_filterdecision.py \
 && /usr/bin/python3 -I -c 'import sqlite3, zoneinfo; zoneinfo.ZoneInfo("Europe/Berlin")'

EXPOSE 3128
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

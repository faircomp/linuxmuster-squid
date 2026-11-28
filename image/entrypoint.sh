#!/bin/sh

# SPDX-FileCopyrightText: Kevin Stenzel
#
# SPDX-License-Identifier: GPL-3.0-or-later

# linuxmuster-squid entrypoint. Read-only-rootfs-friendly: ALL generated files
# live under /run/lmnsquid (tmpfs). Squid runs in the foreground.
set -eu

# ---- required per-instance configuration ----
: "${VISIBLE_HOSTNAME:?VISIBLE_HOSTNAME (proxy FQDN, MUST match the Kerberos SPN) is required}"
: "${REALM:?REALM (UPPERCASE AD DNS domain, e.g. LINUXMUSTER.MEINESCHULE.DE) is required}"
: "${AD_GROUP:?AD_GROUP (e.g. teachers or <school>-teachers) is required}"

# ---- optional, with sane defaults ----
: "${INSTANCE:=squid}"
: "${HTTP_PORT:=3128}"
: "${CACHE_SIZE_MB:=1000}"
: "${KEYTAB:=/run/secrets/squid_keytab}"
: "${SCHOOL_SUBNETS:=0.0.0.0/0}"          # school is identified by source subnet(s)
: "${LOG_RETENTION_DAYS:=30}"             # access-log retention in days (logrotate)
: "${ACCESS_LOG_ENABLED:=1}"              # 1=access log on, 0=off (data privacy)
: "${INTERNET_GROUP:=}"                   # optional 2nd gate: linuxmuster Internetsperre (empty=off)
: "${KRB5_CLOCKSKEW_SECONDS:=300}"        # Kerberos clock skew accepted (krb5.conf clockskew)
: "${ACTIVITY_LOG_ENABLED:=0}"            # 1=activity log into the mounted spool (ADR-023)

# Validated here because libkrb5 would not complain: a value it cannot parse silently becomes
# its default 300. Plain decimal only (no sign, no leading zero), 300..7200 (ADR-017).
case "${KRB5_CLOCKSKEW_SECONDS}" in
    [1-9][0-9][0-9]|[1-9][0-9][0-9][0-9]) skew_digits=1 ;;
    *) skew_digits=0 ;;
esac
if [ "${skew_digits}" = 0 ] || [ "${KRB5_CLOCKSKEW_SECONDS}" -lt 300 ] \
   || [ "${KRB5_CLOCKSKEW_SECONDS}" -gt 7200 ]; then
    echo "FATAL: KRB5_CLOCKSKEW_SECONDS='${KRB5_CLOCKSKEW_SECONDS}' is not a whole number of" \
         "seconds from 300 to 7200." >&2
    exit 1
fi

# Access log on/off (data privacy): with 0, Squid logs no requests.
if [ "${ACCESS_LOG_ENABLED}" = "0" ]; then
    ACCESS_LOG_DIRECTIVE="access_log none"
else
    ACCESS_LOG_DIRECTIVE="access_log stdio:/var/log/squid/access.log squid"
fi

# Activity log (ADR-023): one line per request with the epoch second, the user, the requested
# domain, the status codes, the reply size and the filter category; never the URL or the client
# address. squid sends each line as a UDP datagram to the receiver lmn-activity-logd (started
# below, as proxy), which writes finished files into the spool the control plane mounts at
# ACTIVITY_DIR while the log is on. UDP and not squid's daemon: module, because squid ends
# itself when its log daemon dies; a lost receiver must never stop the proxy.
ACTIVITY_DIR=/var/log/lmnsquid-activity
ACTIVITY_ADDR=127.0.0.1:3130
if [ "${ACTIVITY_LOG_ENABLED}" = "1" ]; then
    ACTIVITY_LOG_DIRECTIVE="logformat lmnactivity %ts %un %>rd %>Hs %Ss %<st %{category}note
access_log udp://${ACTIVITY_ADDR} logformat=lmnactivity buffer-size=0KB"
else
    ACTIVITY_LOG_DIRECTIVE=""
fi

# linuxmuster "Internetsperre": with INTERNET_GROUP set, the proxy ALSO requires membership
# in that AD group and re-checks it LIVE via LDAP (NOT from the Kerberos ticket/PAC) on a SHORT
# ttl (grace=0, no stale serving), so removing a user from the group blocks their NEW requests
# within ~10s WITHOUT a re-login. Empty -> role group only.
if [ -n "${INTERNET_GROUP}" ]; then
    # INTERNET_GROUP is a colon-separated list of internet groups (one per school, e.g.
    # "internet:msg-internet"). Append @REALM to each -> "g1@REALM:g2@REALM"; the helper
    # grants access if the user is in ANY of them (OR). A user is only ever in their own
    # school's internet group, so this enforces "Internetsperre" at any location, and a
    # visitor keeps their home internet state.
    INTERNET_GROUPS_G=$(printf '%s' "${INTERNET_GROUP}" | sed "s/[^:]\{1,\}/&@${REALM}/g")
    INTERNET_ACL_DEF="external_acl_type inet_group ttl=10 negative_ttl=10 grace=0 %LOGIN /usr/lib/squid/ext_kerberos_ldap_group_acl -m 5 -g ${INTERNET_GROUPS_G}
acl internet_group external inet_group"
    INTERNET_ACL_REF="internet_group"
else
    INTERNET_ACL_DEF=""
    INTERNET_ACL_REF=""
fi

RUN=/run/lmnsquid
mkdir -p "${RUN}/ssl"
chown -R proxy:proxy "${RUN}"
# Writable paths (mounted as tmpfs/volume when read-only -> chown to proxy).
mkdir -p /var/log/squid /var/spool/squid
chown proxy:proxy /var/log/squid /var/spool/squid 2>/dev/null || true

# Copy the keytab to a proxy-readable path: the mounted keytab is typically 0600 and
# owned by a foreign uid; the entrypoint (root, with DAC_OVERRIDE) copies it to /run
# (proxy, 0600) so that the helpers running as 'proxy' can read it.
if [ ! -r "${KEYTAB}" ]; then
    echo "FATAL: keytab '${KEYTAB}' is missing or not readable (mount it as a secret)." >&2
    exit 1
fi
cp "${KEYTAB}" "${RUN}/keytab"
chmod 600 "${RUN}/keytab"                 # chmod BEFORE chown (root without CAP_FOWNER cannot chmod foreign-owned files)
chown proxy:proxy "${RUN}/keytab"
KEYTAB="${RUN}/keytab"

# Kerberos: helpers read the keytab via KRB5_KTNAME; FILE ccache (no kernel keyring).
# krb5.conf/ldap.conf under /run so that /etc can stay read-only.
export KRB5_KTNAME="${KEYTAB}"
export KRB5CCNAME="FILE:${RUN}/krb5cc_${INSTANCE}"
# GSSAPI replay cache into a writable path (the default /var/tmp is not writable
# on a read-only rootfs -> "Read-only file system" -> auth BH/407).
export KRB5RCACHEDIR="${RUN}"
export KRB5_CONFIG="${RUN}/krb5.conf"
export LDAPCONF="${RUN}/ldap.conf"
# envsubst substitutes only EXPORTED variables (otherwise "http_port " => FATAL).
export INSTANCE HTTP_PORT CACHE_SIZE_MB KEYTAB REALM AD_GROUP VISIBLE_HOSTNAME SCHOOL_SUBNETS
export ACCESS_LOG_DIRECTIVE INTERNET_ACL_DEF INTERNET_ACL_REF ACTIVITY_LOG_DIRECTIVE

# krb5.conf: rdns/canonicalize=false so that the ldap/ SPN is built from the literal DC name
# (via SRV) and NOT via reverse DNS (-> SASL "Local error").
cat > "${KRB5_CONFIG}" <<EOF
[libdefaults]
    default_realm = ${REALM}
    dns_lookup_realm = false
    dns_lookup_kdc = true
    rdns = false
    dns_canonicalize_hostname = false
    forwardable = true
    clockskew = ${KRB5_CLOCKSKEW_SECONDS}
EOF
# OpenLDAP client: do NOT canonicalize the SASL host via reverse DNS.
printf 'SASL_NOCANON on\n' > "${LDAPCONF}"

# TLS-bump infrastructure for SNI peek/splice (NO MITM, the CA is NEVER distributed).
if [ ! -f "${RUN}/ssl/bump.pem" ]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
        -subj "/CN=linuxmuster-squid-bump" \
        -keyout "${RUN}/ssl/bump.key" -out "${RUN}/ssl/bump.crt" 2>/dev/null
    cat "${RUN}/ssl/bump.crt" "${RUN}/ssl/bump.key" > "${RUN}/ssl/bump.pem"
    chmod 640 "${RUN}/ssl/bump.pem"
    chown -R proxy:proxy "${RUN}/ssl"
fi
if [ ! -d /var/spool/squid/ssl_db ]; then
    /usr/lib/squid/security_file_certgen -c -s /var/spool/squid/ssl_db -M 4MB >/dev/null 2>&1 || true
    chown -R proxy:proxy /var/spool/squid/ssl_db 2>/dev/null || true
fi

TEMPLATE=/etc/squid/templates/squid.conf.template
CONF="${RUN}/squid.conf"

# Only substitute OUR variables so Squid's own %-tokens survive untouched.
envsubst '${INSTANCE} ${HTTP_PORT} ${CACHE_SIZE_MB} ${KEYTAB} ${REALM} ${AD_GROUP} ${VISIBLE_HOSTNAME} ${SCHOOL_SUBNETS} ${ACCESS_LOG_DIRECTIVE} ${INTERNET_ACL_DEF} ${INTERNET_ACL_REF} ${ACTIVITY_LOG_DIRECTIVE}' \
    < "${TEMPLATE}" > "${CONF}"

# The lists squid reads (/run/lmnsquid/lists/) from the mounted ones: without the entries
# squid 6 refuses to load, a missing file as an empty list (lists-sync.sh, also run by
# `lmnsquid ... reload`).
/usr/local/bin/lists-sync.sh
# What later syncs report (`lmnsquid ... reload` appends it here) goes to the container log too.
: > "${RUN}/lists-sync.log"
stdbuf -oL tail -n 0 -F "${RUN}/lists-sync.log" >&2 2>/dev/null &

# Validate config, then initialise cache dirs on first run.
squid -k parse -f "${CONF}"
squid -N -f "${CONF}" -z || true

# Mirror the access log to the container stdout (`docker logs` / `lmnsquid logs`) -- only
# when access logging is on. After the setuid to 'proxy', Squid cannot write /dev/stdout,
# so a tailer does it. tail -F follows across rotation; stdbuf -oL forces line buffering
# (otherwise tail block-buffers to the pipe -> lines appear late/never).
if [ "${ACCESS_LOG_ENABLED}" != "0" ]; then
    stdbuf -oL tail -F /var/log/squid/access.log 2>/dev/null &
fi

# Activity log receiver (ADR-023) as proxy, restarted when it ends (it ends only when killed).
if [ "${ACTIVITY_LOG_ENABLED}" = "1" ]; then
    if [ -d "${ACTIVITY_DIR}" ]; then
        ( while true; do
              setpriv --reuid=proxy --regid=proxy --init-groups \
                  /usr/local/bin/lmn-activity-logd "${ACTIVITY_ADDR}" "${ACTIVITY_DIR}" || true
              sleep 1
          done ) &
    else
        echo "linuxmuster-squid: activity log on, but ${ACTIVITY_DIR} is not mounted; nothing is logged" >&2
    fi
fi

# logrotate: cache.log ALWAYS (it grows regardless of the access-log toggle -> would fill
# the volume in privacy mode otherwise), access.log only when enabled. State on the
# PERSISTENT volume so "daily" is correct across restarts. copytruncate: no squid signal
# needed, tail -F follows the truncation. Retention = deletion deadline for the access log.
{
    if [ "${ACCESS_LOG_ENABLED}" != "0" ]; then
        cat <<EOF
/var/log/squid/access.log {
    daily
    rotate ${LOG_RETENTION_DAYS}
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    su proxy proxy
}
EOF
    fi
    # The anonymous filter statistics (day + category, ADR-022), kept as long as the access log.
    cat <<EOF
/var/log/squid/filter.log {
    daily
    rotate ${LOG_RETENTION_DAYS}
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    su proxy proxy
}
EOF
    cat <<EOF
/var/log/squid/cache.log {
    weekly
    rotate 4
    compress
    missingok
    notifempty
    copytruncate
    su proxy proxy
}
EOF
} > "${RUN}/logrotate.conf"
# `su proxy proxy`: logrotate creates the copy, chowns it to the log's owner and then copies
# the log's ACL onto it, which only the file's owner (or CAP_FOWNER, not granted) may do. As
# root it failed there, leaving an empty 0600 copy and the log untouched, every night. As the
# owner it needs no extra capability (seteuid via SETUID/SETGID).
# Those empty copies, left by images up to 7.3.9, would otherwise be renamed to *.backup on
# every run and never expire: remove them, but only empty files with logrotate's names
# (notifempty means a real rotation is never empty).
leftovers=$(find /var/log/squid -maxdepth 1 -type f -empty \
    \( -name 'access.log.[0-9]*' -o -name 'cache.log.[0-9]*' \) -print -delete | wc -l)
if [ "${leftovers}" -gt 0 ]; then
    echo "linuxmuster-squid: removed ${leftovers} empty file(s) left by failed log rotations" >&2
fi
# One line per failed run in the container log (no flood): the error count and the first one.
( while true; do
      if ! lr_out=$(logrotate -s /var/log/squid/.logrotate.state "${RUN}/logrotate.conf" 2>&1); then
          lr_errors=$(printf '%s\n' "${lr_out}" | grep -c '^error:' || true)
          lr_first=$(printf '%s\n' "${lr_out}" | grep -m1 '^error:' \
              || printf '%s\n' "${lr_out}" | grep -m1 . || true)
          echo "linuxmuster-squid: logrotate failed (${lr_errors} error(s)), first: ${lr_first}" >&2
      fi
      sleep 3600
  done ) &

echo "linuxmuster-squid: instance='${INSTANCE}' fqdn='${VISIBLE_HOSTNAME}' group='${AD_GROUP}@${REALM}' port=${HTTP_PORT} krb5_clockskew=${KRB5_CLOCKSKEW_SECONDS}s" >&2
exec squid -N -d1 -f "${CONF}"

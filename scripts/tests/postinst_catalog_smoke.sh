#!/bin/bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The postinst starts one catalog build in the background on an upgrade (lists a new package
# brings apply at once), only while the nightly timer is enabled, and a failing start never
# fails the install. systemctl and deb-systemd-invoke are recording stand-ins; the service is
# reported inactive, so the update-all step is skipped.
#
# RUN AS ROOT in a throw-away ubuntu:24.04 container, NOT on a real host (it replaces
# systemctl through /usr/local/sbin):
#   docker run --rm -v "$PWD":/src -w /src ubuntu:24.04 \
#     bash scripts/tests/postinst_catalog_smoke.sh /src/<linuxmuster-squid_*.deb>
set -uo pipefail
DEB="${1:?usage: postinst_catalog_smoke.sh <deb>}"
LOG=/tmp/systemctl.log
fails=0
result() {  # <description> <0 = passed>
    if [ "$2" = 0 ]; then echo "  [PASS] $1"; else echo "  [FAIL] $1"; fails=$((fails + 1)); fi
}
check() {  # <description> <0|1 expected grep result> <pattern>
    if grep -q -- "$3" "$LOG" 2>/dev/null; then got=0; else got=1; fi
    if [ "$got" = "$2" ]; then echo "  [PASS] $1"; else echo "  [FAIL] $1"; fails=$((fails + 1)); fi
}
[ -f /.dockerenv ] || { echo "refusing to run outside a container"; exit 2; }
if ! { apt-get update -qq >/dev/null && apt-get install -y -qq "$DEB" >/dev/null 2>&1; }; then
    echo "first installation failed"; exit 1
fi

mkdir -p /run/systemd/system
cat > /usr/local/sbin/systemctl <<'STUB'
#!/bin/sh
echo "systemctl $*" >> /tmp/systemctl.log
case "$1" in
    is-enabled) cat /tmp/timer-state 2>/dev/null || echo enabled ;;
    is-active) exit 3 ;;
    start) [ -e /tmp/start-fails ] && exit 1 ;;
esac
exit 0
STUB
cp /usr/local/sbin/systemctl /usr/local/sbin/deb-systemd-invoke
chmod 755 /usr/local/sbin/systemctl /usr/local/sbin/deb-systemd-invoke

echo "== upgrade (reinstall), timer enabled =="
: > "$LOG"
dpkg -i "$DEB" >/dev/null 2>&1; rc=$?
result "configure rc 0 (got $rc)" "$rc"
check "catalog build started without blocking" 0 "start --no-block linuxmuster-squid-catalog.service"

echo "== upgrade, timer disabled by the admin =="
: > "$LOG"; echo disabled > /tmp/timer-state
dpkg -i "$DEB" >/dev/null 2>&1
check "no catalog build" 1 "linuxmuster-squid-catalog.service"
rm -f /tmp/timer-state

echo "== upgrade, the start fails =="
: > "$LOG"; touch /tmp/start-fails
out=$(dpkg -i "$DEB" 2>&1); rc=$?
result "configure rc 0 despite the failed start (got $rc)" "$rc"
printf '%s' "$out" | grep -q "catalog update not started"
result "the failed start is named" $?
rm -f /tmp/start-fails

echo "== fresh installation =="
dpkg --purge linuxmuster-squid >/dev/null 2>&1
: > "$LOG"
dpkg -i "$DEB" >/dev/null 2>&1
check "no catalog build on a new installation" 1 "linuxmuster-squid-catalog.service"

echo "postinst catalog smoke: $fails failure(s)"
[ "$fails" = 0 ]

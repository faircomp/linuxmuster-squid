#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The built linuxmuster-squid-webui .deb with real systemd (container with systemd as PID 1):
# install enables and starts the bridge's socket; the first connection starts the service as
# root through socket activation (LISTEN_FDS); the bridge takes the caller from SO_PEERCRED of
# the systemd-passed socket (a local user claiming someone else: 403; an unknown UID: 403; root
# without the AD: a German-mappable 503 'directory', no traceback); an upgrade (reinstall)
# keeps it running; remove stops it; purge leaves nothing.
# usage: webui_bridge_systemd.sh <linuxmuster-squid-webui_*.deb>     Exit code = failed checks.
set -euo pipefail
DEB="$(readlink -f "${1:?usage: $0 <linuxmuster-squid-webui .deb>}")"
NAME="lmnsquid-bridge-sd-$$"
IMG=ubuntu:24.04@sha256:008173c23f95b170204355c12626cb5a965d779a7e1283b09e9cffbb1bf33ca3
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --name "$NAME" --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -v "$DEB:/pkg/webui.deb:ro" --tmpfs /run --tmpfs /run/lock "$IMG" \
    bash -c 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq systemd systemd-sysv python3-yaml >/dev/null && exec /sbin/init' >/dev/null
for _ in $(seq 1 120); do
    docker exec "$NAME" sh -c 'systemctl is-system-running 2>/dev/null | grep -qE "running|degraded"' && break
    sleep 2
done
docker exec -i "$NAME" bash -s <<'IN'
set -u
fails=0
ok() { echo "  [PASS] $*"; }
no() { echo "  [FAIL] $*"; fails=$((fails + 1)); }
ask() {  # <run as user> <identity> -> "<status> <error>"
    runuser -u "$1" -- python3 -I -c '
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.connect("/run/linuxmuster-squid-webui/activity.sock")
s.sendall(json.dumps({"v": 1, "identity": sys.argv[1], "method": "GET", "path": "scope", "query": {}, "body": {}}).encode())
s.shutdown(socket.SHUT_WR); raw = b""
while (c := s.recv(65536)): raw += c
a = json.loads(raw); print(a["status"], a["data"].get("error", "-"))' "$2" 2>&1 | tail -1
}
useradd -M -u 2001 dslehr01
# Docker's Ubuntu images forbid starting services from maintainer scripts; a server does not
rm -f /usr/sbin/policy-rc.d
# install (its dependencies are the WebUI's; the bridge needs python3 and yaml only)
DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends /pkg/webui.deb >/var/tmp/install.log 2>&1 || true
[ "$(systemctl is-enabled linuxmuster-squid-webui-activity.socket)" = enabled ] && ok "socket enabled" || no "socket not enabled"
[ "$(systemctl is-active linuxmuster-squid-webui-activity.socket)" = active ] && ok "socket active" || no "socket not active"
[ "$(systemctl is-active linuxmuster-squid-webui-activity.service)" = inactive ] && ok "service waits for the first request" || no "service already running"
mode=$(stat -c %a /run/linuxmuster-squid-webui/activity.sock); [ "$mode" = 666 ] && ok "socket 0666" || no "socket mode $mode"
r=$(ask dslehr01 pgmadmin); [ "$r" = "403 identity" ] && ok "local user claiming another identity: $r" || no "claim: $r"
[ "$(systemctl is-active linuxmuster-squid-webui-activity.service)" = active ] && ok "service started by socket activation" || no "service not started"
[ "$(systemctl show -p User --value linuxmuster-squid-webui-activity.service)" = "" ] && ok "service runs as root" || no "service user"
r=$(ask nobody ""); case "$r" in "403 "*|"503 directory") ok "nobody gets no data: $r";; *) no "nobody: $r";; esac  # 403 with an AD
r=$(ask root pgmadmin); [ "$r" = "503 directory" ] && ok "root without an AD: $r" || no "root: $r"
journalctl -u linuxmuster-squid-webui-activity.service --no-pager | grep -q "Traceback" && no "traceback in the journal" || ok "no traceback in the journal"
# upgrade = reinstall of the same package: still enabled, answers
DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends /pkg/webui.deb >>/var/tmp/install.log 2>&1 || true
r=$(ask dslehr01 pgmadmin); [ "$r" = "403 identity" ] && ok "after upgrade: $r" || no "after upgrade: $r"
dpkg -r --force-depends linuxmuster-squid-webui >/dev/null 2>&1 || true
[ "$(systemctl is-active linuxmuster-squid-webui-activity.socket)" != active ] && ok "remove stops the socket" || no "socket still active after remove"
[ ! -e /run/linuxmuster-squid-webui/activity.sock ] && ok "socket file gone" || no "socket file left"
dpkg -P --force-depends linuxmuster-squid-webui >/dev/null 2>&1 || true
left=$(find /etc/systemd /var/lib/systemd/deb-systemd-helper-enabled /etc/linuxmuster-squid-webui -name '*squid-webui*' 2>/dev/null | tr '\n' ' ')
[ -z "$left" ] && ok "purge leaves nothing" || no "left after purge: $left"
echo "$fails failed"
exit "$fails"
IN

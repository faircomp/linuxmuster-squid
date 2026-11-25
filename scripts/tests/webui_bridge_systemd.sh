#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The built linuxmuster-squid-webui .deb with real systemd (container with systemd as PID 1) and
# the real linuxmusterTools (lmn73) plus samba's `net`:
#  * install enables and starts the bridge's socket; the first connection starts the service as
#    root through socket activation; SO_PEERCRED through the systemd-passed socket;
#  * the AD part under the shipped unit's sandbox (lab B1): linuxmusterTools is imported (it runs
#    `net conf list`) by systemd-run with exactly the [Service] sandbox options of the unit, and
#    a bridge request reaches the LDAP step (no LDAP server here: 503 "directory", German text);
#  * failures are logged with UID and identity, never a raw exception class to the caller;
#  * reinstall keeps it working; remove, purge and a downgrade to a build without the bridge
#    leave nothing listening and no dangling symlink.
# usage: webui_bridge_systemd.sh <linuxmuster-squid-webui_*.deb>     Exit code = failed checks.
# Needs Docker and the hub's upstream checkouts (linuxmuster-tools at lmn73, sophomorix4).
set -euo pipefail
DEB="$(readlink -f "${1:?usage: $0 <linuxmuster-squid-webui .deb>}")"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UPSTREAM="${LMNSQUID_UPSTREAM:-$(cd "$ROOT/../.." && pwd)/upstream}"
NAME="lmnsquid-bridge-sd-$$"
IMG=ubuntu:24.04@sha256:008173c23f95b170204355c12626cb5a965d779a7e1283b09e9cffbb1bf33ca3
WORK="$(mktemp -d)"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; rm -rf "$WORK"; }
trap cleanup EXIT
git -C "$UPSTREAM/linuxmuster-tools" archive origin/lmn73 usr/lib/python3/dist-packages/linuxmusterTools \
    | tar -C "$WORK" -x
git -C "$UPSTREAM/sophomorix4" archive origin/bionic sophomorix-samba/config-devel/sophomorix.ini \
    | tar -C "$WORK" -x
docker run -d --name "$NAME" --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -v "$DEB:/pkg/webui.deb:ro" -v "$WORK:/upstream:ro" --tmpfs /run --tmpfs /run/lock "$IMG" \
    bash -c 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends systemd systemd-sysv python3-yaml python3-ldap python3-configobj python3-magic python3-pexpect samba-common-bin iproute2 dbus >/dev/null && exec /sbin/init' >/dev/null
for _ in $(seq 1 150); do
    docker exec "$NAME" sh -c 'systemctl is-system-running 2>/dev/null | grep -qE "running|degraded"' && break
    sleep 2
done
docker exec -i "$NAME" bash -s <<'IN'
set -u
fails=0
ok() { echo "  [PASS] $*"; }
no() { echo "  [FAIL] $*"; fails=$((fails + 1)); }
ask() {  # <run as user> <identity> -> "<status> <error> <message>"
    runuser -u "$1" -- python3 -I -c '
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.connect("/run/linuxmuster-squid-webui/activity.sock")
s.sendall(json.dumps({"v": 1, "identity": sys.argv[1], "method": "GET", "path": "scope", "query": {}, "body": {}}).encode())
s.shutdown(socket.SHUT_WR); raw = b""
while (c := s.recv(65536)): raw += c
a = json.loads(raw); print(a["status"], a["data"].get("error", "-"), a["data"].get("message", ""))' "$2" 2>&1 | tail -1
}
UNIT=/lib/systemd/system/linuxmuster-squid-webui-activity.service
SOCKET=linuxmuster-squid-webui-activity.socket
SERVICE=linuxmuster-squid-webui-activity.service
nothing_left() {  # <when>
    if ss -xlH | grep -q activity.sock; then no "$1: something still listens"; else ok "$1: nothing listens"; fi
    [ "$(systemctl is-active "$SOCKET" 2>/dev/null)" != active ] && ok "$1: socket unit not active" || no "$1: socket unit active"
    dangling=$(find /etc/systemd/system -xtype l 2>/dev/null | tr '\n' ' ')
    [ -z "$dangling" ] && ok "$1: no dangling symlink" || no "$1: dangling symlinks: $dangling"
    left=$(find /etc/systemd /var/lib/systemd/deb-systemd-helper-enabled -name '*squid-webui*' 2>/dev/null | tr '\n' ' ')
    [ -z "$left" ] && ok "$1: no enable state left" || no "$1: left: $left"
}
# the school server's files linuxmusterTools reads when it is imported
cp -r /upstream/usr/lib/python3/dist-packages/linuxmusterTools /usr/lib/python3/dist-packages/
mkdir -p /usr/share/sophomorix/devel /etc/linuxmuster/sophomorix/default-school /etc/linuxmuster/webui \
    /var/lib/linuxmuster /etc/linuxmuster/.secret
cp /upstream/sophomorix-samba/config-devel/sophomorix.ini /usr/share/sophomorix/devel/
: > /etc/linuxmuster/sophomorix/default-school/devices.csv
printf '[setup]\nschoolname = Test\n' > /var/lib/linuxmuster/setup.ini
printf 'linuxmuster:\n  ldap:\n    binddn: cn=x\n    bindpw: x\n    searchdn: dc=dev,dc=lmschule,dc=de\n' > /etc/linuxmuster/webui/config.yml
printf 'Muster!\n' > /etc/linuxmuster/.secret/administrator; chmod 600 /etc/linuxmuster/.secret/administrator
printf '[global]\n  realm = DEV.LMSCHULE.DE\n  workgroup = DEV\n  netbios name = SERVER\n  server role = active directory domain controller\n' > /etc/samba/smb.conf
useradd -M -u 2001 dslehr01
# Docker's Ubuntu images forbid starting services from maintainer scripts; a server does not
rm -f /usr/sbin/policy-rc.d

DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends /pkg/webui.deb >/var/tmp/install.log 2>&1 || true
[ "$(systemctl is-enabled $SOCKET)" = enabled ] && ok "socket enabled" || no "socket not enabled"
[ "$(systemctl is-active $SOCKET)" = active ] && ok "socket active" || no "socket not active"
[ "$(systemctl is-active $SERVICE)" = inactive ] && ok "service waits for the first request" || no "service already running"
mode=$(stat -c %a /run/linuxmuster-squid-webui/activity.sock); [ "$mode" = 666 ] && ok "socket 0666" || no "socket mode $mode"

# --- B1: the AD part under exactly the shipped unit's sandbox
props=()
while IFS= read -r line; do props+=(-p "$line"); done < <(
    sed -n '/^\[Service\]/,/^\[/p' "$UNIT" | grep -E '^[A-Z][A-Za-z]+=' \
        | grep -vE '^(Type|ExecStart|Restart|RestartSec)=')
echo "    sandbox of the unit: ${props[*]}"
out=$(systemd-run --quiet --wait --pipe --collect "${props[@]}" /usr/bin/python3 -I -c \
    'import linuxmusterTools.ldapconnector; print("imported")' 2>&1 | tail -3)
case "$out" in *imported*) ok "linuxmusterTools (net conf list) imports under the unit's sandbox";;
    *) no "linuxmusterTools import under the unit's sandbox: $out";; esac
r=$(ask root pgmadmin)
case "$r" in "503 directory Das Benutzerverzeichnis"*) ok "root, AD without LDAP server: $r";; *) no "root: $r";; esac
journalctl -u $SERVICE --no-pager > /var/tmp/journal.txt
grep -q "the AD could not be read (/users/pgmadmin)" /var/tmp/journal.txt \
    && ok "the bridge got to the LDAP step (import and net conf list worked)" \
    || no "the bridge did not reach LDAP: $(grep -E 'cannot be imported|Error' /var/tmp/journal.txt | tail -2)"
grep -q "Could not determine network interfaces" /var/tmp/journal.txt && no "net conf list failed in the unit" || ok "no netlink failure"
grep -q "uid=0 identity=pgmadmin GET scope -> 503" /var/tmp/journal.txt && ok "failed request logged with UID and identity" || no "failed request without UID/identity in the journal"
grep -qE "CalledProcessError|Traceback" <<<"$r" && no "exception class reaches the caller: $r" || ok "no exception class in the answer"

# --- identity from the kernel through the systemd socket
r=$(ask dslehr01 pgmadmin); case "$r" in "403 identity"*) ok "local user claiming another identity: 403";; *) no "claim: $r";; esac
[ "$(systemctl is-active $SERVICE)" = active ] && ok "service started by socket activation" || no "service not started"
[ "$(systemctl show -p User --value $SERVICE)" = "" ] && ok "service runs as root" || no "service user"
r=$(ask nobody ""); case "$r" in "403 "*|"503 directory"*) ok "nobody gets no data: ${r%% *}";; *) no "nobody: $r";; esac
grep -q "uid=2001 identity=- GET scope -> 403" <(journalctl -u $SERVICE --no-pager) && ok "refusal logged with the UID" || no "refusal not logged"

# --- reinstall (upgrade to the same version)
DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends /pkg/webui.deb >>/var/tmp/install.log 2>&1 || true
r=$(ask dslehr01 pgmadmin); case "$r" in "403 identity"*) ok "after reinstall: 403";; *) no "after reinstall: $r";; esac

# --- remove, purge
dpkg -r --force-depends linuxmuster-squid-webui >/dev/null 2>&1 || true
nothing_left "remove"
dpkg -P --force-depends linuxmuster-squid-webui >/dev/null 2>&1 || true
nothing_left "purge"
[ ! -e /etc/linuxmuster-squid-webui ] && ok "purge: configuration gone" || no "purge: /etc/linuxmuster-squid-webui left"

# --- downgrade to a build without the bridge (same name, no units): as the lab did
DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends /pkg/webui.deb >>/var/tmp/install.log 2>&1 || true
ask dslehr01 "" >/dev/null
mkdir -p /var/tmp/old/DEBIAN /var/tmp/old/usr/lib/linuxmuster-webui/plugins/lmn_squid
v=$(dpkg-query -W -f '${Version}' linuxmuster-squid-webui)
printf 'Package: linuxmuster-squid-webui\nVersion: %s\nArchitecture: all\nMaintainer: test <t@example.invalid>\nDescription: build without the bridge\n' "$v" > /var/tmp/old/DEBIAN/control
echo "name: lmn_squid" > /var/tmp/old/usr/lib/linuxmuster-webui/plugins/lmn_squid/plugin.yml
dpkg-deb --root-owner-group -b /var/tmp/old /var/tmp/old.deb >/dev/null
DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends /var/tmp/old.deb >>/var/tmp/install.log 2>&1 || true
# the postrm's check job: done when its script is gone and no such job runs any more
for _ in $(seq 1 30); do
    [ ! -e /run/linuxmuster-squid-webui-bridge-check.sh ] \
        && ! systemctl list-units --no-legend 'linuxmuster-squid-webui-bridge-check-*' | grep -q . && break
    sleep 1
done
journalctl --no-pager -u 'linuxmuster-squid-webui-bridge-check-*' | tail -5 | sed 's/^/    job: /'
grep -iE "warn|error|postrm" /var/tmp/install.log | tail -5 | sed 's/^/    dpkg: /'
nothing_left "downgrade to a build without the bridge"
echo "$fails failed"
exit "$fails"
IN

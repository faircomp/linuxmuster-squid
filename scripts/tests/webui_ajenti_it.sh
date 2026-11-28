#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The WebUI plugin in the real WebUI core (aj 2.2.16 like the lab, with the real upstream
# lmn_common and linuxmusterTools), in a throw-away container: the sidebar for every role,
# the activity view in forked gevent workers demoted to the teacher's and the student's UIDs,
# through the activity bridge (root, SO_PEERCRED) against a real control plane.
# Argument "broken": lmn_common fails at import; the sidebar must still build.
# Needs Docker and the upstream checkouts in ../../upstream (linuxmuster-webui7 and
# linuxmuster-tools at lmn73, sophomorix4 at bionic). Exit code = failed checks.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HUB="$(cd "$ROOT/../.." && pwd)"
UPSTREAM="${LMNSQUID_UPSTREAM:-$HUB/upstream}"
IMG=lmnsquid-ajenti-it:aj2.2.16
docker image inspect "$IMG" >/dev/null 2>&1 || docker build -q -t "$IMG" "$ROOT/scripts/tests/webui_ajenti_it" >/dev/null
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
# the upstream plugin and tools at lmn73, exported from git (no working-tree changes)
git -C "$UPSTREAM/linuxmuster-webui7" archive origin/lmn73 usr/lib/linuxmuster-webui/plugins/lmn_common \
    | tar -C "$WORK" -x
git -C "$UPSTREAM/linuxmuster-tools" archive origin/lmn73 usr/lib/python3/dist-packages/linuxmusterTools \
    | tar -C "$WORK" -x
# sophomorix.ini, which linuxmusterTools reads when imported (sophomorix4, branch bionic)
git -C "$UPSTREAM/sophomorix4" archive origin/bionic sophomorix-samba/config-devel/sophomorix.ini \
    | tar -C "$WORK" -x
OUT=()  # LMNSQUID_IT_OUT=<dir>: screenshots of failed browser steps
if [ -n "${LMNSQUID_IT_OUT:-}" ]; then mkdir -p "$LMNSQUID_IT_OUT"; OUT=(-v "$(readlink -f "$LMNSQUID_IT_OUT"):/out"); fi
docker run --rm "${OUT[@]}" -v "$ROOT:/src:ro" -v "$WORK:/upstream:ro" -e TZ=Europe/Berlin "$IMG" bash -c '
set -e
PY=/opt/linuxmuster/bin/python3
SITE=$($PY -c "import site; print(site.getsitepackages()[0])")
cp -r /upstream/usr/lib/python3/dist-packages/linuxmusterTools "$SITE/"
# the control plane reads its version from the package metadata (importlib.metadata); a tree
# without an installed lmnsquid (an export, not a checkout with .venv) gets it from the changelog
VER=$(sed -n "1s/.*(\(.*\)).*/\1/p" /src/debian/changelog)
mkdir -p "$SITE/lmnsquid-$VER.dist-info"
printf "Metadata-Version: 2.1\nName: lmnsquid\nVersion: %s\n" "$VER" > "$SITE/lmnsquid-$VER.dist-info/METADATA"
mkdir -p /plugins /etc/linuxmuster/webui /etc/samba /var/lib/linuxmuster /usr/share/sophomorix/devel
cp /upstream/sophomorix-samba/config-devel/sophomorix.ini /usr/share/sophomorix/devel/
mkdir -p /etc/linuxmuster/sophomorix/default-school
: > /etc/linuxmuster/sophomorix/default-school/devices.csv
printf "[setup]\nschoolname = Test\nservername = server\ndomainname = dev.lmschule.de\nrealm = DEV.LMSCHULE.DE\nserverip = 10.0.0.1\n" > /var/lib/linuxmuster/setup.ini
cp -r /upstream/usr/lib/linuxmuster-webui/plugins/lmn_common /plugins/
cp -r /src/scripts/tests/webui_ajenti_it/it_auth /plugins/
[ "${1:-}" = broken ] && sed -i "1i raise RuntimeError(\"lmn_common broken on purpose\")" /plugins/lmn_common/__init__.py
$PY -I /src/webui/build_plugin.py /src/webui/lmn_squid /plugins/lmn_squid
# what lmn_common and linuxmusterTools read when they are imported
printf "linuxmuster:\n  ldap:\n    binddn: cn=x\n    bindpw: x\n    searchdn: dc=dev,dc=lmschule,dc=de\n" > /etc/linuxmuster/webui/config.yml
printf "[global]\n  realm = DEV.LMSCHULE.DE\n  workgroup = DEV\n  netbios name = SERVER\n" > /etc/samba/smb.conf
printf "#!/bin/sh\nexit 0\n" > /usr/bin/net && chmod 755 /usr/bin/net
useradd -u 2001 -M dslehr01; useradd -u 3001 -M dsextra01
# the proxies: one real control plane; the connection file root-only, as on the server
$PY /src/scripts/tests/webui_ajenti_it/cp_server.py > /var/tmp/cp.log 2>&1 &
for i in $(seq 1 50); do $PY -c "import socket; socket.create_connection((\"127.0.0.1\", 18080))" 2>/dev/null && break; sleep 0.2; done
mkdir -p /etc/linuxmuster-squid-webui && chmod 700 /etc/linuxmuster-squid-webui
# a long display name without a break opportunity (like a host name): the table of "Filter per
# school" is then wider than the dialog and scrolls sideways (browser.py checks its buttons)
printf "version: 1\nconnections:\n- name: lab\n  display_name: proxygesamtschulemusterstadt.gebaeudenord.schulnetz.example\n  url: http://127.0.0.1:18080\n  token: it-token-0123456789abcdef0123456789\n  schools: [default-school]\n" > /etc/linuxmuster-squid-webui/config.yml
chmod 600 /etc/linuxmuster-squid-webui/config.yml
cat > /var/tmp/ad.json <<JSON
{"users": [
 {"sAMAccountName": "global-admin", "sophomorixRole": "globaladministrator", "sophomorixSchoolname": "global"},
 {"sAMAccountName": "pgmadmin", "sophomorixRole": "schooladministrator", "sophomorixSchoolname": "default-school"},
 {"sAMAccountName": "dslehr01", "sophomorixRole": "teacher", "sophomorixSchoolname": "default-school", "schoolclasses": ["5a"]},
 {"sAMAccountName": "s5a1", "sophomorixRole": "student", "sophomorixSchoolname": "default-school", "schoolclasses": ["5a"]},
 {"sAMAccountName": "s5a2", "sophomorixRole": "student", "sophomorixSchoolname": "default-school", "schoolclasses": ["5a"]},
 {"sAMAccountName": "s6b1", "sophomorixRole": "student", "sophomorixSchoolname": "default-school", "schoolclasses": ["6b"]},
 {"sAMAccountName": "dsextra01", "sophomorixRole": "student", "sophomorixSchoolname": "default-school", "schoolclasses": ["5a"]}
]}
JSON
mkdir -p /run/linuxmuster-squid-webui
$PY -I /plugins/lmn_squid/bridge.py --directory-json /var/tmp/ad.json > /var/tmp/bridge.log 2>&1 &
for i in $(seq 1 50); do [ -S /run/linuxmuster-squid-webui/activity.sock ] && break; sleep 0.1; done
rc=0
if [ "${1:-}" = broken ]; then
  $PY /src/scripts/tests/webui_ajenti_it/it.py --broken-lmn-common || rc=$?
else
  $PY /src/scripts/tests/webui_ajenti_it/it.py || rc=$?
  # the bridge on its own, asked by processes running as the teacher and the student (SO_PEERCRED)
  PEER="$PY -I /src/scripts/tests/webui_ajenti_it/peer.py"
  T=$(date +%s); B="{\"since\": $((T - 3600)), \"until\": $((T + 60))}"
  expect() {  # <want> <user> <args..>
    want=$1; user=$2; shift 2
    got=$(runuser -u "$user" -- $PEER "$@" 2>&1 | tail -1)
    if [ "$got" = "$want" ]; then echo "  [PASS] bridge as $user: $* -> $got"
    else echo "  [FAIL] bridge as $user: $* -> $got (want $want)"; rc=$((rc + 1)); fi
  }
  expect "200 - 3" dslehr01 "" POST query/users "$B"
  expect "200 - 3" dslehr01 dslehr01 POST query/users "$B"
  expect "403 identity -" dslehr01 pgmadmin POST query/users "$B"
  expect "403 identity -" dslehr01 root GET scope
  expect "403 identity -" dslehr01 "" POST admin/forget
  expect "403 scope -" dsextra01 "" GET scope
  expect "403 scope -" dsextra01 "" POST query/users "$B"
  expect "403 scope -" nobody "" GET scope
  # school-wide without a group: the whole school as the proxies saw it, the teacher who
  # browsed included (E3 hides teachers in class and project lists only; reported 2026-11-25)
  expect "200 - 5" root pgmadmin POST query/users "$B"
  echo "-- bridge log (kernel UID per request)"; cat /var/tmp/bridge.log
  # every page in a real browser against the real ajenti-panel (same flags as linuxmuster-webui)
  mkdir -p /etc/ajenti
  cat > /etc/ajenti/config.yml <<YML
auth: {allow_sudo: false, emails: {}, provider: it, users: null}
bind: {host: 127.0.0.1, mode: tcp, port: 8000}
color: default
language: de
max_sessions: 50
session_max_time: 3600
name: server.lmn.lan
restricted_user: nobody
logo: /plugins/lmn_common/resources/img/logo-full.png
view: {plugin: lmn_common, filepath: resources/content/main_view.html}
ssl: {enable: false, certificate: null, fqdn_certificate: null, client_auth: {enable: false, force: false, certificates: []}}
email: {enable: false}
YML
  $PY /opt/linuxmuster/bin/ajenti-panel -c /etc/ajenti/config.yml --stock-plugins --plugins /plugins > /var/tmp/panel.log 2>&1 &
  for i in $(seq 1 60); do $PY -c "import socket; socket.create_connection((\"127.0.0.1\", 8000))" 2>/dev/null && break; sleep 0.5; done
  echo "-- browser (headless Chromium, every page and role)"
  $PY /src/scripts/tests/webui_ajenti_it/browser.py || rc=$((rc + 1))
  grep -E "Traceback|ERROR" /var/tmp/panel.log | grep -v "Samba doesn" | head -5
  if grep -q "uid=2001 identity=dslehr01 POST query/day" /var/tmp/bridge.log \
     && grep -q "uid=0 identity=pgmadmin POST query/users" /var/tmp/bridge.log; then
    echo "  [PASS] the WebUI workers reached the bridge with the teacher UID and root for the admin"
  else
    echo "  [FAIL] bridge UIDs"; rc=$((rc + 1))
  fi
fi
exit $rc
' -- "${1:-}"

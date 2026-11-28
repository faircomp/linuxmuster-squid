#!/bin/bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install smoke of linuxmuster-squid-webui WITHOUT linuxmuster-webui7 (CI has no school server):
# the package is installed with --force-depends next to stand-ins of the two WebUI commands its
# maintainer scripts call (merge-permissions.py, sophomorix-ui), which only record that they
# ran and what they saw. Checks: the shipped file tree and modes, permissions.yml grants the
# management to the global administrator only and the activity view (ADR-023) to global and school
# administrators and teachers, configure/remove/purge run the WebUI steps in the right state,
# the token directory is 0700, prerm removes the WebUI's __pycache__, purge removes the
# configuration, and a configure without any WebUI piece present still succeeds.
# What it cannot show (needs the lab): the WebUI loading the plugin, sophomorix-ui writing
# LDAP, the menu and the 403 for other roles in a real session.
#
# Usage (as root, on a throwaway system): webui_deb_smoke.sh <linuxmuster-squid-webui_*.deb>
set -euo pipefail

DEB="$(realpath "$1")"
PKG=linuxmuster-squid-webui
PLUGIN=/usr/lib/linuxmuster-webui/plugins/lmn_squid
MERGE=/usr/lib/linuxmuster-webui/etc/update_scripts/merge-permissions.py
SOPHO=/usr/local/sbin/sophomorix-ui
LOG=/tmp/webui-smoke.log
fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }

[ "$(id -u)" = 0 ] || fail "run as root"
[ -f "$DEB" ] || fail "no such package: $1"
dpkg-deb -f "$DEB" Package | grep -qx "$PKG" || fail "$DEB is not $PKG"

# --- the file tree -----------------------------------------------------------------------
listing="$(dpkg-deb -c "$DEB" | awk '{print $1, $2, $6}')"
for f in __init__.py main.py views.py client.py connections.py plugin.yml permissions.yml \
         resources/build/all.js resources/build/all.css resources/js/module.es \
         resources/js/routing.es resources/js/controllers/index.controller.es \
         resources/partial/index.html locale/de/LC_MESSAGES/app.js locale/de/LC_MESSAGES/app.po; do
    grep -qx -- "-rw-r--r-- root/root .$PLUGIN/$f" <<< "$listing" || fail "missing or wrong mode: $f"
done
SHARE=./usr/share/linuxmuster-squid-webui
grep -qx -- "-rwxr-xr-x root/root $SHARE/provision-keytab.sh" <<< "$listing" \
    || fail "provision-keytab.sh missing or not 0755"
bundled="$(awk '{print $3}' <<< "$listing" | grep -E "^$SHARE/linuxmuster-squid_[^/]+_amd64\.deb$" || true)"
[ "$(wc -l <<< "$bundled")" = 1 ] && [ -n "$bundled" ] || fail "no single bundled control-plane .deb"
grep -qx -- "-rw-r--r-- root/root $bundled.sha256" <<< "$listing" || fail "bundled .deb without .sha256"
if grep -v ' \./usr/share/doc/' <<< "$listing" | grep -v " $SHARE/provision-keytab.sh\$" \
        | grep -Ev '^(-rw-r--r--|drwxr-xr-x) root/root ' ; then
    fail "file with another mode or owner (above)"
fi
ok "file tree: plugin files 0644 root:root, provision-keytab.sh 0755, bundled .deb with sha256"

# --- permissions.yml: management global administrators only, activity view ADR-023 ------------
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
dpkg-deb -x "$DEB" "$tmp/x"
awk '
    /^[a-z]+:$/ { role = substr($0, 1, length($0) - 1); roles[role] = 1; next }
    /^- / {
        value = ($0 ~ /: true.$/) ? "true" : (($0 ~ /: false.$/) ? "false" : "bad")
        if (value == "bad") { print "bad line: " $0; bad = 1 }
        # the activity view (lm:squid:activity, its sidebar entry) is for global and school
        # administrators and teachers; everything else (management) for global administrators
        if ($0 ~ /squid-activity|squid:activity/)
            allowed = (role == "globaladministrator" || role == "schooladministrator" || role == "teacher")
        else
            allowed = (role == "globaladministrator")
        if (allowed != (value == "true")) { print role ": " $0; bad = 1 }
        n[role]++
    }
    END {
        split("globaladministrator schooladministrator teacher student parent staff", want, " ")
        for (i in want) if (n[want[i]] != 5) { print "role " want[i] ": " n[want[i]] " entries"; bad = 1 }
        exit bad
    }' "$tmp/x$PLUGIN/permissions.yml" || fail "permissions.yml"
( cd "$tmp/x/${SHARE#./}" && sha256sum -c --status ./*.deb.sha256 ) || fail "bundled .deb does not match its sha256"
[ "$(dpkg-deb -f "$tmp/x/${bundled#./}" Package Version)" = "$(printf 'Package: linuxmuster-squid\nVersion: %s' "$(dpkg-deb -f "$DEB" Version)")" ] \
    || fail "bundled .deb is not linuxmuster-squid of the same version"
ok "bundled control plane: same version, sha256 matches"
ok "permissions.yml: management only for globaladministrator, activity view for global/school administrators and teachers"

# --- configure without any WebUI piece ----------------------------------------------------
rm -f "$MERGE" "$SOPHO"
dpkg --force-depends -i "$DEB" > "$LOG" 2>&1 || { cat "$LOG"; fail "install without WebUI"; }
[ "$(stat -c %a /etc/linuxmuster-squid-webui)" = 700 ] || fail "config dir not 0700"
ok "configure without the WebUI's commands succeeds; /etc/linuxmuster-squid-webui is 0700"

# --- configure / remove / purge with recording stand-ins -----------------------------------
mkdir -p "$(dirname "$MERGE")"
cat > "$MERGE" <<'PY'
import os
plugins = "/usr/lib/linuxmuster-webui/plugins"
entries = os.listdir(plugins) if os.path.isdir(plugins) else []
found = sorted(p for p in entries if os.path.isfile(os.path.join(plugins, p, "permissions.yml")))
with open("/tmp/webui-smoke.merge", "a") as fh:
    fh.write(" ".join(found) + "\n")
PY
printf '#!/bin/sh\necho ran >> /tmp/webui-smoke.sophomorix\n' > "$SOPHO"
chmod 755 "$SOPHO"
rm -f /tmp/webui-smoke.merge /tmp/webui-smoke.sophomorix
dpkg --force-depends -i "$DEB" > "$LOG" 2>&1 || { cat "$LOG"; fail "reinstall"; }
[ "$(tail -n 1 /tmp/webui-smoke.merge)" = lmn_squid ] || fail "postinst: merge did not see the plugin"
grep -qx ran /tmp/webui-smoke.sophomorix || fail "postinst: sophomorix-ui not run"
ok "configure: merge-permissions saw lmn_squid, sophomorix-ui ran"

printf 'connections: []\n' > /etc/linuxmuster-squid-webui/config.yml
mkdir -p "$PLUGIN/__pycache__" && : > "$PLUGIN/__pycache__/views.cpython-312.pyc"
rm -f /tmp/webui-smoke.merge /tmp/webui-smoke.sophomorix
dpkg -r "$PKG" > "$LOG" 2>&1 || { cat "$LOG"; fail "remove"; }
[ ! -e "$PLUGIN" ] || fail "remove left $PLUGIN behind"
[ -f /tmp/webui-smoke.merge ] && [ "$(tail -n 1 /tmp/webui-smoke.merge)" = "" ] \
    || fail "postrm: merge did not run or still saw the plugin"
grep -qx ran /tmp/webui-smoke.sophomorix || fail "postrm: sophomorix-ui not run"
[ -f /etc/linuxmuster-squid-webui/config.yml ] || fail "remove deleted the configuration"
ok "remove: plugin directory gone (with __pycache__), permissions merged without it, config kept"

dpkg -P "$PKG" > "$LOG" 2>&1 || { cat "$LOG"; fail "purge"; }
[ ! -e /etc/linuxmuster-squid-webui ] || fail "purge left /etc/linuxmuster-squid-webui"
ok "purge: configuration removed"
rm -f "$MERGE" "$SOPHO" /tmp/webui-smoke.merge /tmp/webui-smoke.sophomorix
echo "webui deb smoke: all checks passed"

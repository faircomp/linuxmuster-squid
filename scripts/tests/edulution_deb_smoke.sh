#!/bin/bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install smoke of linuxmuster-squid-edulution and its image tarball WITHOUT edulution (CI has
# no edulution host): first installed where no edulution is (the postinst must still succeed
# and say why nothing runs), then next to a stand-in of what `up` checks (edulution's
# directory with a docker-compose.yml, the forwardAuth middleware file, the Docker network
# edulution-ui_default): the image of the same build is loaded, `up` starts the container
# (read-only, no capabilities, no published port) until its health check is healthy and writes
# the Traefik route; a reinstall keeps it running; remove takes container and route away and
# keeps the data; purge removes volume, image, configuration and the project directory.
# What it cannot show (needs edulution, scripts/tests/edulution_it.sh and the lab): login,
# forwardAuth, the pages, the app tiles (register).
#
# Usage (as root, on a throwaway system with Docker and Compose v2):
#   edulution_deb_smoke.sh <linuxmuster-squid-edulution_*.deb> <image tarball (.tar.gz)>
set -euo pipefail

DEB="$(realpath "$1")"
TARBALL="$(realpath "$2")"
PKG=linuxmuster-squid-edulution
CONTAINER=edulution-plugin-lmn-squid
VOLUME=edulution-plugin-lmn-squid-data
NETWORK=edulution-ui_default
EDU=/srv/docker/edulution-ui
PROJECT=/srv/docker/edulution-plugin-lmn-squid
ROUTE=$EDU/data/traefik/config/plugin-lmn-squid.yml
SHARE=/usr/share/linuxmuster-squid-edulution
LOG=/tmp/edulution-smoke.log
fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }

[ "$(id -u)" = 0 ] || fail "run as root"
[ -f "$DEB" ] || fail "no such package: $1"
[ -f "$TARBALL" ] || fail "no such image tarball: $2"
dpkg-deb -f "$DEB" Package | grep -qx "$PKG" || fail "$DEB is not $PKG"
docker info >/dev/null 2>&1 || fail "Docker is not running"
docker compose version >/dev/null 2>&1 || fail "no docker compose (v2)"
[ ! -e "$EDU" ] || fail "$EDU exists: not a throwaway system"
version="$(dpkg-deb -f "$DEB" Version)"
image="linuxmuster-squid-edulution:$version"

# --- 1. no edulution on this host: configure succeeds and says why nothing runs -------------
apt-get install -y "$DEB" > "$LOG" 2>&1 || { cat "$LOG"; fail "install without edulution"; }
grep -q "keine edulution-Installation" "$LOG" || { cat "$LOG"; fail "postinst did not name the missing edulution"; }
test "$(command -v linuxmuster-squid-edulution)" = /usr/sbin/linuxmuster-squid-edulution \
    || fail "command not installed"
linuxmuster-squid-edulution --help > /dev/null || fail "--help"
for f in docker-compose.yml tested-versions traefik/plugin-lmn-squid.yml icons/squidproxy.svg \
         icons/internetnutzung.svg; do
    [ -f "$SHARE/$f" ] || fail "missing $SHARE/$f"
done
test -z "$(dpkg --verify "$PKG")" || fail "dpkg --verify"
[ ! -e "$PROJECT" ] && ! docker container inspect "$CONTAINER" >/dev/null 2>&1 \
    || fail "something was started without edulution"
ok "installed without edulution: postinst succeeds, nothing started"

# --- 2. next to an edulution stand-in: image of the same build, up, health, route -----------
mkdir -p "$EDU/data/traefik/config"
printf 'name: edulution-ui\nservices: {}\n' > "$EDU/docker-compose.yml"
printf '# version: v1.0\nhttp: {}\n' > "$EDU/data/traefik/config/edulution-keycloak-auth.yml"
docker network create "$NETWORK" > /dev/null
cleanup() {
    docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
    docker network rm "$NETWORK" > /dev/null 2>&1 || true
}
trap cleanup EXIT
docker load -i "$TARBALL" | tee -a "$LOG"
docker image inspect "$image" > /dev/null || fail "the tarball has no $image"
linuxmuster-squid-edulution up >> "$LOG" 2>&1 || { cat "$LOG"; fail "up"; }
health=""
for _ in $(seq 1 60); do
    health="$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || true)"
    [ "$health" = healthy ] && break
    sleep 2
done
[ "$health" = healthy ] || { docker logs "$CONTAINER" 2>&1 | tail -30; fail "container not healthy ($health)"; }
test "$(docker inspect -f '{{.Config.Image}}' "$CONTAINER")" = "$image" || fail "container image"
test "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$CONTAINER")" = true || fail "rootfs not read-only"
docker inspect -f '{{json .HostConfig.CapDrop}}' "$CONTAINER" | grep -q ALL || fail "capabilities not dropped"
test "$(docker inspect -f '{{json .HostConfig.PortBindings}}' "$CONTAINER")" = "{}" || fail "a published port"
docker inspect -f '{{json .NetworkSettings.Networks}}' "$CONTAINER" | grep -q "\"$NETWORK\"" \
    || fail "not on $NETWORK"
cmp -s "$ROUTE" "$SHARE/traefik/plugin-lmn-squid.yml" || fail "route file"
[ -f "$PROJECT/docker-compose.yml" ] && grep -q "LMNSQUID_EDU_IMAGE=$image" "$PROJECT/.env" \
    || fail "project directory"
ok "up: container healthy, read-only, no capabilities, no port, on $NETWORK; route written"

# --- 3. reinstall: the postinst runs up again, the container keeps running ------------------
apt-get install -y --reinstall "$DEB" >> "$LOG" 2>&1 || { cat "$LOG"; fail "reinstall"; }
test "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" = true || fail "not running after reinstall"
[ -f "$ROUTE" ] || fail "route gone after reinstall"
ok "reinstall: still running, route in place"

# --- 4. remove: container and route go, the data stays; purge removes everything -----------
apt-get remove -y "$PKG" >> "$LOG" 2>&1 || { cat "$LOG"; fail "remove"; }
! docker container inspect "$CONTAINER" >/dev/null 2>&1 || fail "container left after remove"
[ ! -e "$ROUTE" ] || fail "route left after remove"
docker volume inspect "$VOLUME" > /dev/null 2>&1 || fail "remove deleted the data volume"
ok "remove: container and route gone, data volume kept"
apt-get purge -y "$PKG" >> "$LOG" 2>&1 || { cat "$LOG"; fail "purge"; }
! docker volume inspect "$VOLUME" >/dev/null 2>&1 || fail "volume left after purge"
! docker image inspect "$image" >/dev/null 2>&1 || fail "image left after purge"
for d in "$PROJECT" /etc/linuxmuster-squid-edulution /var/lib/linuxmuster-squid-edulution; do
    [ ! -e "$d" ] || fail "$d left after purge"
done
[ -f "$EDU/docker-compose.yml" ] && [ -f "$EDU/data/traefik/config/edulution-keycloak-auth.yml" ] \
    || fail "purge touched edulution's own files"
ok "purge: volume, image, configuration, project directory gone; edulution's files untouched"
rm -rf "$EDU"
echo "edulution package smoke: all checks passed"

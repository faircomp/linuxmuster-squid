#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The edulution plugin as it runs on an edulution host, in throw-away containers (ADR-024):
#   - Traefik (v3, file provider) with the package's route file plugin-lmn-squid.yml verbatim and
#     the forwardAuth middleware edulution-keycloak-auth as edulution 2.3.117 writes it;
#   - edu-api's auth/verify as a stand-in (fixed tokens per test user, the real header contract);
#   - the plugin image built from this tree, started with the package's docker-compose.yml on a
#     network named edulution-ui_default, no published port;
#   - an OpenLDAP stand-in of the AD over LDAPS and a real control plane (fake Docker, TLS);
#   - checks of the header contract (api_checks.py) and headless Chromium over every page and
#     dialog for global admin, school admin, teacher and student (browser.py).
# Needs Docker and the images traefik:v3.7.19 and lmnsquid-ajenti-it:aj2.2.16 (webui_ajenti_it.sh
# builds the latter). Argument "broken": serve a page script with an error on purpose; the run
# must then fail (the counter-check that the browser test finds real errors).
# Exit code = failed checks. LMNSQUID_IT_OUT=<dir>: screenshots of failed browser steps.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IT="$ROOT/scripts/tests/edulution_it"
VER=$(sed -n '1s/.*(\(.*\)).*/\1/p' "$ROOT/debian/changelog")
IMG="linuxmuster-squid-edulution:it-$VER"
SUPPORT_IMG=lmnsquid-edu-it-support:1
TRAEFIK=traefik:v3.7.19
NET=edulution-ui_default
PROJ=edulution-plugin-lmn-squid-it
MODE="${1:-}"
WORK="$(mktemp -d)"
cleanup() {
    docker rm -f lmnsquid-edu-it-traefik lmnsquid-edu-it-support >/dev/null 2>&1 || true
    docker compose -p "$PROJ" -f "$ROOT/edulution/host/docker-compose.yml" --env-file "$WORK/.env" \
        down --volumes >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT
if docker network inspect "$NET" >/dev/null 2>&1; then
    echo "network $NET exists (a real edulution on this host?): refusing to run" >&2
    exit 2
fi
docker image inspect "$TRAEFIK" >/dev/null
docker image inspect lmnsquid-ajenti-it:aj2.2.16 >/dev/null 2>&1 \
    || docker build -q -t lmnsquid-ajenti-it:aj2.2.16 "$ROOT/scripts/tests/webui_ajenti_it" >/dev/null
docker image inspect "$SUPPORT_IMG" >/dev/null 2>&1 || docker build -q -t "$SUPPORT_IMG" "$IT" >/dev/null

# the plugin image from this tree; a placeholder package (the setup assistant is not run here)
mkdir -p "$WORK/deb"
: > "$WORK/deb/linuxmuster-squid_${VER}_amd64.deb"
if [ "$MODE" = broken ]; then
    # counter-check: a page script that throws at start; browser.py must report it
    mkdir "$WORK/tree"
    tar -C "$ROOT" --exclude=./.venv --exclude=./.git --exclude=./edulution/frontend/node_modules \
        --exclude=./edulution/frontend/dist -c . | tar -C "$WORK/tree" -x
    printf '\nthrow new Error("broken on purpose (edulution_it.sh broken)");\n' >> "$WORK/tree/edulution/frontend/src/manage.tsx"
    BUILD="$WORK/tree"
    IMG="$IMG-broken"
else
    BUILD="$ROOT"
fi
"$BUILD/edulution/build-image.sh" "$WORK/deb" "$IMG" >/dev/null

docker network create "$NET" >/dev/null
mkdir -p "$WORK/dyn" "$WORK/shared"
cp "$ROOT/edulution/host/traefik/plugin-lmn-squid.yml" "$WORK/dyn/"
cat > "$WORK/dyn/edulution-keycloak-auth.yml" <<'YML'
# version: v1.0
# Written by edulution-api on startup. Edits are overwritten on the next restart;
# set EDUI_INTERNAL_API_URL to change the address.

http:
  middlewares:
    edulution-keycloak-auth:
      forwardAuth:
        address: http://edu-api:3000/edu-api/auth/verify
        authResponseHeaders:
          - X-Auth-User
          - X-Auth-Groups
YML
docker run -d --name lmnsquid-edu-it-support --network "$NET" \
    --network-alias edu-api --network-alias ldap --network-alias cp \
    -v "$ROOT:/src:ro" -v "$IT:/it:ro" -v "$ROOT/scripts/tests/webui_bridge_systemd:/stub:ro" \
    -v "$WORK/shared:/shared" -e TZ=Europe/Berlin "$SUPPORT_IMG" sleep infinity >/dev/null
PY=/opt/linuxmuster/bin/python3
docker exec lmnsquid-edu-it-support bash -c "
    set -e
    SITE=\$($PY -c 'import site; print(site.getsitepackages()[0])')
    mkdir -p \"\$SITE/lmnsquid-$VER.dist-info\"
    printf 'Metadata-Version: 2.1\nName: lmnsquid\nVersion: %s\n' '$VER' > \"\$SITE/lmnsquid-$VER.dist-info/METADATA\"
    bash /it/slapd.sh
    nohup $PY /it/fake_edu_api.py > /var/tmp/edu.log 2>&1 &
    nohup $PY /it/cp_server.py > /var/tmp/cp.log 2>&1 &
    for i in \$(seq 1 100); do [ -s /shared/cp.fp ] && $PY -c 'import socket; socket.create_connection((\"127.0.0.1\", 18443))' 2>/dev/null && exit 0; sleep 0.2; done
    cat /var/tmp/cp.log; exit 1"
docker run -d --name lmnsquid-edu-it-traefik --network "$NET" --network-alias edu.example \
    -v "$WORK/dyn:/dyn:ro" "$TRAEFIK" \
    --entrypoints.websecure.address=:443 --providers.file.directory=/dyn \
    --providers.file.watch=true --log.level=ERROR >/dev/null
printf 'LMNSQUID_EDU_IMAGE=%s\nLMNSQUID_EDU_HOST_IP=10.0.0.20\n' "$IMG" > "$WORK/.env"
docker compose -p "$PROJ" -f "$ROOT/edulution/host/docker-compose.yml" --env-file "$WORK/.env" \
    up -d --quiet-pull >/dev/null 2>&1
for _ in $(seq 1 60); do
    [ "$(docker inspect -f '{{.State.Health.Status}}' edulution-plugin-lmn-squid 2>/dev/null)" = healthy ] && break
    sleep 1
done
FAILS=0
# no port of the plugin is published on the host
if [ -n "$(docker port edulution-plugin-lmn-squid)" ]; then
    echo "FAIL published ports: $(docker port edulution-plugin-lmn-squid)"; FAILS=$((FAILS + 1))
else
    echo "ok   no port of the plugin container is published"
fi
OUT=()
if [ -n "${LMNSQUID_IT_OUT:-}" ]; then mkdir -p "$LMNSQUID_IT_OUT"; OUT=(-e "SHOTS=/shared/shots"); fi
docker exec -e LDAP_FP="$(cat "$WORK/shared/ldap.fp")" -e CP_FP="$(cat "$WORK/shared/cp.fp")" \
    lmnsquid-edu-it-support $PY /it/api_checks.py || FAILS=$((FAILS + $?))
docker exec "${OUT[@]}" lmnsquid-edu-it-support $PY /it/browser.py \
    || FAILS=$((FAILS + $?))
if [ -n "${LMNSQUID_IT_OUT:-}" ] && [ -d "$WORK/shared/shots" ]; then
    cp -r "$WORK/shared/shots/." "$LMNSQUID_IT_OUT/"
fi
docker logs edulution-plugin-lmn-squid > "$WORK/plugin.log" 2>&1 || true
if grep -E "it-token-0123|bind-pw-0815|tok-[a-z]" "$WORK/plugin.log" >/dev/null; then
    echo "FAIL a secret is in the plugin's log"; FAILS=$((FAILS + 1))
else
    echo "ok   no token or password in the plugin's log ($(wc -l < "$WORK/plugin.log") lines)"
fi
echo "edulution_it: $FAILS failed check(s)"
exit "$FAILS"

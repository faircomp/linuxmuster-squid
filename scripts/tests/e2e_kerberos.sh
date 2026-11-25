#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Orchestrates the Kerberos E2E: bring up the Samba AD DC, create fixtures
# (users/group/SPN/keytab/DNS), start Squid + origin, run assertions.
# Exit code = number of failed assertions (0 = green). Requires Docker.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CF="$ROOT/deploy/e2e/docker-compose.yml"
# Docker directly or via sudo (the crabbox user may not be in the docker group)
DOCKER="docker"; docker info >/dev/null 2>&1 || DOCKER="sudo docker"
DC="$DOCKER compose -f $CF"
DLC="example.internal"
PW="Passw0rd!"
SQUID_IP="10.228.0.10"
ORIGIN_IP="10.228.0.20"

log(){ printf '\n== %s ==\n' "$1"; }
dcx(){ $DC exec -T samba-dc "$@"; }        # exec in the DC, no TTY

# Category filter (ADR-022): squid-filter's list directory and a small real catalog, made with the
# production builder (needs the project venv, as the cp-docker-it does).
FILTER_DIR="$(mktemp -d)"
export LMNSQUID_E2E_FILTER_DIR="$FILTER_DIR"
cleanup(){ $DC down -v --remove-orphans >/dev/null 2>&1 || true; rm -rf "$FILTER_DIR"; }
trap cleanup EXIT
filter_json(){  # <json body of filter.json without the format key>: atomic like the control plane
  printf '{"format": 1, "timezone": "Europe/Berlin", %s}\n' "$1" > "$FILTER_DIR/lists/.f.tmp"
  chmod 644 "$FILTER_DIR/lists/.f.tmp"
  mv -f "$FILTER_DIR/lists/.f.tmp" "$FILTER_DIR/lists/filter.json"
}
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "the filter E2E needs $PY (scripts/tests/crabbox_bootstrap.sh)"; exit 1; }
mkdir -p "$FILTER_DIR/lists"
chmod 755 "$FILTER_DIR/lists"
"$PY" -I "$ROOT/scripts/tests/make_test_catalog.py" "$FILTER_DIR/catalog" || exit 1
printf '.www.secure.example.internal\n' > "$FILTER_DIR/lists/allowed.domains"
printf '.secure2.example.internal\n.a.secure.example.internal\n' > "$FILTER_DIR/lists/noauth.domains"
: > "$FILTER_DIR/lists/blocked.domains"
chmod 644 "$FILTER_DIR/lists/"*.domains
filter_json '"categories": ["porn", "ai", "ads", "own_e2e"], "fail_closed": ["porn"]'
# Activity log spool of squid-filter (ADR-023), made as the control plane makes it.
mkdir -p "$FILTER_DIR/activity"
chmod 1733 "$FILTER_DIR/activity"

# squid-old: the data-plane image 7.3.7 pins, the last one without ADR-016 (lists-sync.sh,
# noauth). A constant on purpose, not DEFAULT_IMAGE: it stands for what installed instances run
# until the upgrade replaces their containers, and DEFAULT_IMAGE moves to an image that reads
# the noauth list before 7.3.8 is tagged (RELEASE.md).
export LMNSQUID_OLD_IMAGE="ghcr.io/faircomp/linuxmuster-squid@sha256:d13625b51a99d62f14c37d18453092bbde651cb34df080dd49f3937f7f5f46ef"

log "reset"
$DC down -v --remove-orphans >/dev/null 2>&1 || true

log "build images (squid, origin-https, test-client)"
$DC build || exit 1

log "start samba-dc"
$DC up -d samba-dc || exit 1

log "wait for DC (KDC/LDAP/DNS)"
ready=0
for _ in $(seq 1 60); do
  if dcx samba-tool user list >/dev/null 2>&1; then ready=1; break; fi
  sleep 3
done
if [ "$ready" != 1 ]; then echo "DC not ready"; $DC logs samba-dc 2>/dev/null | tail -40; exit 1; fi

log "fixtures: users, group, SPN, keytab, DNS"
dcx samba-tool user  create teacher1 "$PW"          >/dev/null 2>&1 || true
dcx samba-tool user  create student1 "$PW"          >/dev/null 2>&1 || true
dcx samba-tool user  create squidsvc "$PW"          >/dev/null 2>&1 || true
dcx samba-tool group add teachers                   >/dev/null 2>&1 || true
dcx samba-tool group addmembers teachers teacher1   >/dev/null 2>&1 || true
dcx samba-tool spn   add "HTTP/squid.$DLC" squidsvc >/dev/null 2>&1 || true
# Keytab for the KINIT-capable account principal (squidsvc), not just the HTTP SPN:
# the group helper uses it to authenticate against LDAP. The HTTP/squid SPN uses the same
# account key, so Negotiate (-s GSS_C_NO_NAME) decrypts the client tickets.
dcx samba-tool domain exportkeytab /shared/squid.keytab --principal=squidsvc || { echo "keytab export failed"; exit 1; }
dcx chmod 0600 /shared/squid.keytab   # 0600: tests the production keytab path (proxy copy in the entrypoint)
dcx samba-tool dns add 127.0.0.1 "$DLC" squid  A "$SQUID_IP"  -U "Administrator%$PW" >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" origin A "$ORIGIN_IP"   -U "Administrator%$PW" >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" secure A 10.228.0.21    -U "Administrator%$PW" >/dev/null 2>&1 || true
# Multischool fixtures: 2nd school "schule2" with prefixed group + its own teacher
dcx samba-tool user  create teacher2 "$PW"                      >/dev/null 2>&1 || true
dcx samba-tool group add schule2-teachers                      >/dev/null 2>&1 || true
dcx samba-tool group addmembers schule2-teachers teacher2      >/dev/null 2>&1 || true
dcx samba-tool spn   add "HTTP/squid2.$DLC" squidsvc           >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" squid2 A 10.228.0.11   -U "Administrator%$PW" >/dev/null 2>&1 || true
# Internet-gate fixtures: 'internet' + 'schule2-internet' groups + 3 teachers that differ
# ONLY by internet membership (in internet / in schule2-internet / in none). squid-inet
# requires teachers AND (internet OR schule2-internet). The new SPN uses the squidsvc key.
dcx samba-tool group add internet                                >/dev/null 2>&1 || true
dcx samba-tool group add schule2-internet                        >/dev/null 2>&1 || true
dcx samba-tool user  create inetok "$PW"                         >/dev/null 2>&1 || true
dcx samba-tool user  create inetor "$PW"                         >/dev/null 2>&1 || true
dcx samba-tool user  create inetno "$PW"                         >/dev/null 2>&1 || true
dcx samba-tool group addmembers teachers "inetok,inetor,inetno"  >/dev/null 2>&1 || true
dcx samba-tool group addmembers internet inetok                  >/dev/null 2>&1 || true
dcx samba-tool group addmembers schule2-internet inetor          >/dev/null 2>&1 || true
dcx samba-tool spn   add "HTTP/squid3.$DLC" squidsvc             >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" squid3 A 10.228.0.12    -U "Administrator%$PW" >/dev/null 2>&1 || true

# Domains without proxy auth (ADR-016): squid4 = squid-noauth, squid5 = squid-old (image from before ADR-016);
# more names on the HTTPS origin (a listed subdomain, an unlisted name).
dcx samba-tool spn   add "HTTP/squid4.$DLC" squidsvc             >/dev/null 2>&1 || true
dcx samba-tool spn   add "HTTP/squid5.$DLC" squidsvc             >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" squid4 A 10.228.0.13    -U "Administrator%$PW" >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" squid5 A 10.228.0.14    -U "Administrator%$PW" >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" www.secure A 10.228.0.21 -U "Administrator%$PW" >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" secure2 A 10.228.0.21   -U "Administrator%$PW" >/dev/null 2>&1 || true

# Category filter (ADR-022): squid7 = squid-filter; a name only in the catalog (chat).
dcx samba-tool spn   add "HTTP/squid7.$DLC" squidsvc             >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" squid7 A 10.228.0.16    -U "Administrator%$PW" >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" chat A 10.228.0.20      -U "Administrator%$PW" >/dev/null 2>&1 || true
for n in light pro fresh; do
  dcx samba-tool dns add 127.0.0.1 "$DLC" "$n" A 10.228.0.20    -U "Administrator%$PW" >/dev/null 2>&1 || true
done

# Kerberos clock skew (ADR-017): squid6 = squid-skew (KRB5_CLOCKSKEW_SECONDS=5400).
dcx samba-tool spn   add "HTTP/squid6.$DLC" squidsvc             >/dev/null 2>&1 || true
dcx samba-tool dns add 127.0.0.1 "$DLC" squid6 A 10.228.0.15    -U "Administrator%$PW" >/dev/null 2>&1 || true

log "start origin + origin-https + squid + squid2 + squid-inet + squid-noauth + squid-old + squid-skew + squid-filter"
$DC up -d origin origin-https squid squid2 squid-inet squid-noauth squid-old squid-skew squid-filter || exit 1

wait_healthy() {
  local svc="$1" ready=0 st=none cid
  for _ in $(seq 1 40); do
    cid=$($DC ps -q "$svc" 2>/dev/null)
    st=$($DOCKER inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || echo none)
    if [ "$st" = healthy ]; then ready=1; break; fi
    sleep 3
  done
  if [ "$ready" != 1 ]; then echo "$svc not healthy (status=$st)"; $DC logs "$svc" 2>/dev/null | tail -60; return 1; fi
}
log "wait for squid + squid2 + squid-inet healthy"
wait_healthy squid     || exit 1
wait_healthy squid2    || exit 1
wait_healthy squid-inet || exit 1
wait_healthy squid-noauth || exit 1
wait_healthy squid-old || exit 1
wait_healthy squid-skew || exit 1
wait_healthy squid-filter || exit 1

log "run assertions (test-client)"
$DC run --rm test-client
rc=$?

# Internet-gate live check: inetok was allowed (in 'internet'); remove -> after the short
# ACL ttl (30s) new requests must be DENIED (Internetsperre, fail-closed).
log "internet-gate: remove inetok from 'internet', wait > ttl(10s), expect 403"
dcx samba-tool group removemembers internet inetok >/dev/null 2>&1 || true
sleep 40
tcode=$($DC run --rm --entrypoint sh test-client -c \
  'export KRB5CCNAME=FILE:/tmp/cc; printf %s "Passw0rd!" | kinit inetok@EXAMPLE.INTERNAL >/dev/null 2>&1; curl -s -o /dev/null -w "%{http_code}" --proxy http://squid3.example.internal:3128 --proxy-negotiate -U : http://origin.example.internal/' \
  2>/dev/null | tr -cd '0-9')
if [ "$tcode" = 403 ]; then
  echo "  [PASS] internetsperre: 403 within ~ttl after removal"
else
  echo "  [FAIL] internetsperre: expected 403, got '$tcode'"; rc=$((rc + 1))
fi

# Outside school_net (squid-noauth admits 10.228.0.30/32 only): from the squid container
# (10.228.0.10) a listed domain without a ticket must still get 407, plain HTTP and CONNECT.
log "noauth: request from outside school_net, no ticket -> 407"
for req in "http://secure.example.internal/" "-m CONNECT secure.example.internal:443"; do
  # shellcheck disable=SC2086  # $req carries squidclient's options on purpose
  line=$($DC exec -T squid squidclient -T 10 -h 10.228.0.13 -p 3128 $req 2>/dev/null | head -1 | tr -d '\r')
  case "$line" in
    *" 407 "*) echo "  [PASS] outside school_net: $req -> $line" ;;
    *) echo "  [FAIL] outside school_net: $req: expected 407, got '$line'"; rc=$((rc + 1)) ;;
  esac
done
# squid2 got a list directory without noauth.domains (older control plane): the entrypoint
# says so and stands in an empty list.
# (grep without -q: an early exit would SIGPIPE `compose logs`, a failure under pipefail)
if $DC logs squid2 2>/dev/null | grep 'no /etc/squid/lists/noauth.domains' >/dev/null; then
  echo "  [PASS] list directory without noauth.domains: empty list, notice logged"
else
  echo "  [FAIL] squid2: notice about the missing noauth.domains not logged"; rc=$((rc + 1))
fi

# squid-noauth's mounted lists hold entries squid 6 refuses to load next to their parent
# (hand-edited): lists-sync.sh must have dropped them (logged), the instance must reload and
# come back after a restart (before, such a list stopped squid: "FATAL: Bungled").
log "lists with covered entries: logged, reload, restart"
if $DC logs squid-noauth 2>/dev/null | grep 'entries ignored, already covered' >/dev/null; then
  echo "  [PASS] covered entries dropped and logged"
else
  echo "  [FAIL] no notice about covered entries"; rc=$((rc + 1))
fi
if $DC logs squid-noauth 2>/dev/null | grep 'noauth.domains: ignored, not a domain name: 10.228.0.20' >/dev/null; then
  echo "  [PASS] IP literal in noauth.domains ignored and logged"
else
  echo "  [FAIL] no notice about the IP literal in noauth.domains"; rc=$((rc + 1))
fi
if $DC exec -T squid-noauth sh -c '/usr/local/bin/lists-sync.sh 2>/dev/null && squid -k reconfigure -f /run/lmnsquid/squid.conf'; then
  echo "  [PASS] reload (lists-sync.sh + squid -k reconfigure) with these lists"
else
  echo "  [FAIL] reload with these lists"; rc=$((rc + 1))
fi
$DC restart squid-noauth >/dev/null 2>&1
if wait_healthy squid-noauth; then
  echo "  [PASS] squid-noauth healthy again after a restart"
else
  echo "  [FAIL] squid-noauth did not come back after a restart"; rc=$((rc + 1))
fi
code=$($DC run --rm --entrypoint sh test-client -c \
  'curl -s -o /dev/null -w "%{http_code}" --proxy http://squid4.example.internal:3128 http://secure.example.internal/' 2>/dev/null | tr -cd '0-9')
if [ "$code" = 200 ]; then
  echo "  [PASS] after the restart: listed, no ticket -> 200"
else
  echo "  [FAIL] after the restart: expected 200, got '$code'"; rc=$((rc + 1))
fi

# Kerberos clock skew (ADR-017): the rendered krb5.conf carries the value, and the entrypoint
# refuses a value outside 300..7200 before it renders anything (exit 1, FATAL).
log "clock skew: krb5.conf of squid (default) and squid-skew, invalid values refused"
for pair in "squid:300" "squid-skew:5400"; do
  svc="${pair%%:*}"; want="${pair#*:}"
  if $DC exec -T "$svc" grep -qx "    clockskew = $want" /run/lmnsquid/krb5.conf; then
    echo "  [PASS] $svc: krb5.conf has clockskew = $want"
  else
    echo "  [FAIL] $svc: krb5.conf lacks 'clockskew = $want'"; rc=$((rc + 1))
  fi
done
for bad in 299 7201 abc; do
  # the image alone, without a network: the checks run before anything needs the DC or a keytab
  out=$($DOCKER run --rm --network none -e VISIBLE_HOSTNAME=squid6.$DLC -e REALM=EXAMPLE.INTERNAL \
          -e AD_GROUP=teachers -e "KRB5_CLOCKSKEW_SECONDS=$bad" linuxmuster-squid:dev 2>&1); erc=$?
  if [ "$erc" = 1 ] && printf '%s' "$out" | grep -q "FATAL: KRB5_CLOCKSKEW_SECONDS='$bad'"; then
    echo "  [PASS] KRB5_CLOCKSKEW_SECONDS=$bad: container refuses to start (exit 1, FATAL)"
  else
    echo "  [FAIL] KRB5_CLOCKSKEW_SECONDS=$bad: expected exit 1 + FATAL, got exit $erc: $(printf '%s' "$out" | tail -2)"
    rc=$((rc + 1))
  fi
done

# Category filter (ADR-022), the parts the test client cannot do: switching the variant, a change
# of an own category's list without a reconfigure, the
# block page text, fail-closed without catalog, the anonymous statistics.
fcode(){  # <user|""> <url> [curl options...]: status code through squid-filter
  local user="$1" url="$2"; shift 2
  $DC run --rm --entrypoint sh test-client -c "
    export KRB5CCNAME=FILE:/tmp/cc
    if [ -n '$user' ]; then printf %s 'Passw0rd!' | kinit '$user@EXAMPLE.INTERNAL' >/dev/null 2>&1; fi
    curl -sk -o /dev/null -w '%{http_code}' --proxy http://squid7.example.internal:3128 --proxy-negotiate -U : $* '$url'" \
    2>/dev/null | tr -cd '0-9'
}
expect(){  # <description> <expected> <got>
  if [ "$3" = "$2" ]; then echo "  [PASS] $1 ($3)"; else echo "  [FAIL] $1: expected $2, got '$3'"; rc=$((rc + 1)); fi
}
fsquid(){ $DC exec -T squid-filter "$@"; }
log "filter: block page names the category"
page=$($DC run --rm --entrypoint sh test-client -c '
  export KRB5CCNAME=FILE:/tmp/cc; printf %s "Passw0rd!" | kinit teacher1@EXAMPLE.INTERNAL >/dev/null 2>&1
  curl -s --proxy http://squid7.example.internal:3128 --proxy-negotiate -U : http://origin.example.internal/' 2>/dev/null)
if printf '%s' "$page" | grep -q 'Grund:</b> Pornografie'; then
  echo "  [PASS] block page: German, reason 'Pornografie'"
else
  echo "  [FAIL] block page without the reason: $(printf '%s' "$page" | head -c 300)"; rc=$((rc + 1))
fi
log "filter: variant of a category (ads light -> pro), applied by reconfigure"
expect "ads light (default variant): light -> 403" 403 "$(fcode teacher1 http://light.example.internal/)"
expect "ads light (default variant): pro -> 200" 200 "$(fcode teacher1 http://pro.example.internal/)"
filter_json '"categories": ["porn", "ai", "ads", "own_e2e"], "variants": {"ads": "pro"}, "fail_closed": ["porn"]'
fsquid squid -k reconfigure -f /run/lmnsquid/squid.conf >/dev/null 2>&1
sleep 3
expect "ads pro: pro -> 403" 403 "$(fcode teacher1 http://pro.example.internal/)"
expect "ads pro: light -> 200" 200 "$(fcode teacher1 http://light.example.internal/)"
log "filter: SafeSearch on without an address blocks that engine (fail closed)"
expect "bing without safesearch_block -> not refused by the filter" 1 \
  "$(code=$(fcode teacher1 http://www.bing.com/); [ "$code" != 403 ] && echo 1 || echo "$code")"
filter_json '"categories": ["porn", "ai", "ads", "own_e2e"], "variants": {"ads": "pro"}, "fail_closed": ["porn"], "safesearch_block": ["www.bing.com", "bing.com"]'
fsquid squid -k reconfigure -f /run/lmnsquid/squid.conf >/dev/null 2>&1
sleep 3
page=$($DC run --rm --entrypoint sh test-client -c '
  export KRB5CCNAME=FILE:/tmp/cc; printf %s "Passw0rd!" | kinit teacher1@EXAMPLE.INTERNAL >/dev/null 2>&1
  curl -s --proxy http://squid7.example.internal:3128 --proxy-negotiate -U : http://www.bing.com/' 2>/dev/null)
if printf '%s' "$page" | grep -q 'SafeSearch dieser Suchmaschine'; then
  echo "  [PASS] www.bing.com refused: SafeSearch not enforceable"
else
  echo "  [FAIL] www.bing.com not refused for SafeSearch: $(printf '%s' "$page" | head -c 300)"; rc=$((rc + 1))
fi
filter_json '"categories": ["porn", "ai", "ads", "own_e2e"], "variants": {"ads": "pro"}, "fail_closed": ["porn"]'
fsquid squid -k reconfigure -f /run/lmnsquid/squid.conf >/dev/null 2>&1
sleep 3
log "filter: own category list changed without reconfigure"
expect "own category: own -> 403" 403 "$(fcode teacher1 http://own.example.internal/)"
printf 'own.example.internal\nfresh.example.internal\n' > "$FILTER_DIR/catalog/custom/.n.tmp"
chmod 644 "$FILTER_DIR/catalog/custom/.n.tmp"
mv -f "$FILTER_DIR/catalog/custom/.n.tmp" "$FILTER_DIR/catalog/custom/own_e2e.domains"
sleep 7
expect "own category, new entry, no reconfigure: fresh -> 403" 403 "$(fcode teacher1 http://fresh.example.internal/)"
log "filter: fail-closed while the catalog is missing"
mv "$FILTER_DIR/catalog/current.sqlite" "$FILTER_DIR/catalog/current.off"
sleep 7
fsquid squid -k reconfigure -f /run/lmnsquid/squid.conf >/dev/null 2>&1
sleep 3
expect "no catalog, porn active: secure2 (teacher) -> 403" 403 "$(fcode teacher1 http://secure2.example.internal/)"
expect "no catalog: exception www.secure (teacher) -> 200" 200 "$(fcode teacher1 http://www.secure.example.internal/)"
mv "$FILTER_DIR/catalog/current.off" "$FILTER_DIR/catalog/current.sqlite"
sleep 7
fsquid squid -k reconfigure -f /run/lmnsquid/squid.conf >/dev/null 2>&1
sleep 3
expect "catalog back: secure2 (teacher) -> 200" 200 "$(fcode teacher1 http://secure2.example.internal/)"
log "filter: statistics hold day and category only"
stats=$(fsquid sh -c 'cat /var/log/squid/filter.log' 2>/dev/null)
if printf '%s\n' "$stats" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2} (porn|ai|ads|own_e2e|catalog_unavailable|safesearch)$' \
   && ! printf '%s' "$stats" | grep -Eq 'teacher1|10\.228\.'; then
  echo "  [PASS] filter.log: $(printf '%s\n' "$stats" | awk '{print $2}' | sort | uniq -c | tr -s ' \n' ' ')"
else
  echo "  [FAIL] filter.log: $(printf '%s' "$stats" | head -5)"; rc=$((rc + 1))
fi

log "activity log: spool of squid-filter, collected like the control plane does"
# the receiver finishes a file at the latest 30 s after its first line
for _ in $(seq 1 45); do
  ls "$FILTER_DIR/activity"/act-*.log >/dev/null 2>&1 && break
  sleep 1
done
spooled=$(cat "$FILTER_DIR/activity"/act-*.log 2>/dev/null)
if printf '%s\n' "$spooled" | grep -Eq '^[0-9]+ teacher1@EXAMPLE.INTERNAL origin.example.internal 403 TCP_DENIED [0-9]+ porn$'; then
  echo "  [PASS] spool: teacher1, domain, 403, category porn"
else
  echo "  [FAIL] spool without the blocked request: $(printf '%s' "$spooled" | head -5)"; rc=$((rc + 1))
fi
if printf '%s' "$spooled" | grep -Eq 'http://|10\.228\.'; then
  echo "  [FAIL] spool holds a URL or a client address"; rc=$((rc + 1))
else
  echo "  [PASS] spool: no URL, no client address"
fi
if "$PY" -I - "$FILTER_DIR" <<'PYEOF'
import sys, sqlite3, time
from pathlib import Path
from zoneinfo import ZoneInfo
from lmnsquid import activity
from lmnsquid.models import Instance
base = Path(sys.argv[1])
# the spool as <root>/<instance>
root = base / "spoolroot"
root.mkdir(exist_ok=True)
(root / "e2e-filter").symlink_to(base / "activity")
inst = Instance(school="e2e", role="filter", ad_group="teachers", realm="EXAMPLE.INTERNAL",
                visible_hostname="squid7.example.internal", keytab_secret="k",
                image="linuxmuster-squid:dev", activity_log_enabled=True,
                activity_ack_by="e2e", activity_ack_at="now")
c = activity.collect_instance(inst, str(base / "data"), str(root), ZoneInfo("Europe/Berlin"))
assert c.files and c.used, c
day = next((base / "data" / "e2e-filter").glob("*.sqlite"))
db = sqlite3.connect(day)
rows = db.execute("SELECT us.name, ho.name, sum(n), sum(x), max(c) FROM act JOIN users us ON us.id = u "
                  "JOIN hosts ho ON ho.id = h GROUP BY 1, 2").fetchall()
print("  collected:", rows)
assert ("teacher1", "origin.example.internal") in {(r[0], r[1]) for r in rows}, rows
assert any(r[4] == "porn" and r[3] > 0 for r in rows), rows
# one HTTPS attempt is one request: squid logs the refused CONNECT and the error page inside TLS
# (NONE_NONE/403) for it, the collector pairs them (squid 6.14)
by = {(r[0], r[1]): r[2:] for r in rows}
assert by[("teacher1", "secure.example.internal")] == (1, 1, "porn"), by
assert not list((base / "activity").glob("act-*")), "spool not emptied"
PYEOF
then
  echo "  [PASS] collector: day file with teacher1, blocked porn, spool emptied"
else
  echo "  [FAIL] collector on the e2e spool"; rc=$((rc + 1))
fi

log "squid-noauth access.log (excerpt)"
$DC exec -T squid-noauth sh -c 'tail -25 /var/log/squid/access.log' 2>/dev/null || true

log "squid access.log (excerpt)"
$DC exec -T squid sh -c 'tail -20 /var/log/squid/access.log' 2>/dev/null \
  || $DC logs squid 2>/dev/null | tail -20 || true

log "squid cache.log (last lines, useful on error)"
$DC exec -T squid sh -c 'tail -25 /var/log/squid/cache.log' 2>/dev/null || true

exit "$rc"

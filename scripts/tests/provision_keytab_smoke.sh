#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Smoke against the E2E Samba DC: provision-keytab.sh is idempotent and aborts cleanly on
# a duplicate SPN (same SPN on a different account) and on a computer account named like the
# proxy (its host/ SPNs are aliases of HTTP/), also when HTTP/ is already on the service
# account. Needs Docker.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CF="$ROOT/deploy/e2e/docker-compose.yml"
DOCKER="docker"; docker info >/dev/null 2>&1 || DOCKER="sudo docker"
DC="$DOCKER compose -f $CF"
PW="Passw0rd!"
FQDN="ktest.example.internal"
fail=0

dcx(){ $DC exec -T samba-dc "$@"; }
pass(){ echo "  [PASS] $1"; }
bad(){ echo "  [FAIL] $1"; fail=$((fail + 1)); }
cleanup(){ $DC down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "== reset + start samba-dc =="
$DC down -v --remove-orphans >/dev/null 2>&1 || true
$DC build samba-dc >/dev/null 2>&1 || true
$DC up -d samba-dc || exit 1
ready=0
for _ in $(seq 1 60); do dcx samba-tool user list >/dev/null 2>&1 && { ready=1; break; }; sleep 3; done
[ "$ready" = 1 ] || { echo "DC not ready"; exit 1; }

echo "== fixtures: two service accounts =="
dcx samba-tool user create ktsvc1 "$PW" >/dev/null 2>&1 || true
dcx samba-tool user create ktsvc2 "$PW" >/dev/null 2>&1 || true

echo "== copy provision-keytab.sh into the DC =="
CID="$($DC ps -q samba-dc)"
$DOCKER cp "$ROOT/scripts/provision-keytab.sh" "$CID:/tmp/pk.sh"

echo "== A: first run (ktsvc1) =="
if dcx bash /tmp/pk.sh "$FQDN" ktsvc1 /tmp/kt1.keytab; then pass "first run succeeded"; else bad "first run"; fi
if dcx test -s /tmp/kt1.keytab; then pass "keytab created"; else bad "keytab missing"; fi

echo "== B: second run (ktsvc1) -> idempotent =="
if dcx bash /tmp/pk.sh "$FQDN" ktsvc1 /tmp/kt1b.keytab; then pass "second run idempotent (exit 0)"; else bad "second run not idempotent"; fi

echo "== C: same SPN on ktsvc2 -> duplicate SPN abort =="
if dcx bash /tmp/pk.sh "$FQDN" ktsvc2 /tmp/kt2.keytab; then bad "duplicate SPN NOT aborted"; else pass "duplicate SPN aborts (exit != 0)"; fi

echo "== D: computer account named like the proxy (host/ alias of HTTP/) -> abort =="
# What sophomorix creates for a devices.csv entry whose role gets an account
# (SophomorixSambaAD.pm AD_computer_create: HOST/<name>, HOST/<name>.<dnsdomain>, ...).
dcx samba-tool computer create kproxy >/dev/null 2>&1 || true
for spn in HOST/kproxy HOST/kproxy.example.internal RestrictedKrbHost/kproxy RestrictedKrbHost/kproxy.example.internal; do
  dcx samba-tool spn add "$spn" 'kproxy$' >/dev/null 2>&1 || true
done
dcx samba-tool user create ktsvc3 "$PW" >/dev/null 2>&1 || true
# The alias the check relies on: host= in sPNMappings lists http (LDIF lines unfolded).
if dcx sh -c 'ldbsearch -H /var/lib/samba/private/sam.ldb -s base -b "CN=Directory Service,CN=Windows NT,CN=Services,CN=Configuration,DC=example,DC=internal" sPNMappings' 2>/dev/null \
     | awk '/^ /{printf "%s", substr($0,2); next} {printf "\n%s", $0}' | grep -i '^sPNMappings: host=' | tr ',=' '\n\n' | grep -x http >/dev/null; then
  pass "sPNMappings: host= includes http"
else
  bad "sPNMappings: http not under host="
fi
echo "   SPNs of kproxy\$: $(dcx samba-tool spn list 'kproxy$' 2>/dev/null | grep -i '/kproxy' | tr -d ' \t' | tr '\n' ' ')"
if dcx bash /tmp/pk.sh kproxy.example.internal ktsvc3 /tmp/kt3.keytab; then
  bad "host/ conflict NOT aborted"
else
  pass "host/ conflict aborts (exit != 0)"
fi
if dcx test -e /tmp/kt3.keytab; then bad "keytab exported despite the conflict"; else pass "no keytab exported"; fi
if dcx samba-tool spn list ktsvc3 2>/dev/null | grep -qi 'HTTP/kproxy'; then bad "SPN added despite the conflict"; else pass "SPN not added"; fi

echo "== E: same conflict, HTTP/ already on the account (idempotent branch) -> abort =="
dcx samba-tool spn add HTTP/kproxy.example.internal ktsvc3 >/dev/null 2>&1 || true
if dcx samba-tool spn list ktsvc3 2>/dev/null | grep -qi 'HTTP/kproxy.example.internal'; then
  pass "fixture: samba-tool spn add put HTTP/ on ktsvc3 despite the alias collision"
else
  echo "   (samba-tool refused the colliding SPN here; the branch is still run)"
fi
if dcx bash /tmp/pk.sh kproxy.example.internal ktsvc3 /tmp/kt3b.keytab; then
  bad "idempotent branch: host/ conflict NOT aborted"
else
  pass "idempotent branch: host/ conflict aborts"
fi
if dcx test -e /tmp/kt3b.keytab; then bad "idempotent branch: keytab exported"; else pass "idempotent branch: no keytab exported"; fi

echo "== F: the computer account is gone (devices.csv role iponly) -> runs =="
dcx samba-tool computer delete kproxy >/dev/null 2>&1 || true
dcx samba-tool spn add HTTP/kproxy.example.internal ktsvc3 >/dev/null 2>&1 || true
if dcx bash /tmp/pk.sh kproxy.example.internal ktsvc3 /tmp/kt3c.keytab && dcx test -s /tmp/kt3c.keytab; then
  pass "without the computer account: keytab exported"
else
  bad "without the computer account: failed"
fi

echo "== G: not a host name -> abort before any LDAP query =="
if dcx bash /tmp/pk.sh 'x)(servicePrincipalName=*' ktsvc1 /tmp/kt4.keytab; then bad "filter injection accepted"; else pass "invalid FQDN refused"; fi
if dcx bash /tmp/pk.sh proxy ktsvc1 /tmp/kt4.keytab; then bad "short name accepted"; else pass "short name refused (FQDN required)"; fi

echo "== H: sam.ldb that ldbsearch cannot read -> FATAL with a reason, no export =="
dcx sh -c 'echo "not an ldb" > /tmp/broken.ldb'
dcx env SAM_LDB=/tmp/broken.ldb bash /tmp/pk.sh kproxy.example.internal ktsvc3 /tmp/kt5.keytab > /tmp/pk_h.out 2>&1
hrc=$?
if [ "$hrc" -ne 0 ] && grep -q 'FATAL: ldbsearch on /tmp/broken.ldb failed' /tmp/pk_h.out; then
  pass "broken sam.ldb: FATAL with the reason (exit $hrc)"
else
  bad "broken sam.ldb: exit $hrc, output: $(tr '\n' ' ' < /tmp/pk_h.out)"
fi
if dcx test -e /tmp/kt5.keytab; then bad "broken sam.ldb: keytab exported"; else pass "broken sam.ldb: no keytab"; fi

echo "== I: rotation -> new KVNO; keep-previous holds both, --rotate only the new one =="
# kinit inside the DC container needs a krb5.conf naming the KDC (no DNS lookup there);
# without it every kinit fails and "gets no ticket" would pass for the wrong reason.
dcx sh -c "printf '[libdefaults]\n default_realm = EXAMPLE.INTERNAL\n dns_lookup_kdc = false\n[realms]\n EXAMPLE.INTERNAL = {\n  kdc = 127.0.0.1\n }\n' > /tmp/krb5-smoke.conf"
KRB="env KRB5_CONFIG=/tmp/krb5-smoke.conf"
kvnos(){ dcx sh -c "klist -kt $1 2>/dev/null" | awk '$1 ~ /^[0-9]+$/ {print $1}' | sort -un | tr '\n' ' '; }
before="$(kvnos /tmp/kt1.keytab)"
if dcx bash /tmp/pk.sh "$FQDN" ktsvc1 /tmp/kt6.keytab --rotate-keep-previous; then
  after="$(kvnos /tmp/kt6.keytab)"
  if [ "$(echo "$after" | wc -w)" -eq 2 ] && [ "$after" != "$before" ]; then
    pass "keep-previous: two KVNOs ($after, before: $before)"
  else
    bad "keep-previous: KVNOs '$after' (before '$before')"
  fi
else
  bad "--rotate-keep-previous failed"
fi
if dcx bash /tmp/pk.sh "$FQDN" ktsvc1 /tmp/kt7.keytab --rotate; then
  only="$(kvnos /tmp/kt7.keytab)"
  if [ "$(echo "$only" | wc -w)" -eq 1 ]; then pass "--rotate: one KVNO ($only)"; else bad "--rotate: KVNOs '$only'"; fi
  if dcx $KRB sh -c 'kinit -kt /tmp/kt7.keytab ktsvc1 && kdestroy' >/dev/null 2>&1; then
    pass "the rotated keytab gets a ticket"
  else
    bad "the rotated keytab gets no ticket"
  fi
  if dcx $KRB sh -c 'kinit -kt /tmp/kt1.keytab ktsvc1 && kdestroy' >/dev/null 2>&1; then
    bad "the keytab from before the rotation still gets a ticket"
  else
    pass "the keytab from before the rotation gets no ticket any more"
  fi
else
  bad "--rotate failed"
fi
if dcx bash /tmp/pk.sh "$FQDN" ktsvc1 /tmp/kt8.keytab --bogus; then bad "unknown option accepted"; else pass "unknown option refused"; fi

echo "== J: rotation sets AES only; the keytab has AES keys; service tickets are AES =="
if dcx sh -c 'ldbsearch -H /var/lib/samba/private/sam.ldb "(sAMAccountName=ktsvc1)" msDS-SupportedEncryptionTypes' 2>/dev/null \
     | grep -qx 'msDS-SupportedEncryptionTypes: 24'; then
  pass "msDS-SupportedEncryptionTypes: 24 on ktsvc1"
else
  bad "msDS-SupportedEncryptionTypes not 24 on ktsvc1"
fi
if dcx sh -c 'klist -ke /tmp/kt7.keytab' 2>/dev/null | grep -q 'aes256-cts'; then
  pass "keytab holds aes256 keys"
else
  bad "keytab without aes256"
fi
tkt="$(dcx $KRB sh -c "export KRB5CCNAME=/tmp/cc-j; echo '$PW' | kinit ktsvc2 >/dev/null 2>&1 && kvno HTTP/$FQDN >/dev/null 2>&1; klist -e; kdestroy >/dev/null 2>&1" 2>/dev/null)"
if printf '%s\n' "$tkt" | grep -A1 "HTTP/$FQDN" | grep -q 'aes256-cts'; then
  pass "service ticket for HTTP/$FQDN is aes256"
else
  bad "service ticket for HTTP/$FQDN not aes256: $(printf '%s' "$tkt" | grep -A1 "HTTP/" | tr '\n' ' ')"
fi

echo "== provision-keytab smoke: $fail errors =="
exit "$fail"

#!/bin/bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# An OpenLDAP stand-in for the school server's AD, for webui_bridge_systemd.sh (runs inside its
# container): LDAPS on localhost:636 with a certificate the system trusts, bind DN and password as
# linuxmusterTools uses them (CN=Administrator,CN=Users,<searchdn>, /etc/linuxmuster/.secret/
# administrator), a minimal sophomorix-like tree for default-school.
set -euo pipefail
D=/var/tmp/slapd
B="DC=dev,DC=lmschule,DC=de"
S="OU=default-school,OU=SCHOOLS,$B"
mkdir -p "$D/db"
# a CA the system trusts and a server certificate for localhost signed by it
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=slapd stub CA" \
    -keyout "$D/ca.key" -out "$D/ca.pem" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=localhost" -keyout "$D/key.pem" -out "$D/req.pem" 2>/dev/null
printf 'basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost,IP:127.0.0.1,IP:::1\n' > "$D/ext.cnf"
openssl x509 -req -in "$D/req.pem" -CA "$D/ca.pem" -CAkey "$D/ca.key" -CAcreateserial -days 2 \
    -extfile "$D/ext.cnf" -out "$D/cert.pem" 2>/dev/null
cp "$D/ca.pem" /usr/local/share/ca-certificates/slapd-stub.crt
update-ca-certificates >/dev/null 2>&1
chown -R openldap:openldap "$D"
cat > "$D/slapd.conf" <<CONF
include /etc/ldap/schema/core.schema
include /stub/sophomorix-stub.schema
modulepath /usr/lib/ldap
moduleload back_mdb
pidfile $D/slapd.pid
TLSCertificateFile $D/cert.pem
TLSCertificateKeyFile $D/key.pem
database mdb
suffix "$B"
rootdn "CN=Administrator,CN=Users,$B"
rootpw $(cat /etc/linuxmuster/.secret/administrator)
directory $D/db
access to * by * read
CONF
member() { echo "memberOf: CN=$1,OU=$1,OU=Students,$S"; }
person() {  # <cn> <ou-path> <role> [classes..]
    local cn=$1 ou=$2 role=$3; shift 3
    printf 'dn: CN=%s,%s\nobjectClass: user\ncn: %s\nsAMAccountName: %s\nsophomorixRole: %s\nsophomorixSchoolname: default-school\ndistinguishedName: CN=%s,%s\ndisplayName: %s\n' \
        "$cn" "$ou" "$cn" "$cn" "$role" "$cn" "$ou" "$cn"
    for c in "$@"; do member "$c"; done
    echo
}
ou() { printf 'dn: %s\nobjectClass: organizationalUnit\nou: %s\n\n' "$1" "$2"; }
{
    printf 'dn: %s\nobjectClass: organization\nobjectClass: dcObject\no: dev\ndc: dev\n\n' "$B"
    ou "OU=SCHOOLS,$B" SCHOOLS; ou "$S" default-school
    ou "OU=Management,$S" Management; ou "OU=Teachers,$S" Teachers; ou "OU=Students,$S" Students
    ou "OU=5a,OU=Students,$S" 5a; ou "OU=6b,OU=Students,$S" 6b
    person pgmadmin "OU=Management,$S" schooladministrator
    person dslehr01 "OU=Teachers,$S" teacher 5a
    person s5a1 "OU=5a,OU=Students,$S" student 5a
    person s5a2 "OU=5a,OU=Students,$S" student 5a
    person s6b1 "OU=6b,OU=Students,$S" student 6b
} > "$D/tree.ldif"
runuser -u openldap -- slapadd -f "$D/slapd.conf" -l "$D/tree.ldif"
systemd-run --quiet --unit=slapd-stub /usr/sbin/slapd -d 0 -u openldap -g openldap \
    -f "$D/slapd.conf" -h "ldaps:///"
for _ in $(seq 1 50); do
    # the certificate check linuxmusterTools does (OPT_X_TLS_REQUIRE_CERT: allow)
    LDAPTLS_REQCERT=allow ldapsearch -LLL -H ldaps://localhost:636 -x -b "$B" -s base dn \
        >/dev/null 2>&1 && exit 0
    sleep 0.2
done
echo "slapd stub did not start" >&2
journalctl -u slapd-stub --no-pager | tail -5 >&2
exit 1

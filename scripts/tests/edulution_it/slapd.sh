#!/bin/bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# OpenLDAP stand-in of the AD for edulution_it.sh: the sophomorix attributes the plugin's scope
# reads (schema of webui_bridge_systemd), LDAPS on 636 with a self-signed certificate (its
# SHA-256 in /shared/ldap.fp), a read-only bind account like edulution's own.
set -euo pipefail
D=/var/tmp/slapd
B="DC=dev,DC=lmschule,DC=de"
S="OU=default-school,OU=SCHOOLS,$B"
mkdir -p "$D/db"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=ldap" -keyout "$D/key.pem" -out "$D/cert.pem" 2>/dev/null
openssl x509 -in "$D/cert.pem" -noout -fingerprint -sha256 | sed 's/.*=//' > /shared/ldap.fp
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
rootdn "CN=root,$B"
rootpw not-used-0815
directory $D/db
access to attrs=userPassword by anonymous auth by * none
access to * by users read by * none
CONF
cls() { echo "memberOf: CN=$1,OU=$1,OU=Students,$S"; }
person() {  # <cn> <ou-path> <role> <school> [memberOf groups..]
    local cn=$1 ou=$2 role=$3 school=$4; shift 4
    printf 'dn: CN=%s,%s\nobjectClass: user\ncn: %s\nsAMAccountName: %s\nsophomorixRole: %s\nsophomorixSchoolname: %s\ndisplayName: Person %s\n' \
        "$cn" "$ou" "$cn" "$cn" "$role" "$school" "$cn"
    for g in "$@"; do
        case "$g" in p_*) echo "memberOf: CN=$g,OU=Projects,$S" ;; *) cls "$g" ;; esac
    done
    echo
}
ou() { printf 'dn: %s\nobjectClass: organizationalUnit\nou: %s\n\n' "$1" "$2"; }
{
    printf 'dn: %s\nobjectClass: organization\nobjectClass: dcObject\no: dev\ndc: dev\n\n' "$B"
    ou "OU=GLOBAL,$B" GLOBAL; ou "OU=Management,OU=GLOBAL,$B" Management
    ou "OU=SCHOOLS,$B" SCHOOLS; ou "$S" default-school
    ou "OU=Management,$S" Management; ou "OU=Teachers,$S" Teachers; ou "OU=Students,$S" Students
    ou "OU=Projects,$S" Projects
    for c in 5a 6b 7c; do ou "OU=$c,OU=Students,$S" "$c"; done
    printf 'dn: CN=edulutionui-binduser,OU=Management,OU=GLOBAL,%s\nobjectClass: user\nobjectClass: simpleSecurityObject\ncn: edulutionui-binduser\nuserPassword: bind-pw-0815\n\n' "$B"
    person global-admin "OU=Management,OU=GLOBAL,$B" globaladministrator global
    person pgmadmin "OU=Management,$S" schooladministrator default-school
    person dslehr01 "OU=Teachers,$S" teacher default-school 5a p_robotik
    person dslehr02 "OU=Teachers,$S" teacher default-school
    person dstest01 "OU=5a,OU=Students,$S" student default-school 5a
    person s5a2 "OU=5a,OU=Students,$S" student default-school 5a
    person dsextra01 "OU=6b,OU=Students,$S" student default-school 6b
    person s7c1 "OU=7c,OU=Students,$S" student default-school 7c
    printf 'dn: CN=p_robotik,OU=Projects,%s\nobjectClass: group\ncn: p_robotik\nsophomorixType: project\nsophomorixSchoolname: default-school\nsophomorixMemberGroups: 7c\n\n' "$S"
} > "$D/tree.ldif"
runuser -u openldap -- slapadd -f "$D/slapd.conf" -l "$D/tree.ldif" >/dev/null
/usr/sbin/slapd -u openldap -g openldap -f "$D/slapd.conf" -h "ldaps:///"
for _ in $(seq 1 50); do
    LDAPTLS_REQCERT=never ldapsearch -LLL -H ldaps://localhost:636 -x \
        -D "CN=edulutionui-binduser,OU=Management,OU=GLOBAL,$B" -w bind-pw-0815 -b "$B" -s base dn \
        >/dev/null 2>&1 && exit 0
    sleep 0.2
done
echo "slapd stand-in did not start" >&2
exit 1

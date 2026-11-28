<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Installation

The complete procedure, as tested against a real linuxmuster.net 7.3 domain (Samba AD DC
`server.<domain>`, proxy host = a separate Ubuntu 24.04 VM with Docker). Every command
was run exactly like this on 2026-09-22 with 7.3.0 → 7.3.1. Background:
[`architecture.md`](architecture.md); day-to-day: [`operations.md`](operations.md);
Kerberos details: [`keytab-and-dns.md`](keytab-and-dns.md); clients:
[`deployment-gpo.md`](deployment-gpo.md).

Placeholders: `<domain>` = the AD DNS domain (`linuxmuster.lan`), `<REALM>` = the same in
UPPERCASE, `<proxy-fqdn>` = the proxy host's FQDN (`proxy.<domain>`), `<subnet>` = the
client network(s), `<school>` = a school short name other than the default school (its
groups are prefixed, e.g. `<school>-internet`). All commands as root.

## 0. The WebUI way (fresh VM, optional)

With `linuxmuster-squid-webui` on the school server (section 9a) a fresh Ubuntu 24.04 VM can be
set up from the WebUI: *Squid proxy → Add proxy server → Set up a new VM (SSH)* (ADR-021).

1. Put the proxy into the school's `devices.csv` with the **role `iponly`** and run
   `linuxmuster-import-devices` (the plugin checks this but never edits devices.csv).
2. In the wizard: school, FQDN, IP → *Run the precheck* (devices.csv row, role without
   computer account, A/PTR, no computer account, no foreign SPN; every failure names the fix).
3. SSH user (root or a sudo user) and password → *Fetch the SSH host key* → compare the
   SHA256 fingerprint with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the VM's
   console → tick → *Start the setup*.
4. The steps run in the background (wait for cloud-init and running package jobs, time and
   DNS on the DC, `/etc/hosts`, Docker (an existing docker-ce or docker.io is kept), this
   release's `linuxmuster-squid` from the plugin package, TLS listener for the school server
   only, connection with pinned certificate, keytab). Then *New proxy instance*.

The password is used once and never stored; no SSH key is left on the VM. The setup keeps
running when the browser tab is closed or the WebUI restarts; reopening *Squid proxy* shows a
running job with *Show progress*. A failed setup can simply be started again: every step is
idempotent, and the package steps wait for an apt/dpkg run of an earlier attempt that is still
working on the VM. The manual way below does the same by hand; for an existing host connected
by hand the *Keytab* button of the server creates and sends the keytab (ADR-020).

**Keytab button = new key.** For an existing service account it sets a new random password
(the key version goes up): a copy of the old keytab, e.g. on a retired VM's disk, gets no
tickets any more. The instances of the host are restarted one after another, each until it is
healthy. By default the new keytab keeps the previous key as well, so clients do not lose SSO
until their tickets expire; tick *invalidate the previous key at once* after a compromise
(clients with a ticket then must log in again). The plugin only uses an account
`squid-<host>` it created itself (description "linuxmuster-squid proxy service account") and
never a privileged one. Before it changes anything in AD it checks that the FQDN is the proxy of
this connection (A record on the connection's address, same as a stored FQDN, PTR, inside the
domain, no computer account or foreign SPN) and that the proxy answers with the token and knows
the keytab endpoint (control plane 7.3.11 or newer). The account is set to AES only
(`msDS-SupportedEncryptionTypes = 24`, no RC4 tickets; check with `klist -e`,
[`keytab-and-dns.md`](keytab-and-dns.md)).

## 1. Prerequisites (proxy host)

- Ubuntu 24.04 VM in the school network — **not** the linuxmuster server. 2 cores / 4 GB are
  plenty for a school; disk for the cache volumes (1 GB per instance by default) and the
  access-log history (`log_retention_days`, see operations.md).
- `apt-get install -y docker.io krb5-user curl` (`krb5-user` only for the checks below).
- **DNS:** the proxy FQDN needs an A record (and PTR). The linuxmuster DHCP does *not*
  register dynamic leases in the Samba DNS: add the proxy host as a static device in
  `devices.csv` with the **role `iponly`** (9th column) and run `linuxmuster-import-devices`,
  or on the DC `samba-tool dns add <dc-ip> <domain> proxy A <proxy-ip> -U <domain-admin>`.
  **Not with another role:** the default (`classroom-studentcomputer`), `server` and the other
  roles with a computer account give the proxy a computer account `PROXY$` with
  `host/<proxy-fqdn>`, and Samba treats `host/` as an alias of `HTTP/` (`sPNMappings`): that
  account then holds the proxy's `HTTP/` name too, Kerberos SSO breaks, and
  `provision-keytab.sh` (step 3) stops with a `FATAL`. sophomorix creates the A/PTR records for
  every device with a fixed IP, a computer account only for roles with `COMPUTER_ACCOUNT =
  TRUE` (`iponly`: `FALSE`; `sophomorix.ini`, `sophomorix-device`). Check on the DC:
  `samba-tool computer show proxy` → `Unable to find computer "proxy$"`, and
  `host <proxy-fqdn>` → the proxy's address. A proxy that already got an account: set the role
  to `iponly`, import again (sophomorix removes the account), then run step 3.
- **Time:** NTP in sync with the DC (`timedatectl`; Kerberos tolerates < 5 min).
- **`/etc/hosts` on the proxy host:** the proxy FQDN must resolve to the host's LAN IP *on the
  host itself*. cloud-init writes `127.0.1.1 <proxy-fqdn>`; with that, requests from the host
  reach the container via Docker's userland proxy as `172.17.0.1`, outside
  `--school-subnets`, and get 403. Put `<proxy-ip> <proxy-fqdn>` there.
  **cloud-init hosts:** check `grep -rs manage_etc_hosts /etc/cloud/ /var/lib/cloud/instance/`.
  With `manage_etc_hosts: true` cloud-init rewrites `/etc/hosts` from a template on **every
  boot**, so a hand edit is gone after the next reboot (seen in the lab). Change the template
  instead: on Ubuntu 24.04 `/etc/cloud/templates/hosts.debian.tmpl`, line
  `127.0.1.1 {{fqdn}} {{hostname}}` → `<proxy-ip> {{fqdn}} {{hostname}}`. With
  `manage_etc_hosts: localhost` it appends `127.0.1.1 <fqdn>` on every boot; set it to `false`
  where it is defined (the instance's user-data, or a file under `/etc/cloud/cloud.cfg.d/`) and
  keep your line in `/etc/hosts`. (cloud-init docs, module "Update Etc Hosts"; the template name
  checked with cloud-init 26.2 on Ubuntu 24.04.)
- The proxy host does **not** join the domain (ADR-009); it only needs the keytab from step 3.

## 2. Install the package

```bash
gh release download -R faircomp/linuxmuster-squid -p 'linuxmuster-squid_*.deb'   # or scp it
apt-get install -y ./linuxmuster-squid_7.3.6_amd64.deb
lmnsquid health          # {"status": "ok"}
lmnsquid version         # {"version": "7.3.6"}  (= dpkg-query -W linuxmuster-squid)
```

The postinst creates the system user `lmnsquid` (in group `docker`), the config
`/etc/linuxmuster-squid/config.yml` with a random API token (0600), `secrets/` (0700) and
`blocklists/`, the git repository `/var/lib/linuxmuster-squid/instances` (the change log of
the instance definitions), and enables and starts the service on `127.0.0.1:8080`. The admin
scripts used below are installed under `/usr/share/linuxmuster-squid/scripts/`.

## 3. Service account and keytab (on the DC)

The proxy authenticates clients with the `HTTP/<proxy-fqdn>` service principal, and its group
helper binds to LDAP as the same account (GSSAPI, no bind password), so the keytab must belong
to a **kinit-capable service account**. One account and one keytab serve all instances on one
host (ADR-008).

Copy `provision-keytab.sh` to the DC (`scp /usr/share/linuxmuster-squid/scripts/provision-keytab.sh root@server:/root/`), then on the DC:

```bash
samba-tool user create svc-squid "$(openssl rand -base64 24)" \
    --description="linuxmuster-squid proxy service account"
samba-tool user setexpiry svc-squid --noexpiry      # a password expiry would kill SSO later (KDC_ERR_KEY_EXP)
bash /root/provision-keytab.sh <proxy-fqdn> svc-squid /root/proxy.keytab
#   == check/append SPN HTTP/<proxy-fqdn> to svc-squid ==
#   == export keytab for svc-squid -> /root/proxy.keytab ==
klist -kt /root/proxy.keytab                          # KVNO n, svc-squid@<REALM> (aes256/aes128/rc4)
```

Move the keytab to the proxy host **without** a stopover on a workstation and remove it from
the DC (it is a domain credential):

```bash
# on the proxy host
ssh root@server 'cat /root/proxy.keytab' \
  | install -m 0600 -o lmnsquid -g lmnsquid /dev/stdin /etc/linuxmuster-squid/secrets/proxy.keytab
ssh root@server 'shred -u /root/proxy.keytab'
# check: the account principal can obtain a ticket with the keytab
kinit -kt /etc/linuxmuster-squid/secrets/proxy.keytab svc-squid && klist && kdestroy
```

`kinit -kt` needs a `/etc/krb5.conf` with `default_realm = <REALM>` on the proxy host (the
containers bring their own). Password reset of the account = new KVNO = re-export the keytab
and `lmnsquid restart <name>` ([`keytab-and-dns.md`](keytab-and-dns.md)).

## 4. Which groups? (on the DC)

```bash
bash /usr/share/linuxmuster-squid/scripts/discover-ad-facts.sh
```

reads the realm on the DC (`realm` in its `smb.conf`, the Kerberos realm; a `REALM=…` given in
the environment is only compared with it and a mismatch is reported as `WARNING`), and prints
the **global role groups** `role-teacher` / `role-student` / `role-staff` (each spans every
school of the domain) for `--ad-group`, the **internet groups** (`internet` for the default
school, `<school>-internet` for the others) for `--internet-group`, and ready-made `create`
commands with `--realm <REALM> --visible-hostname proxy.<domain>` filled in
(`PROXY_FQDN=<name>` for another host name): template A, a teacher and a student proxy, and
template B, one proxy for everybody in `internet` (no teacher/student separation; per
`sophomorix.ini` the group holds teachers, students, parents, staff, extra students/course
members and the school admins of the default school). Use the global role groups: a visitor from another school is then accepted at
the local proxy while teacher/student separation still holds. Do **not** use the per-school
`teachers`/`students` groups unless schools must filter differently, and never a class group
(`5a-students` looks like a role group but is not).

## 5. Create one instance per role

```bash
lmnsquid create --school all --role teachers --ad-group role-teacher \
  --realm <REALM> --visible-hostname <proxy-fqdn> \
  --keytab-secret proxy.keytab --http-port 3128 --school-subnets <subnet>

lmnsquid create --school all --role students --ad-group role-student \
  --internet-group internet --internet-group <school>-internet \
  --realm <REALM> --visible-hostname <proxy-fqdn> \
  --keytab-secret proxy.keytab --http-port 3129 --school-subnets <subnet>

lmnsquid list                       # both instances
lmnsquid status all-teachers        # "health": "healthy" after ~10 s ("starting" right after create)
```

Instance name = `<school>-<role>` (`all-teachers`); the container is `lmnsquid-<name>`, the
definition `/var/lib/linuxmuster-squid/instances/<name>.yaml`. `--school-subnets` may be
generous (`10.0.0.0/8`): the group ACL is the real gate, the subnet only defense in depth.
The image defaults to the maintained, digest-pinned data-plane image (pulled from ghcr.io on
first use — the host needs registry access, or pre-load the image).

## 6. Check the policy

From a client in `<subnet>` (or the proxy host with the `/etc/hosts` note from step 1),
`kinit` as a teacher and a student; `Muster!`-style test users are fine:

```bash
P=http://<proxy-fqdn>; U=http://example.com/
req(){ curl -s -o /dev/null -w '%{http_code}\n' --proxy "$1" --proxy-negotiate -U : "$2"; }
kinit teacher1;  req $P:3128 $U        # 200  teacher on the teacher proxy
                 req $P:3129 $U        # 403  authenticated, not in role-student
kinit student1;  req $P:3129 $U        # 200  student on the student proxy (in internet)
                 req $P:3128 $U        # 403  authenticated, not in role-teacher
kdestroy;        req $P:3128 $U        # 407  no ticket -> Negotiate challenge
kinit teacher1;  req http://<proxy-ip>:3128 $U   # 407  proxy by IP = no SPN match, no SSO
```

403 vs 407 is the proof: authenticated-but-unauthorized vs not authenticated.
`lmnsquid logs all-teachers --tail 20` shows the lines (`TCP_MISS/200 … teacher1@<REALM>`,
`TCP_DENIED/403 …`, `TCP_DENIED/407 … -`).

## 7. Blocklist (optional)

Each instance has its own list; `add` blocks the domain **and all subdomains**:

```bash
lmnsquid blocklist all-students add example.org     # -> [".example.org"]
lmnsquid blocklist all-students list
lmnsquid blocklist all-students reload              # squid re-reads the list (no restart)
lmnsquid blocklist all-students remove example.org && lmnsquid blocklist all-students reload
```

HTTP to a blocked domain → **403**. HTTPS to a blocked domain → the browser shows a
**certificate warning**, no block page: the proxy answers the CONNECT itself with its 403 page
inside TLS with an untrusted throwaway certificate; the blocked server is never contacted, and
traffic to allowed sites is never decrypted (it is spliced). Details, the file path and
UT-Capitole category
lists: [`operations.md`](operations.md#blocklist-per-instance).

## 7a. Category filter and SafeSearch (optional)

```bash
lmnsquid catalog update --wait                 # first catalog (UT1, HaGeZi, …; ~2 min, ~0.5 GB disk)
lmnsquid catalog categories                    # what can be chosen, with variants and sources
lmnsquid filter all-students profile students  # youth protection, security, bypass, SafeSearch
lmnsquid filter all-teachers profile teachers  # security, VPN/proxies, DoH
lmnsquid filter all-students lookup example.org
```

A nightly timer (`linuxmuster-squid-catalog.timer`) keeps the catalog current. Build the catalog
**before** enabling youth protection categories: without a catalog those instances refuse every
request (fail-closed). Details: [`operations.md`](operations.md#category-filter-safesearch-exceptions-per-instance).

## 8. Domains without proxy authentication (optional)

Some services break behind proxy authentication; Microsoft names it among the techniques that
cause Microsoft 365 connection problems. Instead of a bypass on the clients, an instance can let
listed domains through **without a ticket**, still through the proxy (domain filter, no
decryption):

```bash
lmnsquid noauth all-students add sharepoint.com      # -> [".sharepoint.com"]: domain + subdomains
lmnsquid noauth all-students list
lmnsquid noauth all-students reload                  # squid re-reads the lists (no restart)
```

> **Warning:** a listed domain is open to **everyone in `--school-subnets`** without identity:
> exam accounts reach it during an **exam** (OneDrive, Teams, Outlook …), the **Internetsperre**
> does not apply to it, and the access log shows `-` instead of a user. Keep `--school-subnets`
> tight (the default `0.0.0.0/0` means everyone who reaches the port) and the list short.

The blocklist still wins (HTTP 403; HTTPS certificate warning as in step 7). HTTPS passes only
when the TLS SNI is on the list as well; a different SNI or none cuts the handshake. Check from a client in `<subnet>` without
a ticket: `kdestroy; req $P:3129 https://<listed-domain>/` gives 200,
`req $P:3129 http://example.com/` still 407. The recommended Microsoft 365 list with its source
and the details: [`operations.md`](operations.md#domains-without-proxy-authentication-per-instance).
`reload` answers 409 while the instance still runs a data-plane image that does not support the
list; a package release whose pinned image supports it moves the instances onto it.

## 9. Clients

Assign the proxy per role by GPO (silent Kerberos SSO) and force the proxy at the firewall:
[`deployment-gpo.md`](deployment-gpo.md). Clients must use the **FQDN**, never the IP.

## 9a. Manage the proxies from the linuxmuster WebUI (optional)

The package `linuxmuster-squid-webui` adds the page *Squid proxy* to the linuxmuster.net 7.3
WebUI on the **school server** (global administrators only). It talks to the control plane of
each proxy host over the control plane's TLS listener (ADR-018, ADR-019); one WebUI can manage
several proxy hosts (several schools or sites).

**On every proxy host** — turn the TLS listener on (it is off after installing or upgrading).
Add to `/etc/linuxmuster-squid/config.yml` (the management address of this host, the school
server's address as the only client):
```yaml
tls_bind_host: 10.0.0.5
tls_bind_port: 8443
tls_allowed_clients: ["10.0.0.1"]
```
```bash
systemctl restart linuxmuster-squid
journalctl -u linuxmuster-squid -n 5      # "TLS listener on 10.0.0.5:8443 (clients: 10.0.0.1/32)"
lmnsquid tls fingerprint                  # AB:CD:...  -> into the plugin
grep '^api_token' /etc/linuxmuster-squid/config.yml   # the token -> into the plugin
```
- `tls_bind_host` must be an address of this host; `0.0.0.0` is refused (the service does not
  start and says why in the journal). The plain listener on 127.0.0.1:8080 stays for the CLI.
- Allow the port in the host/network firewall **from the school server only**. The token is
  root-equivalent on the proxy host (threat model T5, T18).
- The certificate is self-signed and made once by the package (`/etc/linuxmuster-squid/tls/`,
  key 0600). **Renewing it** (after a host rename, or before it expires after 10 years):
  ```bash
  rm /etc/linuxmuster-squid/tls/api.key /etc/linuxmuster-squid/tls/api.crt
  dpkg-reconfigure linuxmuster-squid      # makes a new pair (and restarts the service)
  lmnsquid tls fingerprint                # enter the new fingerprint in the plugin
  ```
  A CA-issued certificate can replace both files instead (then the plugin may leave the
  fingerprint empty and verify against the system CAs).

**On the school server:**
```bash
gh release download -R faircomp/linuxmuster-squid -p 'linuxmuster-squid-webui_*.deb'
apt-get install -y ./linuxmuster-squid-webui_<version>_all.deb
```
The postinst merges the plugin's permissions (`merge-permissions.py`), writes them to LDAP
(`sophomorix-ui`: it rewrites every user whose permission list changes, which can take a few
minutes on a large school; webui7's own updates do the same) and restarts the WebUI; if the
WebUI does not come back it prints a WARNING with the command to look at. **Log out and in again**, then open
*Squid proxy* and *Add proxy server*: a name (`schule-a`), the URL `https://10.0.0.5:8443`, the
token and the fingerprint, optionally the schools the server belongs to (for the filter only).
*Test connection* checks reachability and token. The connections are stored in
`/etc/linuxmuster-squid-webui/config.yml` (0600 root); the token is never shown again.
Removing the package removes the page and its permissions; `apt-get purge` also removes the
connection list. **AD objects stay:** the service accounts `squid-<host>` and their SPNs that
the plugin created are not removed by removing a connection or the package (*Remove
connection* can disable the account, optionally). Delete them by hand when the host is gone:
`samba-tool user delete squid-<host>` (removes the SPN with it).

If the TLS listener cannot start (the address is no longer on the host, the port is taken),
the service keeps running on 127.0.0.1 for the CLI: `lmnsquid health` shows
`"tls": "failed: …"` and the journal says why; the WebUI cannot reach the host until it is
fixed.

## 10. Updates

```bash
apt-get install -y ./linuxmuster-squid_<new>_amd64.deb # restarts the service, then update-all (*)
lmnsquid update-all                                    # on demand: every instance -> pinned default image
```

(*) Only while the service is enabled or still running: a service switched off with
`systemctl disable --now` stays off, and the instances are not updated
([operations.md](operations.md#keeping-the-service-off)).

Every instance update is health-gated with automatic rollback: the replacement container
is created first, the previous one is kept until the new one is **healthy** and restarted if
it is not. **Upgrading from 7.3.0:** containers created with 7.3.0 run without the blocklist
mount until they are replaced once; the postinst does that (`lmnsquid reconcile`, a few
seconds per instance — containers that already match their definition are left running).
Verify with `docker inspect -f '{{range .Mounts}}{{.Destination}} {{end}}' lmnsquid-<name>`
(shows `/etc/squid/lists`), or run `lmnsquid reconcile` yourself. Both postinst steps log to
`journalctl -t linuxmuster-squid` and print a `WARNING:` in the apt output naming any instance
that could not be brought up; the apt transaction itself never fails over them.

**Downgrading the control plane** below 7.3.11 (the release with the TLS listener): older
versions do not know the `tls_*` keys in `/etc/linuxmuster-squid/config.yml` and do not start
with them. Remove the lines `tls_bind_host`, `tls_bind_port`, `tls_allowed_clients` (and
`tls_cert_file`/`tls_key_file` if set) before installing the older package; the WebUI then
cannot reach that host any more. The WebUI setup never downgrades (it stops with a message).

## 11. Removing

```bash
lmnsquid rm all-students               # container, cache + log volumes, both lists, definition
lmnsquid rm all-students --keep-logs   # same, but keeps the access-log volume lmnsquid-logs-all-students
```

The keytab in `secrets/` and the service account stay (operator-managed). When the last
instance that uses them is gone: `samba-tool user delete svc-squid` on the DC (removes the
SPN with it), `shred -u /etc/linuxmuster-squid/secrets/proxy.keytab` on the host. `apt-get
purge linuxmuster-squid` removes `/etc/linuxmuster-squid`, `/var/lib/linuxmuster-squid` and
`/opt/linuxmuster-squid`; Docker volumes of instances not removed with `lmnsquid rm` stay.

## Change log of the definitions

```bash
git -C /var/lib/linuxmuster-squid/instances log --oneline    # one commit per create/edit/update/rm
```

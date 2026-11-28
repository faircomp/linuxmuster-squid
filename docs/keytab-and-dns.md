<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Keytab & DNS Requirements

The proxy authenticates clients via Kerberos and needs a **keytab** for that,
containing the service principal `HTTP/<proxy-fqdn>`. Verified (P1 E2E, [ADR-007](decisions.md)):
The keytab must contain **a kinit-capable account principal** (not just the
HTTP SPN alias), because the group helper `ext_kerberos_ldap_group_acl` uses it
to authenticate to LDAP via GSSAPI. Negotiate runs with `-s GSS_C_NO_NAME` and decrypts
the `HTTP/<fqdn>` tickets using the same account key.

## Creating the keytab (by the AD admin)

**Default (ADR-009): NO domain join.** Neither the proxy host nor the containers join
the domain. The AD admin creates the keytab **once on the DC** and delivers the
file; the control plane does **not** provision it itself (least privilege).

1. **Recommended — service account + `samba-tool` on the DC (join-free, proven in the E2E and
   against a real linuxmuster.net 7.3 domain).** Create a kinit-capable service account
   (exists only as an AD object — no join) with a **non-expiring password** — otherwise the
   domain password policy expires it and the group helper's LDAP bind fails
   (`KDC_ERR_KEY_EXP`), taking SSO down — attach the `HTTP/<proxy-fqdn>` SPN to it and export
   its keytab → file into `secrets_dir`:
   ```bash
   samba-tool user create svc-squid "$(openssl rand -base64 24)" --description="linuxmuster-squid proxy service account"
   samba-tool user setexpiry svc-squid --noexpiry
   bash /usr/share/linuxmuster-squid/scripts/provision-keytab.sh <proxy-fqdn> svc-squid /root/proxy.keytab
   ```
   `provision-keytab.sh` (installed by the .deb, also in the repo under `scripts/`) checks for
   duplicate SPNs and is idempotent. The group helper `ext_kerberos_ldap_group_acl` binds to
   LDAP as this account via GSSAPI — no bind password, no admin credentials anywhere. Full
   walk-through incl. the copy to the proxy host: [`install.md`](install.md).
2. *(Alternative, only if the proxy host is a domain member anyway.)* `net ads keytab`
   or `msktutil` (with `--auto-update` against password rotation) uses the machine-account
   keytab. **Not needed** for the pure container model — and a join per instance would even
   be counterproductive (machine-account rotation makes keytabs stale).

## Handing the keytab to the instance

- Store it as a **Docker secret**: file in `secrets_dir` (default
  `/etc/linuxmuster-squid/secrets`), filename == the instance's `keytab_secret`.
  The control plane mounts it **read-only** under `/run/secrets/<keytab_secret>`
  (= `KEYTAB` in the container). The file must exist before the instance starts: the
  control plane refuses (409) a missing, empty, symlinked or directory keytab instead of
  letting Docker create a directory in its place (bind mount as a `Mount`, which fails on a
  missing source).
- **Permissions:** `0600` on the host, mounted read-only. The container entrypoint (as
  root, with `DAC_OVERRIDE`) copies the keytab once to `/run/lmnsquid/keytab`
  (proxy-readable, `0600`), so that Squid, running as `proxy`, can read it — the
  mounted keytab stays `0600`. **Never into the env/log.**
- **One keytab per proxy host** (ADR-008: the instances share the FQDN, the SPN is
  port-independent) — but no shared keytab across proxy hosts/schools.
- **Rotation:** `net ads` keytabs become invalid through machine-password rotation
  → `msktutil --auto-update` or re-export; re-export service-account keytabs on a
  password change. After rotation, recreate the instance (re-mount the secret) or
  `restart` it.
- **Rotation of the proxy's service account (revoking a keytab):** exporting again does
  **not** revoke anything (same key, see below). `provision-keytab.sh <fqdn> <account> <out>
  --rotate` sets a new random password first (`samba-tool user setpassword --random-password`,
  KVNO + 1) and exports only the new key: every older copy of the keytab gets no tickets any
  more, and clients holding a service ticket of the old KVNO fail until they get a new one
  (log off/on or `klist purge`). `--rotate-keep-previous` exports the current key first and
  appends the new one, so the keytab holds both KVNOs and tickets already issued keep working
  until they expire (default ticket lifetime 10 h); the old key then still decrypts and could
  forge tickets for this proxy until the next rotation, but cannot obtain tickets (no kinit).
  The WebUI's *Keytab* button uses `--rotate-keep-previous` for an existing account and
  `--rotate` when "invalidate at once" is ticked; a newly created account needs no rotation.
  Verified on the e2e Samba DC (scripts/tests/provision_keytab_smoke.sh, case I) and in the lab.
- **AES only (`msDS-SupportedEncryptionTypes`):** a user account without this attribute gets
  **RC4** service tickets from the Samba KDC (e2e DC: `klist -e` shows `Etype (skey, tkt):
  aes256-cts-hmac-sha1-96, DEPRECATED:arcfour-hmac`). Both rotate modes of
  `provision-keytab.sh` set it to `24` (AES128 0x08 + AES256 0x10) before the new password, the
  WebUI plugin sets it on every account it creates. An account whose password predates AES keys
  (very old domains) needs a new password after setting it, which the rotation does. Check:
  ```bash
  ldbsearch -H /var/lib/samba/private/sam.ldb '(sAMAccountName=squid-<host>)' msDS-SupportedEncryptionTypes
  klist -ke /etc/linuxmuster-squid/secrets/proxy.keytab     # on the proxy: aes256-cts entries
  kinit <user>; kvno HTTP/<proxy-fqdn>; klist -e            # on a client: "tkt: aes256-cts-hmac-sha1-96"
  ```
  For a hand-made account (`svc-squid`, section 3 of install.md) run the script with `--rotate`
  once, or set the attribute by hand (`ldbmodify`) and reset the password.

## KVNO & SPN pitfalls (verified)

- **Exporting the keytab multiple times is harmless** — `samba-tool domain exportkeytab` writes
  the *current* keys, changes **no** password and does **not** bump the KVNO. BUT it
  **appends to** an existing file → which is why `provision-keytab.sh` does `rm -f` before the
  export (otherwise stale KVNO entries accumulate and Squid may pick the wrong one).
- **Password reset / re-join (same name) invalidates old keytabs** — every reset
  increments the KVNO (`msDS-KeyVersionNumber`); old keytabs go stale (`KRB_AP_ERR_MODIFIED`
  or "matching key not found in keytab"). → **Re-export** the keytab and re-mount/`restart`
  the instance.
- **The same SPN on two accounts = breakage** — an SPN (`HTTP/<fqdn>`) must be
  **unique** domain-wide, otherwise the KDC cannot disambiguate (`KRB_AP_ERR_MODIFIED`, often
  NTLM fallback). `provision-keytab.sh` checks this beforehand (`ldbsearch`) and is idempotent;
  to check manually: `setspn -X` (Windows) or
  `ldbsearch -H .../sam.ldb '(servicePrincipalName=HTTP/<fqdn>)' sAMAccountName` (Samba).
- **No computer account with the proxy's name** — `host/` is an alias of `HTTP/` (the
  `sPNMappings` attribute on `CN=Directory Service,CN=Windows NT,CN=Services,CN=Configuration,…`
  lists `http` under `host=`, in AD and in Samba). A computer account `PROXY$` holds
  `host/proxy` and `host/proxy.<domain>` and with them, for the KDC, `HTTP/proxy.<domain>`.
  `samba-tool spn add HTTP/proxy.<domain> svc-squid` then only logs
  `check_spn_alias_collision: … when 'host/proxy.<domain>' is on 'CN=PROXY,…'` and adds the SPN
  anyway (seen in a real installation, 2026-10-30). Typical cause: the proxy host in
  `devices.csv` with a role that gets a computer account; use the role **`iponly`** (DNS
  records, no account; [`install.md`](install.md) step 1). `provision-keytab.sh` looks for
  `HTTP/<fqdn>`, `host/<fqdn>` and `host/<short-name>` on any other account on every run (also
  when the SPN is already on the service account) and stops with `FATAL`, exit ≠ 0, before it
  changes or exports anything. Without `ldbsearch` (package `ldb-tools`, a dependency of
  linuxmuster-base7), without read access to `sam.ldb` or when `ldbsearch` fails it stops as
  well, with the reason.

## DNS & time requirements (hard)

- **A record** for every proxy FQDN (`visible_hostname`). From `devices.csv`: role
  **`iponly`** (A/PTR without a computer account), never a role with a computer account (see
  "No computer account with the proxy's name" above).
- **Forward + reverse DNS** OR `rdns = false` — the image already generates
  `/etc/krb5.conf` with `rdns=false` + `/etc/ldap/ldap.conf` `SASL_NOCANON on`, so that
  the `ldap/` SPN is formed from the literal DC name (not via PTR).
- **No `wpad` PTR** — breaks SSO for Firefox/Chromium on Linux.
- **NTP** in sync with the DC (Kerberos skew < 5 min).
- Clients must reach the proxy via **FQDN**, never via IP (otherwise no Kerberos).

See also: [`architecture.md`](architecture.md), [`decisions.md`](decisions.md) (ADR-007/008/009).

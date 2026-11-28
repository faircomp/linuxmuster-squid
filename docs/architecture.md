<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Architecture — linuxmuster-squid

Status document. Keep it up to date with every substantive change (see
`CLAUDE.md` → Documentation maintenance). Sources for the verified statements: see
`docs/references.md` (created in P0).

## 1. Context: linuxmuster.net 7

- linuxmuster.net **7.3** (Ubuntu 24.04), identity via **Samba AD DC** on the
  linuxmuster server; **OPNsense** as firewall/router; Sophomorix as the
  user/device backend.
- Default network `10.0.0.0/16`; server `10.0.0.1`, OPNsense gateway `10.0.0.254`.
  Zones: GREEN (internal/trusted) ↔ RED (Internet).
- **Roles** live in the AD attribute `sophomorixRole` (teacher/student/examuser/…).
  Usable **groups**: the global `role-teacher`/`role-student`/`role-staff` (span all
  schools — the recommended binding), or per school `teachers`/`students` for
  **default-school** (unprefixed), `<schule>-teachers`/`<schule>-students` otherwise.
  The group helper binds to LDAP via GSSAPI as the keytab's service-account principal
  (`keytab-and-dns.md`) — never as admin, no bind password. Cross-school
  lookups: **Global Catalog 3268**.
- **Existing proxy:** Squid **in OPNsense** with Kerberos SSO via
  `os-web-proxy-sso` — **deprecated/unmaintained**. This project fills that gap.

## 2. Target picture: Control Plane / Data Plane

```
   Admin ──CLI (Typer/httpx)──▶ REST-API (FastAPI, localhost-only, Bearer)
                                     │  Reconciler + Updater
                                     │  git state (instances/*.yaml)
                                     ▼  docker-py (container lifecycle)
        ┌───────────────┬───────────────┬───────────────┐
        ▼               ▼               ▼               ▼
   squid: schuleA-  schuleA-        schuleB-        schuleB-      ← Data Plane
          teachers  students        teachers        students        (school×role)
        └── Kerberos-SSO against Samba-AD · group-ACL · Egress ▶ OPNsense (RED)
```

- **Data Plane:** N Squid containers, one per (school × role). One generic
  image, everything instance-specific from env + secrets.
- **Control Plane:** hardened systemd service; **one** core engine, with the
  REST-API on top; the CLI is a thin client of the API (no duplicated code).

## 3. Data Plane instance (Squid)

- **Image:** `FROM ubuntu:24.04` + **`squid-openssl`** (on Debian/Ubuntu,
  SSL/peek-splice lives only there; includes all Kerberos/LDAP helpers) + `squidclient`
  (separate package) + `krb5-user` + `gettext-base`. The envsubst entrypoint renders
  `squid.conf` per instance from a template (whitelist variables only).
- **Auth:** explicit forward proxy (no intercept — proxy auth is impossible
  there). `auth_param negotiate .../negotiate_kerberos_auth -k ${KEYTAB}
  -s GSS_C_NO_NAME` — Squid accepts **any** principal present in the keytab (key
  match), so the `HTTP/<connect-fqdn>@REALM` SPN(s) the clients target (realm
  UPPERCASE) only need to exist in the keytab. The SPN host is the FQDN clients
  configure; the port is not part of the SPN.
- **Authz:** `external_acl_type ... %LOGIN ext_kerberos_ldap_group_acl -g ${AD_GROUP}
  -D ${REALM}` → `acl role_group external ...`. Authorization runs only after
  successful authentication (`%LOGIN`).
- **School scope:** `acl school_net src ${SCHOOL_SUBNETS}` (a school is identified
  by its subnet — no marker "on the wire").
- **HTTPS filtering without decryption:** preferably SNI **peek + splice**
  (squid-openssl; throwaway certificate only to enable the bump machinery, **never**
  distributed to clients), fallback CONNECT `dstdomain` (no SSL needed). Allowed traffic is
  spliced, never decrypted. A CONNECT that `http_access` denies (e.g. a blocked host) is
  answered by squid itself: `200`, then TLS with the untrusted throwaway certificate and its 403
  page inside (squid's error delivery on an ssl-bump port; the target is never contacted; the
  browser shows a certificate warning). A blocked SNI behind an allowed CONNECT host is
  **terminated during the handshake** (`ssl_bump terminate`), without any page (ADR-002,
  clarification).
- **Blocklist per instance:** `<blocklists_dir>/<name>/blocked.domains` on the host
  (`/etc/linuxmuster-squid/blocklists/…`), the directory bind-mounted read-only at
  `/etc/squid/lists` — the path the template reads for `dstdomain` and
  `ssl::server_name`. Managed via `lmnsquid blocklist <name> add|remove|list|reload`
  (the API endpoints below); `reload` = `squid -k reconfigure` inside the container
  (docker exec), no restart. Entries are `.example.org` = domain + subdomains. Squid reads
  copies under `/run/lmnsquid/lists/` that `lists-sync.sh` builds from the mounted files at
  start and before every reload (its messages go to the container log and into the reload
  answer as `notices`), without entries a listed parent domain covers (squid 6 stops
  with `FATAL: Bungled` when such an entry precedes its parent); the control plane never writes
  them in the first place. UT Capitole/Toulouse
  category lists via `blocklist-refresh.sh` (host cron) into the same file.
- **Domains without proxy authentication per instance (ADR-016, optional):**
  `<blocklists_dir>/<name>/noauth.domains` in the same mounted directory (no extra mount, the
  container spec is unchanged), managed via `lmnsquid noauth <name> add|remove|list|reload`.
  A listed domain is reachable from `school_net` without a ticket; the blocklist wins; a
  CONNECT on this path must carry a listed SNI (no SNI → terminated); the list ACL is
  `dstdomain -n` (no reverse DNS). Empty by default (= the old behaviour). A missing
  `noauth.domains` (older control plane) is an empty list;
  `noauth reload` refuses (409) when the running container does not read the list (an image
  from before ADR-016). Price: no identity for these requests (exam mode, Internetsperre;
  threat model T16).
- **Kerberos clock skew per instance (ADR-017):** `KRB5_CLOCKSKEW_SECONDS` (300–7200, default
  300) → `clockskew` in the rendered `krb5.conf`; validated in the API model and again in the
  entrypoint (`FATAL` before anything is rendered).
- **Hardening:** `cache_effective_user proxy`; Keytab as a secret (tmpfs, readable by
  `proxy`); `KRB5CCNAME=FILE:` (the kernel-keyring ccache fails when unprivileged);
  `read_only` rootfs + tmpfs; `cap_drop: ALL` (+ minimal SETUID/SETGID/DAC_OVERRIDE);
  manager ACL localhost only; logs → stdout/stderr; healthcheck = an unauthenticated
  request that must return **407** (proves Squid is up *and* enforcing Kerberos).

- **Category filter (ADR-022):** an `external_acl_type` helper (`lmn-filter-acl`, Python,
  `concurrency`, ttl 60 s) per instance decides from the instance's `filter.json` /
  `allowed.domains` (list directory) and the host-wide catalog mounted read-only at
  `/etc/squid/catalog` (one SQLite file, page cache shared by all instances) and the admin's own lists next to it:
  exceptions → protected list → categories with their chosen variant and schedules; fail-closed for youth protection.
  HTTP block page `ERR_LMN_BLOCKED`; SafeSearch via `hosts_file` (`/etc/hosts` +
  `safesearch.hosts`); anonymous statistics in `filter.log` (day + category).
- **Activity log (ADR-023, off by default):** with `ACTIVITY_LOG_ENABLED=1` squid sends one
  `lmnactivity` line per request (second, user, domain, status, size, category) over UDP to
  `lmn-activity-logd` in the same container, which writes finished files into the host spool
  mounted at `/var/log/lmnsquid-activity` while the log is on.

## 4. Control Plane

- **REST-API (FastAPI/uvicorn):** CRUD over instance definitions +
  lifecycle actions (`start/stop/restart/update/rollback/status/logs`) + the
  per-instance blocklist (`GET/POST/DELETE …/blocklist`, `POST …/blocklist/reload`) and
  noauth list (`GET/POST/DELETE …/noauth`, `POST …/noauth/reload`).
  `DELETE /v1/instances/{name}` removes container, cache + log volumes and both
  lists (`?keep_logs=true` keeps the log volume).
  `HTTPBearer(auto_error=False)` + `hmac.compare_digest`; app-wide dependency;
  plain listener on **127.0.0.1** (on a non-loopback `bind_host` `main.py` warns, the token
  would travel in cleartext); optionally a **second, TLS listener** on the management address
  (`tls_bind_host`, ADR-018: self-signed certificate from the postinst, pinned by clients,
  `0.0.0.0` refused, optional `tls_allowed_clients`) for off-host clients such as the WebUI
  plugin; secret in `config.yml` `chmod 600`; **audit log** of every mutation.
  For clients: `GET /v1/status` (container state of all instances in one call) and
  `GET /v1/schema` (JSON schema of the instance model with its defaults).
- **Category catalog and filter (ADR-022):** `lmnsquid-catalog update` (nightly timer as
  `lmnsquid`, or `POST /v1/catalog/update`) downloads UT1/HaGeZi lists and builds the catalog
  streaming (sort on disk), checked and switched atomically; `GET|PUT …/filter`, `…/catalog/custom…`,
  `…/allowlist`, `…/filter/lookup`, `…/filter/stats` write the instance's files and reconfigure
  the running squid. `filterdecision.py` is shared byte for byte with the image's helper.
- **Activity log (ADR-023):** `lmnsquid-activity collect` (timer every 30 s) sums the spool
  files into one SQLite file per instance and local day (per minute, per hour, per day and
  domain), retention by whole files; `GET|PUT …/activity`, `POST /v1/activity/{users,timeline,
  domains,search,export}` restricted to the caller's users list and audited before reading,
  `GET /v1/activity/audit`.
- **Reconciler:** declarative, git-versioned state (`instances/*.yaml`) →
  renders config, reconciles actual against desired state (docker-py).
- **Updater:** pull-by-**digest** (`image@sha256:`), health-gated, **auto-rollback**
  to the last known-good; digest bumps as human-merged PRs (Renovate `docker:pinDigests`,
  `automerge:false`; raised by hand while Renovate is disabled) + CI image publish. No Watchtower.
- **CLI (Typer/httpx):** exclusively via the REST-API — **one** audited
  path to the Docker daemon.
- **WebUI plugin (package `linuxmuster-squid-webui`, ADR-019):** runs inside
  linuxmuster-webui7 on the school server, not on the proxy host. Keeps a list of control planes
  (`/etc/linuxmuster-squid-webui/config.yml`, 0600 root), talks to each over its TLS listener
  with the pinned fingerprint and the bearer token, and offers what the API offers, for
  global administrators only:
  ```
  Browser ──WebUI session──▶ linuxmuster-webui7 (school server) ── plugin lmn_squid
                                    │ /api/lmn/squid/<connection>/...   (globaladministrator)
                     TLS, pinned ┌──┴──────────────┐ TLS, pinned
                                 ▼                 ▼
              control plane proxy-a:8443     control plane proxy-b:8443   (one per host)
  ```
  Each server is queried on its own request with short timeouts, so one that is down does
  not block the page. It can also **set up a new host** (ADR-021: read-only precheck on the DC,
  SSH with a confirmed host key, fixed idempotent steps, the bundled `linuxmuster-squid` .deb of
  the same build) and **deliver keytabs** (ADR-020: service account per host, export on the DC
  into tmpfs, `PUT /v1/secrets` over the pinned connection). Long steps run as detached jobs
  with a progress file.
- **Docker access:** docker-py; **socket access is root-equivalent** → behind
  `docker-socket-proxy`/rootless Docker, API never public.

## 5. Client control (production use)

- Explicit proxy assignment via **GPO** (Edge/Chrome `ProxySettings=fixed_servers`;
  Firefox `policies.json` `Proxy` + `Authentication.SPNEGO`). Silent Kerberos SSO:
  proxy FQDN in the Local Intranet zone (Site-to-Zone) **or** `AuthServerAllowlist`.
- **Per role:** per-user proxy policy + **security filtering** on
  `<schule>-teachers`/`-students` or GPP item-level targeting; optional loopback
  for room/PC-based control.
- **Security is enforced by the group ACL, not the GPO** — a student on the
  teacher proxy is rejected by the ACL (403). WPAD/PAC only as a fallback; **no
  wpad-PTR** (breaks Linux SSO).

## 6. Data flows (auth path, brief)

1. Client (GPO-controlled) → CONNECT/GET to proxy FQDN:port.
2. Squid `407 Proxy-Authenticate: Negotiate` → client sends a Kerberos ticket (SSO).
3. `negotiate_kerberos_auth` checks against the Keytab → username (`%LOGIN`).
4. `ext_kerberos_ldap_group_acl` checks group membership (ticket/LDAP, SRV).
5. `http_access` (first-match-wins): the port/CONNECT/IP-literal denies →
   `deny noauth+blocked` → `allow noauth school_net` (no ticket asked; empty list = never) →
   `deny !authenticated` → `deny blocked` → `allow authenticated role_group school_net` →
   `deny all`. Result 200 / 403 / 407.
6. HTTPS (CONNECT, no decryption): `ssl_bump` peeks at the ClientHello (step 1) and at step 2
   terminates a blocked SNI, and for a CONNECT to a noauth domain an SNI that is not on the
   noauth list or a missing SNI; everything else is spliced.

## 7. edulution plugin (optional, ADR-024)

`linuxmuster-squid-edulution` puts the WebUI plugin's two pages into edulution (2.3.117+) as the
apps *Squid-Proxy* and *Internetnutzung*: a container `edulution-plugin-lmn-squid` on the
edulution host, on `edulution-ui_default` without a published port, behind edulution's Traefik
route `/plugin/lmn-squid/` with the forwardAuth middleware `edulution-keycloak-auth`.

```
browser ──https──► Traefik ──forwardAuth──► edu-api /auth/verify   (X-Auth-User, groups)
                      │
                      └──► plugin container ──auth/verify (token = header?)──► edu-api
                               │  manage_core / activity_core / sshsetup (shared with webui/)
                               ├──pinned TLS + token──► control planes (own connections)
                               ├──LDAPS, pinned, read-only bind──► AD (scope, roles)
                               └──SSH, per action, admin login──► DC (precheck, keytab)
```

Nothing new runs on the school server; the WebUI plugin and the edulution plugin manage the same
proxies side by side (one token per control plane, both hosts in its TLS allowlist).

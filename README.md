<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# linuxmuster-squid

Containerized, multi-instance **Squid proxy for [linuxmuster.net](https://linuxmuster.net) 7**
with **Kerberos SSO** against Samba Active Directory and **group-based
access rules** (teachers / students), one isolated instance per
**(school × role)** — managed via a **REST API + CLI**.

> **Status:** **code-complete & E2E-verified** (all 11 phases
> P0–P11, `run.sh all` green: Unit 62 + mypy + ruff + E2E 13/13 (incl. internet-gate, crabbox-verified) + docker integration +
> `.deb` install/upgrade + class load 50/50; security review with all findings fixed —
> see **[`debian/changelog`](debian/changelog)**, versions `7.3.N` for linuxmuster.net 7.3). Before
> production use, still **human gates**: manual Windows GPO acceptance
> (**[`docs/deployment-gpo.md`](docs/deployment-gpo.md)**), GPG signing of the `.deb`
> with the linuxmuster key, site-specific AD facts (Realm/Base DN/group DN).

## Why

linuxmuster.net 7 still uses Squid, but **built into OPNsense** — with
Kerberos SSO via the **`os-web-proxy-sso`** plugin, which is **deprecated/unmaintained**
(removal planned from OPNsense 26.1). Group policies (teachers/students)
hang on a fragile community plugin, **there is no multischool isolation**,
and the proxy shares resources with routing/NAT on the firewall.

`linuxmuster-squid` extracts the identity/filter layer out of the firewall and
cleanly delivers the two things the OPNsense approach never had: **robust
teacher/student group policy** and **multischool isolation** — while reusing
the same AD/Kerberos infrastructure the school already operates.

## Architecture at a glance

- **Data Plane:** N Squid containers (one per school × role). Explicit forward proxy
  (Kerberos proxy auth is technically impossible in transparent mode),
  authentication via `negotiate_kerberos_auth`, authorization via
  `ext_kerberos_ldap_group_acl` against the instance's AD group. HTTPS is
  **not decrypted** (SNI peek/splice or CONNECT `dstdomain`). Per-instance domain
  blocklist: HTTP → 403, HTTPS → certificate warning in the browser (squid's 403 inside TLS
  with an untrusted throwaway certificate; the blocked server is never contacted, allowed traffic
  is never decrypted).
  Optional per-instance list of domains reachable without proxy login from the school subnets
  (e.g. Microsoft 365; the blocklist still wins).
  **Category filter** per instance (ADR-022): youth protection, security, VPN/proxy/DoH bypass,
  ads, telemetry, distraction, AI services, expert categories… from free lists (UT1 CC BY-SA 4.0,
  HaGeZi GPL-3.0, ShadowWhisperer, StevenBlack, Sinfonietta and others) in one host-wide SQLite
  catalog (millions of entries without slowing squid down), lists and strictness per category,
  own lists, templates, schedules, SafeSearch (Google, YouTube, Bing, DuckDuckGo, Ecosia, Brave Search) without
  decryption, exceptions, "why is X blocked?" and anonymous statistics.
- **Control Plane:** hardened systemd service with **REST API** (FastAPI) and
  **CLI** (Typer, thin client) — creates instances, configures policies, and
  **updates digest-pinned with health-check auto-rollback**. Shipped as a
  signed `.deb`.

- **WebUI plugin (optional):** `linuxmuster-squid-webui` adds the page *Squid proxy* to the
  linuxmuster.net 7.3 WebUI for global administrators; it manages one or more proxy hosts over
  their opt-in TLS listener with a pinned certificate.
  A second page *Internetnutzung* (under Klassenzimmer) shows the optional activity log (ADR-023, off by default per
  instance, domain and minute, no URLs): teachers see the students of their own classes (no
  projects), school administrators their school, global administrators everything; every access
  is audited.

| Package | Install on | What |
|---|---|---|
| `linuxmuster-squid` (amd64) | the proxy host (Docker VM) | control plane, CLI, service |
| `linuxmuster-squid-webui` (all) | the linuxmuster server (WebUI) | the WebUI plugin `lmn_squid` |

Both come from this repository with the same version; they talk over HTTPS, neither depends on
the other being installed on the same host.

Details: [`docs/architecture.md`](docs/architecture.md).

## Usage

**1. Install** on the proxy host (a Linux/Docker VM — *not* the linuxmuster server):
```bash
# fetch the .deb from the latest release (CI builds it per tag) and install
gh release download -R faircomp/linuxmuster-squid -p 'linuxmuster-squid_*.deb'
sudo apt install -y ./linuxmuster-squid_*.deb     # postinst: user + config, starts on 127.0.0.1:8080
sudo lmnsquid health                              # {"status":"ok"} (CLI is on PATH: /usr/bin/lmnsquid)
```
The keytab is created **once on the Samba AD DC** (service account + `provision-keytab.sh`,
shipped under `/usr/share/linuxmuster-squid/scripts/`) and copied to
`/etc/linuxmuster-squid/secrets/` on the proxy host — see [`docs/keytab-and-dns.md`](docs/keytab-and-dns.md).
The complete procedure as tested against a real linuxmuster.net 7.3 domain — prerequisites,
keytab, instances, checks, blocklist, updates, removal — is [`docs/install.md`](docs/install.md).

**2. Create the proxies.** Use the **global role groups** (`role-teacher` / `role-student`)
so a visitor from another school is accepted at the local proxy, and list **one `internet`
group per school** so the linuxmuster *Internetsperre* still works everywhere (a user passes
if in **any** of them):
```bash
# one teacher proxy (:3128) + one student proxy (:3129) for the whole domain
sudo lmnsquid create --school all --role teachers --ad-group role-teacher \
  --realm EXAMPLE.ORG --visible-hostname proxy.example.org \
  --keytab-secret proxy.keytab --http-port 3128 --school-subnets 10.0.0.0/8

sudo lmnsquid create --school all --role students --ad-group role-student \
  --internet-group internet --internet-group school2-internet \
  --realm EXAMPLE.ORG --visible-hostname proxy.example.org \
  --keytab-secret proxy.keytab --http-port 3129 --school-subnets 10.0.0.0/8
```
> `bash /usr/share/linuxmuster-squid/scripts/discover-ad-facts.sh` (on the DC) reads the realm
> there and prints the global role groups, the internet groups per school and the `create`
> commands.
> `--image` defaults to the maintained, digest-pinned image.

**3. Everyday commands:**
```bash
lmnsquid list                              # all instances
lmnsquid status all-teachers               # health / running / image
lmnsquid logs all-students --tail 100      # live access + squid log
lmnsquid edit all-teachers --internet-group internet --internet-group school2-internet
lmnsquid update all-teachers               # -> maintained default image (health auto-rollback)
lmnsquid update-all                        # every instance -> default image
lmnsquid rollback all-teachers             # to the last known-good
lmnsquid reconcile                         # re-apply stored state (restore / after a crash)
lmnsquid blocklist all-students add example.org    # block a domain + subdomains (HTTP 403, HTTPS cert warning)
lmnsquid blocklist all-students reload             # apply without restart; list / remove likewise
lmnsquid noauth all-students add sharepoint.com    # reachable WITHOUT proxy login from the school subnets
lmnsquid noauth all-students reload                # (exam mode and Internetsperre do not apply: docs/operations.md)
lmnsquid rm all-students                   # container + cache/log volumes + both lists (--keep-logs keeps the logs)
lmnsquid version
```

**4. Point clients at the proxy** per role via **GPO** (silent Kerberos SSO; the visitor case
is handled by the global role groups) — full recipe in [`docs/deployment-gpo.md`](docs/deployment-gpo.md).
The proxy binds all interfaces by default; an unauthenticated request returns **407**. Day-to-day
operations, logs & on-disk paths: [`docs/operations.md`](docs/operations.md).

## Development & Tests

The fast tier (lint/unit) runs locally/CI; `make deb` builds the package with
dpkg-buildpackage (which needs no root; in the `ghcr.io/linuxmuster/lmndev-runner:24.04`
container exactly like CI, started as root for `apt-get build-dep`: the command, with the mount a
git worktree needs, is in the `Makefile`). It builds the tracked files only, as they are in the
working tree: uncommitted edits are built under the changelog's version, and `make deb` warns
and lists every modified, deleted, staged, removed or new (not added, so not built) file. The version
is the top entry of `debian/changelog` — the only place it is edited. The Python dependencies
of the venv come only from `controlplane/requirements.lock` (exact versions with SHA-256
hashes, pip included); never edit it by hand: change `controlplane/pyproject.toml`, then
`bash packaging/lock-deps.sh` (uv comes from `packaging/requirements-uv.lock`, proven first;
`--upgrade` moves every pin to the newest release that is at least 7 days old; `--gate` is the
gate of CI and of every build, run before anything from a lock is installed). Only wheels are installed. Lock updates are PRs, raised by hand while Renovate is disabled. The **heavy tier** — the real
Kerberos E2E (Samba AD DC + Squid + client, proving *teacher→200 /
student→403 / blocked→403 / no-ticket→407*) — needs a **Linux host with
Docker**. Aggregator:
`bash scripts/tests/run.sh [lint|unit|quick|e2e|all]`.

## Security (brief)

Keytabs are domain credentials (secret/tmpfs, least-privilege). **No
HTTPS decryption** (privacy-friendly, no client CA rollout). Control-plane
Docker socket access is **root-equivalent** — API only on
localhost, or the opt-in TLS listener on the management network (pinned certificate, client
allowlist), token, behind a socket proxy. The WebUI plugin holds those tokens: global
administrators only. More:
[`docs/threat-model.md`](docs/threat-model.md) · [`docs/keytab-and-dns.md`](docs/keytab-and-dns.md).

## License

**`GPL-3.0-or-later`** — consistent with the GPL ecosystem of linuxmuster.net.
The project is [REUSE 3.3](https://reuse.software)-compliant: every file carries an
SPDX header, license texts live in [`LICENSES/`](LICENSES/), and `reuse lint` is gated
in CI. See [`docs/decisions.md`](docs/decisions.md) (ADR-000). © Kevin Stenzel.

**The pages of the edulution plugin** (`edulution/frontend/`, shipped only inside the
container image of `linuxmuster-squid-edulution`) are built with edulution's component
library **`@edulution-io/ui-kit` 2.3.117 (AGPL-3.0-or-later)** and other npm packages under
permissive licences. The built pages are therefore a combined work under GPL-3.0-or-later and
AGPL-3.0-or-later (GPLv3 section 13 allows the combination): whoever runs them for users over a
network must offer those users the corresponding source. That source is this public repository
(`edulution/frontend/` with its `package-lock.json`) and, for the ui-kit,
<https://github.com/edulution-io/ui-kit> / the `@edulution-io/ui-kit` package on npm. The
licence texts of every bundled npm package are served with the pages as
`/plugin/lmn-squid/static/THIRD-PARTY-LICENSES.txt` and are in the image under
`/opt/lmn-squid-edu/static/`. The ui-kit also carries branding conditions of Digitale Schule
Innovationsberatung GmbH for the name and logos of edulution (`LICENSE_EXCEPTIONS.md`, bundled
unmodified); how they meet this plugin is described, not decided, in ADR-024. See ADR-015
(addendum) and ADR-024. Both apps link the source and the licence texts in their footer.


<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Operations

Quick reference for day-to-day operations. Architecture → [`architecture.md`](architecture.md),
client rollout → [`deployment-gpo.md`](deployment-gpo.md), keytabs/DNS →
[`keytab-and-dns.md`](keytab-and-dns.md).

## Installation (control-plane tooling)

```
apt install ./linuxmuster-squid_<version>_amd64.deb   # or from the lmn73 apt repo
systemctl status linuxmuster-squid                    # should be "active"
```
The postinst creates the system user `lmnsquid` (in group `docker`), generates a
random API token in `/etc/linuxmuster-squid/config.yml` (0600) and enables and starts the
service (bound to `127.0.0.1:8080`). After that the package keeps the admin's decision:
[Keeping the service off](#keeping-the-service-off).

## Managing instances (CLI = thin client of the REST API)

> **Tip:** The global role groups (`--ad-group`), the internet groups per school
> (`--internet-group`) and ready-made `create` commands are printed by
> `/usr/share/linuxmuster-squid/scripts/discover-ad-facts.sh` (run on the DC, join-free) —
> prevents mistyped group names (which would otherwise cause a silent 403). First-time setup
> end to end: [`install.md`](install.md).

```
lmnsquid create --school default-school --role teachers --ad-group teachers \
  --realm LINUXMUSTER.MEINESCHULE.DE \
  --visible-hostname proxy-teachers.linuxmuster.meineschule.de \
  --keytab-secret proxy.keytab \
  --school-subnets 10.1.0.0/16 --school-subnets 10.3.0.0/16
lmnsquid list
lmnsquid status default-school-teachers
lmnsquid stop|start|restart default-school-teachers
lmnsquid logs default-school-teachers --tail 100
lmnsquid rm default-school-teachers               # + cache/log volumes, both lists, .prev; --keep-logs keeps the log volume
```
The keytab must already be present as secret `<keytab-secret>` in `secrets_dir`
(`/etc/linuxmuster-squid/secrets`) — see `keytab-and-dns.md`. It is checked before any
container is made (a regular, non-empty file, no symlink, no directory): otherwise `create`,
`edit`, `update` and `start` answer **409** with `keytab secret '<name>' missing in …`, no
container is created, and `create`/`edit` keep the definition — `lmnsquid status <name>` shows
`"problem": "keytab"`. Provision the keytab, then `lmnsquid start <name>`. A group/world-readable
keytab only warns in the journal (`chmod 600`). (Up to 7.3.9 Docker created an empty
*directory* with the keytab's name on the host and the container failed as "not healthy";
remove such a directory before provisioning the file.)
`start` and `restart` of an instance without a container (never created, its creation
failed, removed by hand) create it from the stored definition, health-gated, like `reconcile`
for that one instance (up to 7.3.9 they answered `exists: false` and did nothing).

- **`--image` is optional:** it defaults to the maintained, digest-pinned data-plane
  image; pass `--image ghcr.io/…@sha256:<digest>` only to override a specific instance.
- **`--school-subnets` is repeatable:** `--school-subnets 10.1.0.0/16 --school-subnets 10.3.0.0/16`
  (a comma- or space-separated single value works too).
- **`--internet-group` (optional, repeatable):** also require the linuxmuster **internet**
  group — honours *Internetsperre* (removing a user from the group blocks their new requests
  within ~10s). List **one per school** (`--internet-group internet --internet-group
  msg-internet`) so it covers **visitors** too and works with global `role-teacher`/`role-student`
  proxies — a user passes if in **any** listed group. Omit to enforce the role group only.
- **`lmnsquid rm <name>`** removes the container, the cache volume, the **log volume**
  (`lmnsquid-logs-<name>` = access-log history, personal data), the list directory (blocklist
  and noauth list) and
  the definition (+ its `.prev` rollback note). `--keep-logs` (API: `?keep_logs=true`) keeps
  the log volume, e.g. for a retention obligation; delete it later with
  `docker volume rm lmnsquid-logs-<name>`. The keytab in `secrets/` stays (operator-managed).

## Kerberos clock skew (per instance)

The proxy accepts a Kerberos authenticator only if the client's clock is within the
**clock skew** of its own (MIT `krb5.conf` `[libdefaults] clockskew`, default **300 s**).
A client whose clock is further off gets a login popup (407) until it logs off; the container
log shows `gss_accept_sec_context() failed ... Clock skew too great`. The setting applies to
the proxy (the acceptor) only; the KDC keeps its own limit, so a client that is off by more
than that cannot get new tickets anyway — the raised value helps clients whose clock jumped
**ahead after** they got their tickets (e.g. a Windows image that boots with the wrong time zone
and corrects itself minutes later). Verified only for a client clock **ahead** of the proxy
(authenticators in the future, E2E); a client clock **behind** is not helped by it: an MIT client
fails itself ("Ticket not yet valid" in `gss_init_sec_context`, nothing reaches the proxy) and
the KDC refuses its new ticket requests; how Windows (SSPI) behaves there is not verified.

Per instance, in seconds, **300–7200** (default 300 = the old behaviour):

| Where | Name |
|---|---|
| instance definition (`/var/lib/linuxmuster-squid/instances/<name>.yaml`) | `krb5_clockskew_seconds` |
| CLI | `lmnsquid create` / `lmnsquid edit <name>` with `--krb5-clockskew-seconds <n>` |
| API | `krb5_clockskew_seconds` in `POST /v1/instances` and `PATCH /v1/instances/{name}` |
| container env (read by the entrypoint) | `KRB5_CLOCKSKEW_SECONDS` |

Example, 90 minutes on a running instance (replaces its container, health-gated):

```
lmnsquid edit default-school-teachers --krb5-clockskew-seconds 5400
docker exec lmnsquid-default-school-teachers grep clockskew /run/lmnsquid/krb5.conf
#     clockskew = 5400
lmnsquid edit default-school-teachers --krb5-clockskew-seconds 300   # back to the default
```

Or by hand in the definition, then apply it with `lmnsquid reconcile` (or `lmnsquid update
<name>`; `update-all` leaves instances alone that already run the pinned image):

```
# /var/lib/linuxmuster-squid/instances/default-school-teachers.yaml
krb5_clockskew_seconds: 5400
```

The value stays in the definition across `update`, `update-all`, `rollback` and `reconcile`.
A value outside 300–7200 or not a whole number is refused: the API/CLI answer 422 and change
nothing; a hand-edited definition with such a value is skipped by `reconcile`/`update-all`
(`invalid instance record in <name>.yaml` in `journalctl -u linuxmuster-squid`) and the running
container stays as it was; a container started with such a `KRB5_CLOCKSKEW_SECONDS` stops
with `FATAL` before it renders its config. At 300 the container gets no
`KRB5_CLOCKSKEW_SECONDS` at all, so instances that never set it are not replaced by the
upgrade that brings the setting. **It takes effect only with a data-plane image that contains
the new entrypoint:** `DEFAULT_IMAGE` must be pinned to the CI image built after the merge (or
`--image` set to such an image). With an older image the value is accepted and stored but has no
effect (its `krb5.conf` has no `clockskew` line, and its startup line in the container log lacks
`krb5_clockskew=`).

**When:** only as a stopgap while client clocks are known to be off, and back to 300 once they
are fixed — the clocks are the root cause (Windows: `RealTimeIsUniversal`, W32Time against the
DC). **Price:** a captured authenticator (proxy authentication travels in clear HTTP on the
LAN) stays acceptable for the whole window instead of 5 minutes. The replay cache still
refuses the same authenticator twice at the same instance — MIT keeps its entries for the same
clock skew — but it lives in the container's tmpfs: after a container restart, or at another
instance that accepts the same key, a captured token could be replayed within the window
(threat model T17).

## Blocklist (per instance)

Each instance has its own domain list, `/etc/linuxmuster-squid/blocklists/<name>/blocked.domains`
(created empty on `create`), which the container sees read-only at `/etc/squid/lists/blocked.domains`
— the file its `squid.conf` reads for `dstdomain` (HTTP + CONNECT) and `ssl::server_name` (SNI).

```
lmnsquid blocklist default-school-students add example.org      # -> [".example.org"]: the domain and all subdomains
lmnsquid blocklist default-school-students list
lmnsquid blocklist default-school-students remove example.org
lmnsquid blocklist default-school-students reload               # squid re-reads the list: no restart, cache and connections stay
```

- `add`/`remove` write the file (sorted, one `.domain` per line; comments are not
  preserved) and take effect on the next **`reload`** — batch your changes, then reload once.
  A name below a listed domain is already covered: adding it changes nothing, and adding a
  parent removes the names below it (squid 6 refuses to load a list in which a covered name,
  e.g. `.a.example.org` or `example.org`, comes before `.example.org`: `FATAL: Bungled`).
  `reload` runs `lists-sync.sh` and `squid -k reconfigure` inside the container (docker exec, like
  `access-logs` — not available behind the socket proxy with `EXEC: 0`); the auth/group
  helpers restart, the cache stays. API:
  `GET/POST /v1/instances/{name}/blocklist`, `DELETE …/blocklist/{domain}`, `POST …/blocklist/reload`.
- **What the user sees:** HTTP → **403** (Squid error page, also for teachers). HTTPS → a
  **certificate warning**, no block page: squid refuses the CONNECT to the blocked host by
  answering it itself, with `200` and then TLS with the instance's untrusted throwaway
  certificate and its 403 page inside; the target is never contacted. Someone who clicks
  through the warning sees the 403 page, and the proxy sees the path and headers of that
  request (it never sees traffic of an allowed site, that is spliced). A blocked name only in
  the SNI (behind an allowed CONNECT host) is cut during the TLS handshake: connection error.
  ADR-002 (clarification) has the details. In the access log a blocked name shows up as
  `TCP_DENIED/403 … GET http://…`, resp. `TCP_DENIED/200 0 CONNECT <host>:443`, followed by
  `NONE_NONE/403 … GET https://<host>/…` when the client accepted the certificate
  (`NONE_NONE/200 0 CONNECT …` followed by `TCP_TUNNEL/200` is an allowed, spliced connection).
- **Hand-editing / category lists:** the file may be edited directly (one domain per line,
  leading dot = with subdomains; `#` comments; Windows line endings are fine) followed by
  `lmnsquid blocklist <name> reload`.
  Squid does not read the mounted file itself: at every start and reload the image's
  `lists-sync.sh` builds the list it reads (`/run/lmnsquid/lists/`) and leaves out every entry
  a listed parent domain already covers, naming them in `lmnsquid logs <name>`
  (`… entries ignored, already covered by a listed parent domain: …`) and, for a reload, also
  in its answer (`"notices": [...]`); so a hand-edited list
  cannot stop the proxy. `blocklist-refresh.sh` drops those entries itself. (The image pinned
  by 7.3.7 and older reads the mounted file directly: with it such a list makes `reload` fail
  and the next start of the container fail.)
  UT-Capitole category lists: `INSTANCE=<name> BLOCK_CATEGORIES="adult malware phishing"
  bash /usr/share/linuxmuster-squid/scripts/blocklist-refresh.sh` from a host cron **as user
  `lmnsquid`** (fail-closed size floor), then `reload`. The refresh **replaces the whole
  file** — entries added with `lmnsquid blocklist add` are lost, so keep manually curated
  instances out of the refresh or re-add them afterwards. The directory must stay owned by
  `lmnsquid` so the API can keep writing (it replaces the file atomically).
- **Large category lists:** use the category filter instead (next sections, ADR-022): it reads
  millions of entries from one file without squid parsing them. Known limit of this list: `lists-sync.sh` reads the whole list at every start
  and reload (measured in the cold verification of 2026-10-30: 2 million entries ≈ 25 s and ≈ 290 MiB), and squid then parses it
  (≈ 55 s for the same list, twice at a start). With lists that size a start can exceed the
  90 s health gate of `update`/`reconcile` and roll back. Keep category selections moderate
  and check `lmnsquid status <name>` after enabling a large one.
- **Upgraded from 7.3.0?** Containers created before 7.3.1 run without the mount until
  recreated once; the postinst runs `lmnsquid reconcile` for that (see Updates).

## Domains without proxy authentication (per instance)

Each instance can let a list of domains through **without proxy authentication** (ADR-016),
`/etc/linuxmuster-squid/blocklists/<name>/noauth.domains` (created empty with the instance),
seen by the container at `/etc/squid/lists/noauth.domains` — the same mounted directory as the
blocklist. Empty = every request needs a ticket, as before.

```
lmnsquid noauth all-students add sharepoint.com      # -> [".sharepoint.com"]: the domain and all subdomains
lmnsquid noauth all-students list
lmnsquid noauth all-students remove sharepoint.com
lmnsquid noauth all-students reload                  # squid re-reads both lists: no restart
```

> **⚠️ Warning — read before adding anything:**
> - **Exam mode:** exam accounts (and every other device in the school subnets) reach a listed
>   domain without a ticket during an exam, e.g. OneDrive, Teams and Outlook with the
>   Microsoft 365 list below, although the proxy refuses them everything else.
> - **Internetsperre:** does not apply to listed domains (without identity there is no group
>   check); a user removed from the `internet` group still reaches them.
> - **No user in the log:** these requests appear as `-` in the access log.
> - **Only from `--school-subnets`:** from anywhere else a ticket is still required. With the
>   default `0.0.0.0/0` that is everyone who can reach the proxy port, so set the real client
>   subnets (`lmnsquid edit <name> --school-subnets …`) before using the list.

- **Rules:** the blocklist wins (a domain on both lists gets **403**; HTTPS is cut). The
  existing rules stay in front (Safe_ports, CONNECT only to 443, no IP literals on CONNECT); an
  IP-literal URL never matches the list (`dstdomain -n`, no reverse DNS; addresses cannot be
  put on it, see below). HTTPS through the
  list passes only when the TLS **SNI** is on the list too; a different SNI or a ClientHello
  without SNI is **terminated** (no domain fronting into other names; no decryption, ADR-002).
  With a ticket nothing changes (200 / 403 / 407 as before).
- `add`/`remove` write the file (same format and rules as the blocklist, one `.domain` per
  line, `#` comments allowed when hand-edited) and take effect on the next **`reload`**.
  Stricter names than the blocklist: only a domain below a top-level domain, so `add` refuses
  IP addresses in any form (IPv6, and every IPv4 notation `inet_aton` reads: `10.0.0.1`,
  `127.1`, `0x7f000001`, `0x7f.0x1`, `1.2.3.0x4`; refused is any name whose labels are all
  decimal, octal or `0x` numbers) and single labels such as
  `com` (they would open an address or a whole TLD); hand-written lines of that kind are
  ignored by the container and named in `lmnsquid logs <name>` and in the answer of
  `lmnsquid noauth <name> reload` (`"notices"`). The blocklist accepts both on
  purpose: blocking a TLD (`zip`) is a legitimate choice and a wrong entry there only blocks
  more. API:
  `GET/POST /v1/instances/{name}/noauth`, `DELETE …/noauth/{domain}`, `POST …/noauth/reload`.
- **`reload` answers 409** when the instance's data-plane image does not support the list
  (an image from before the list). That is a release matter, not an admin step: a
  linuxmuster-squid release whose pinned image supports the list moves the instances onto it
  when the package is upgraded (`update-all` in the postinst); `lmnsquid update <name>` only
  helps once such a release is installed (then it moves an instance that stayed on its old
  image, e.g. after a rollback). The 409 text says the same. Without that check a reload would report success and
  change nothing.
  `blocklist reload` is not affected. A `noauth.domains` created after the container started
  (an older control plane) is picked up by the next reload.
- **What `lmnsquid rm` removes:** the directory with both lists.
- **Known limits:**
  - Names with two labels pass the name check, including public suffixes such as `co.uk`,
    `com.de` or `github.io` (anyone can publish under them): adding one opens a whole
    registration space without authentication. There is no public-suffix list built in; add
    only the organisation's own domains (`sharepoint.com`, not `com.de`).
  - `noauth list` shows the file as it is: after a hand edit it can contain lines the
    container ignores (an address, a single label, a line with a trailing comment). What squid
    really uses is what `reload` and `lmnsquid logs` do not report as ignored.
  - Control characters in a hand-written entry appear unescaped in `docker logs` (the reload
    answer escapes them), and `/run/lmnsquid/lists-sync.log` (tmpfs) grows by the messages of
    each reload until the container restarts (a few hundred bytes per reload).

### Recommended list: Microsoft 365

Microsoft asks to exempt the **required** Microsoft 365 endpoints from proxy authentication and
inspection and does not support allowing only some of them ("Routing connections through
network infrastructure applying its own authentication such as proxy authentication" is listed
among the configurations "known to cause connectivity issues"; Microsoft 365 network
connectivity principles, learn.microsoft.com, updated 2026-08-31). Source of the entries:
the Microsoft 365 endpoints web service, `https://endpoints.office.com/endpoints/worldwide`
(service areas Common, Exchange, SharePoint, Skype/Teams; version `2026103000`, fetched
2026-10-30): every **required** item of category **Optimize** or **Allow** with TCP ports
80/443 (ids 1, 9, 12, 31, 46, 56, 64). `*.x` and `x` are both one entry `x` here (the list
always covers the domain and its subdomains, which is slightly wider than `*.x`). Names under
an entry already listed are left out (`ccs.` and `device.login.microsoftonline.com` under
`login.microsoftonline.com`, `api.passwordreset.microsoftonline.com` under
`passwordreset.microsoftonline.com`): they are covered anyway, `add` would not store them, and
squid 6 refuses a list in which such a name comes before its parent.

```
for d in outlook.cloud.microsoft outlook.office.com outlook.office365.com protection.outlook.com \
         lync.com teams.cloud.microsoft teams.microsoft.com sharepoint.com \
         officeapps.live.com online.office.com office.live.com \
         auth.microsoft.com msftidentity.com account.activedirectory.windowsazure.com \
         accounts.accesscontrol.windows.net adminwebservice.microsoftonline.com \
         autologon.microsoftazuread-sso.com clientconfig.microsoftonline-p.net \
         companymanager.microsoftonline.com graph.microsoft.com \
         graph.windows.net login-us.microsoftonline.com login.microsoft.com \
         login.microsoftonline-p.com login.microsoftonline.com login.windows.net \
         logincert.microsoftonline.com loginex.microsoftonline.com nexus.microsoftonline-p.com \
         passwordreset.microsoftonline.com protection.office.com security.microsoft.com \
         compliance.microsoft.com defender.microsoft.com purview.microsoft.com; do
  lmnsquid noauth all-students add "$d" >/dev/null
done
lmnsquid noauth all-students list && lmnsquid noauth all-students reload
```

- **Not on the list, on purpose:** mail protocols and SMTP (id 10, required: TCP 25; id 2 is
  not even required: TCP 143, 587, 993, 995 — none of it HTTP proxy traffic) and Teams media
  (id 11: UDP 3478–3481, no URLs;
  a forward proxy cannot carry UDP — allow it at the firewall if Teams calls are needed).
  Endpoints of category **Default** keep going through the proxy with authentication.
- **The list changes** (Microsoft recommends updating it automatically). Compare from time to
  time with `curl -s 'https://endpoints.office.com/version/worldwide?clientrequestid=<uuid>'`
  and the endpoints call above; for a client that still fails, look for `TCP_DENIED/407` lines
  of Microsoft names in `lmnsquid logs <name>` before adding anything: every entry widens what
  is reachable without identity.

## Category filter, SafeSearch, exceptions (per instance)

Per instance (= per school and role) the proxy can block whole categories (youth protection,
malware, scam, VPN/proxies, ads, social networks, AI services, …), choose per category which lists
and how strict, force SafeSearch, let exceptions through and explain why a site is blocked
(ADR-022). Nothing is active after an upgrade: an instance without filter settings behaves as
before.

**The catalog** (one per proxy host): `/var/lib/linuxmuster-squid/catalog/current.sqlite`, built
from free lists whose licences allow automated use: UT1 (Université Toulouse Capitole, **CC BY-SA
4.0**), HaGeZi DNS Blocklists (**GPL-3.0**), ShadowWhisperer (**Unlicense**), StevenBlack
extensions, Sinfonietta, durablenapkin, NoCoin (**MIT**), dibdot (**GPL-3.0**), PeterDaveHello
(**CC BY-SA 4.0**); the package ships no list, the host downloads them.

```
lmnsquid catalog update --wait      # first build (about 2 minutes, ~60 MB download)
lmnsquid catalog categories         # groups, categories, variants (* = recommended), sources
lmnsquid catalog status             # everything as JSON: age, entries, sources, last run
lmnsquid catalog lookup example.org # which categories/sources list a name
systemctl list-timers linuxmuster-squid-catalog.timer   # nightly 01:30 + up to 2 h random delay
journalctl -u linuxmuster-squid-catalog.service         # the nightly runs
```

- **What is downloaded:** the recommended lists of every category outside the expert group, the
  lists any instance on this host uses (a stricter variant, an expert category), the own sources,
  and UT1's archive. Choosing a list the catalog does not hold yet starts an update in the
  background (`missing_sources` in the answer); until it is done that variant blocks with the lists
  that are there.
- The timer runs `lmnsquid-catalog update --if-needed` as `lmnsquid` (MemoryMax 400 MiB, idle
  I/O): it does nothing while no instance uses categories and no catalog exists, and it builds
  nothing when every source answered "unchanged" and neither the selection nor the configuration
  changed (`"unchanged": true` in the result; it still counts for the age check). Downloads are
  conditional (ETag / If-Modified-Since), UT1 rate-limits, so do not run it more often.
- A **package upgrade** starts the same unit once in the background (`systemctl start --no-block
  linuxmuster-squid-catalog.service`), so lists or list changes the new package brings apply
  right away instead of after the next filter change or nightly run. Same `--if-needed` rule;
  only while the timer is enabled (an admin who disabled it gets no download from an upgrade);
  a failed start does not fail the upgrade. Follow it with `journalctl -u
  linuxmuster-squid-catalog.service`.
- **Safety, per source:** a source that cannot be downloaded or read, has fewer entries than its
  `min_entries` or would shrink by more than half is built from its **last good download** (or
  left out if it never had one); every other list is updated as usual. `lmnsquid catalog status`
  (warnings at the end), `GET /v1/catalog` (`problems`) and the WebUI name such sources with the
  reason and since when; after 7 days it is a warning. A youth protection category without any
  list in the catalog refuses requests (fail-closed). Only if no source can be used at all does
  the run fail and the **active catalog stays** (`last_run.state: failed`).
- Sources no instance uses any more leave the catalog at the next run, and their downloads leave
  the cache. The
  previous version stays on disk (`catalog-<time>.sqlite`); rollback by hand:
  `ln -sfn catalog-<older>.sqlite /var/lib/linuxmuster-squid/catalog/current.sqlite`.
- `status`, `lmnsquid status` and the WebUI warn when the catalog is **older than 7 days**.
- Disk: 0.5 GB with the recommended lists, about 0.7 GB with many expert lists (two catalog
  versions of 240–330 MB plus the downloads in `/var/lib/linuxmuster-squid/catalog-cache`).
  Measured build: 96 s / 140 s, under 120 MB of memory.
- **Changes by hand:** `/etc/linuxmuster-squid/catalog.yml` (same keys as the packaged
  `sources.yml` in the venv, `lmnsquid/data/sources.yml`): `sources:` (same id = replace),
  `disable_sources: [id, …]`, `categories:` (labels), `profiles:`.
- **Internal mirror:** `catalog_url: https://…/current.sqlite` in `config.yml` makes the host
  download a finished catalog (checked like a built one) instead of the sources. Whoever serves it
  passes the lists on: include their licences.

**Own lists** (API `/v1/catalog/custom…`, WebUI "Eigene Listen", CLI):

```
lmnsquid catalog own add-category own_lessons --label "Unterrichtsstörer"
lmnsquid catalog own domains own_lessons --add game.example --add other.example   # at once
lmnsquid catalog own add-source own-list --url https://lists.example/x.txt \
    --category own_lessons --license "CC0" --format hosts --min-entries 50
lmnsquid catalog own show
```

An own category's domain list applies on every instance that uses it without a build: at once
for names not asked recently, after up to ~60 s for names squid has cached (the helper's answer
cache, `ttl=60`).
An own source (https only, at most 200 MB, formats one-domain-per-line, hosts, wildcard, adblock,
RPZ) is downloaded and checked like the packaged ones; add only lists whose licence allows the
school's automated use. The own sources live in `/etc/linuxmuster-squid/catalog-custom.yml`, the
own lists in `/var/lib/linuxmuster-squid/catalog/custom/` (back up both).

**Settings of an instance:**

```
lmnsquid filter <name> profile students --dry-run   # what would change
lmnsquid filter <name> profile students             # students | primary | teachers | staff | guests
lmnsquid filter <name> set --add social --remove dating --variant ads=normal --google --youtube strict
lmnsquid filter <name> schedule social --days mo,tu,we,th,fr --from 07:45 --to 13:15
lmnsquid filter <name> unschedule social          # block it all day again
lmnsquid filter <name> show
lmnsquid filter <name> lookup example.org         # why is it (not) blocked: rule, category, entry, source
lmnsquid filter <name> stats --days 30            # filtered requests per day and category
```

- Changes are **applied at once** to a running instance (squid reconfigure, also empties squid's
  answer cache). A stopped instance gets them at its start; an instance on an image without the
  filter stores them (`"applied": false, "reason": "image"`) until `lmnsquid update <name>`.
- **Variants:** where several lists exist, a category offers variants, the recommended one marked;
  stricter ones carry a warning (e.g. ads: Light (recommended), Normal, Pro, Pro++; security: TIF
  small/medium/full; porn: UT1 + HaGeZi (recommended), UT1 only, HaGeZi only, all four sources).
- **Profiles** (never applied automatically): students (youth protection, security, scam,
  VPN/proxies, DoH, search engines without SafeSearch, SafeSearch strict); primary school (plus
  social networks, games, chat, AI, downloads, ads, mixed adult); teachers (security, scam,
  VPN/proxies, DoH); staff (security, scam, DoH, ads Light); guest WLAN (youth protection,
  security, scam, downloads, SafeSearch; VPN allowed). Telemetry is never on by default (it can
  break Office, Windows Update and Defender); streaming stays off (YouTube is used in lessons).
- **Expert categories** (remaining UT1 categories, stricter HaGeZi lists such as most abused TLDs,
  DynDNS, URL shorteners, pop-ups): each with a warning; switch on only on purpose.
- **Schedules** in the zone `filter_timezone` of `config.yml` (default `Europe/Berlin`, daylight
  saving time included; not the proxy host's clock zone, which is often UTC): a category with
  windows blocks only inside them (start inclusive, end exclusive). A changed zone applies to an
  instance at its next filter change. The WebUI setup sets the VM's zone to the school server's.
- **Order of the rules:** exceptions → protected list → own blocklist → categories. The
  **protected list** (never blocked by a *category*: Windows Update, Defender, activation,
  Microsoft 365 core, Google Workspace, YouTube, OCSP/CRL, linuxmuster/edulution/IServ) is
  packaged and extended in `/etc/linuxmuster-squid/protected.domains` (one domain per line; merged
  at the next filter change or catalog update). It does not override the instance's own
  blocklist (an explicit block stays a block).
- **Fail-closed:** while the catalog is missing or broken and a youth protection category is
  active, every request except exceptions and the protected list gets the block page
  "Filterkatalog nicht verfügbar"; `lmnsquid status <name>` shows `filter.problem:
  catalog_missing_fail_closed`. First thing after enabling categories on a new host: `lmnsquid
  catalog update --wait`.
- **What users see:** HTTP → 403 with a German block page naming the reason and the list
  sources; HTTPS → certificate warning (blocked CONNECT) or a cut connection (blocked SNI), as
  for the blocklist (ADR-002). The WebUI's "Warum ist X gesperrt?" answers for HTTPS too.

**Exceptions** (`allowed.domains`, like the blocklist, then `reload`): a listed domain and its
subdomains pass the instance's blocklist and every category.

```
lmnsquid allowlist <name> add wiki.example.org
lmnsquid allowlist <name> reload
```

**SafeSearch** (no decryption): the proxy connects to the SafeSearch address of the service for
its host names (squid `hosts_file`), the certificate stays valid. Google search (all 187 country
domains), YouTube restricted mode strict or moderate, Bing, DuckDuckGo, Ecosia
(`strict-safe-search.ecosia.org`, Ecosia's documented DNS override) and Brave Search
(`forcesafe.search.brave.com`, `search.brave.com` only). The addresses are resolved at every
change and container creation; the last address that worked is kept per instance and host-wide
(`<lists dir>/.safesearch-addresses.json`) and used when a lookup fails; Google, YouTube and
Ecosia fall back to the address the service documents. An engine switched on for which no
address is known at all (first change with DNS down, Bing/DuckDuckGo/Brave) is **blocked**, not
left unfiltered: the block page says "SafeSearch dieser Suchmaschine ist gerade nicht
erzwingbar", the instance shows the problem `safesearch_unresolved` (status, API, WebUI) naming
the engines; the next change or container (re)creation resolves again.
The category `nosafesearch` ("Suchmaschinen ohne SafeSearch", pre-selected when SafeSearch is
switched on) blocks the engines that cannot be forced: HaGeZi's list (SearXNG/Whoogle instances
and similar) plus a packaged supplement, `nosafesearch-extra.domains` (Startpage, Qwant, Mojeek,
MetaGer, Yahoo and AOL search, Ask, Dogpile, Yandex, Kagi). Startpage documents
`safe.startpage.com`, but it answers by host name (404 for `www.startpage.com` through that
address), so a `hosts_file` cannot force it; Qwant documents no mechanism. Limits: clients that
bypass the proxy bypass SafeSearch too (the firewall must block direct 443/853 and QUIC); AI
answers inside the search are not covered; Bing/DuckDuckGo/Ecosia/Brave: certificate verified
(2026-11-24), the filtered content not verified.

**Lists can be wrong.** The categories are third-party lists; a name can sit in a category it
does not belong to (cold check 2026-11-24: UT1 lists `bet365.com` under `malware`, so staff with
"security only" see "Malware und Phishing" for a betting site). `lmnsquid filter <name> lookup
<domain>` (WebUI: "Warum ist eine Seite gesperrt?") names the category, the entry and the source;
an exception (`lmnsquid allowlist <name> add <domain>`, WebUI tab "Ausnahmen") lets the name
through for that instance and wins over every category. Report the error to the list's
maintainer (UT1: the contact on its homepage) so it goes away for everyone.

**API** (bearer as always, schemas in `/v1/schema`): `GET /v1/catalog`, `POST /v1/catalog/update`
(202, 409 while running), `GET /v1/catalog/lookup?domain=`, `GET /v1/catalog/custom`,
`POST /v1/catalog/custom/categories|sources`, `DELETE /v1/catalog/custom/categories|sources/{id}`,
`GET|PUT /v1/catalog/custom/categories/{id}/domains`, `GET|PUT /v1/instances/{name}/filter`
(`categories`, `variants`, `schedules`, `safesearch`), `GET /v1/instances/{name}/filter/lookup?domain=`,
`GET /v1/instances/{name}/filter/stats?days=`, `GET|POST /v1/instances/{name}/allowlist`,
`DELETE …/allowlist/{domain}`, `POST …/allowlist/reload`; `/v1/status` carries a `filter`
summary per instance (active categories, variants, scheduled ones, problem).

## Updates (digest-pinned, health auto-rollback)

```
lmnsquid update default-school-teachers                                        # -> maintained default digest
lmnsquid update default-school-teachers ghcr.io/faircomp/linuxmuster-squid@sha256:<new>   # explicit pin
lmnsquid update-all                              # every instance -> default image (per-instance rollback)
lmnsquid rollback default-school-teachers        # to the last known-good
```
The update pulls the new digest, replaces the container, waits for `healthy` and
**automatically rolls back on failure** — the school stays online. Which digest
belongs in production is decided by a **merged PR** (never auto-merge; raised by hand while
Renovate is disabled).

On a **`.deb` upgrade** the postinst runs `update-all` automatically (best-effort) when the
service runs after the upgrade: all instances are lifted onto that package's pinned default
image, each with its own health-check auto-rollback; instances already on the default are
skipped, and the apt transaction never fails over this. A service the admin switched off is not
started for it ([Keeping the service off](#keeping-the-service-off)). Run `lmnsquid update-all`
yourself any time to do the same on demand.

**Upgrade from 7.3.0 (or older) to 7.3.1:** instances created before 7.3.1 have no blocklist
mount, and `update-all` skips them when the default image did not move. The postinst therefore
runs `lmnsquid reconcile` once when the previous version is `< 7.3.1`: it replaces exactly the
containers whose definition differs from what they were created from (see below), a few
seconds per instance. Check with
`docker inspect -f '{{range .Mounts}}{{.Destination}} {{end}}' lmnsquid-<name>` (must list
`/etc/squid/lists`); if the postinst could not reach the API, run `lmnsquid reconcile` yourself.
Both postinst steps log their output to the journal (`journalctl -t linuxmuster-squid`) and
print a `WARNING:` in the apt output when an instance was rolled back or not brought up — the
apt transaction itself never fails over them.

**How a container is replaced** (create, edit, update, rollback, reconcile): the new container
is created first, the old one is stopped and parked, the new one is started and must become
**healthy**; only then is the old one removed. If the new one exits or stays unhealthy, it is
removed, the old one is restarted, and the operation reports the error (HTTP 500 for a single
instance; `reconcile` lists the name under `failed` and the CLI exits 1 while the other
instances are still reconciled). A container that already matches its definition (label
`lmnsquid.spec`) is left running — so `lmnsquid reconcile` is safe to run at any time and an
`edit` that changes nothing causes no restart. Use `lmnsquid restart <name>` for a plain restart.

## Keeping the service off

From 7.3.7 on the package handles its service by Debian's rules (`deb-systemd-helper` and
`deb-systemd-invoke`, as packages built with dh_installsystemd do): a new installation enables
and starts `linuxmuster-squid`; after that, upgrades keep what the admin decided.

- **Switch it off and keep it off:** `systemctl disable --now linuxmuster-squid`. Upgrades,
  reinstalls and `dpkg-reconfigure` leave it disabled and stopped, do not update the instances
  and print one line in the apt output: `linuxmuster-squid: the service is disabled and not
  running, instances not updated; run 'lmnsquid update-all' after starting it`.
  `systemctl stop` alone is not enough: the next upgrade starts an enabled service again.
- **The proxies are separate:** the Squid containers are Docker containers
  (`unless-stopped`) and keep running without the control plane. If they must be off too, stop
  them first with `lmnsquid stop <name>` (it needs the running service).
- **Switch it on again:** `systemctl enable --now linuxmuster-squid`, then `lmnsquid update-all`
  for the instance updates the upgrades skipped.
- **Disabled but still running** (`systemctl disable` without `--now`): an upgrade restarts it
  with the new code and updates the instances; it stays disabled.
- **Masked** (`systemctl mask`): the package leaves it alone.
- **Remove and reinstall:** `apt remove` only stops the service and keeps the decision; a
  reinstall brings it back as it was. `apt purge` forgets it: the next installation is a new one,
  enabled and started. A reinstall after removing 7.3.6 or older is a new installation as well
  (those versions disabled the service on remove).
- **The first upgrade to 7.3.7** takes over the state the service is in at that moment, once:
  7.3.6 and older kept no record of it. Enabled stays enabled, disabled or masked stays so.
  One exception: if this first upgrade runs without a running systemd (an image build, a
  chroot), a service without an enable link is treated like a new installation and enabled,
  because 7.3.6 and older never enabled it offline. Upgrades with systemd running, and every
  later upgrade, keep a service the admin disabled off.
- **Downgrade to 7.3.6 or older:** that version enables and starts the service again.
- **Without a running systemd** (an image build, a chroot) a new installation only enables the
  service; it starts with the next boot.

## From the linuxmuster WebUI (optional)

With `linuxmuster-squid-webui` on the school server (install.md, 9a) the page *Squid proxy*
offers what the CLI offers, per connected proxy server: instances with their state, create /
edit / delete (with "keep the access logs"), start / stop / restart, update / rollback,
update-all, reconcile, logs and access log, blocklist and noauth list with *Reload (apply)*,
and the version. Global administrators only. A switch at the top shows the page **by proxy
server** (one panel per server) or **by school** (one panel per school with its instances from
every server, plus a compact list of the servers with their own actions); the browser remembers
the choice. The warnings of the noauth list (exam mode,
Internetsperre, no user in the log, client subnets) are shown above the list. A server that
does not answer shows "not reachable" in its own panel; the others load normally. Error
messages name the cause: not reachable, timeout, certificate does not match the pinned
fingerprint (nothing was sent), token refused, or the control plane's own answer (404, 409,
422 per form field, 5xx).

## From edulution (optional, ADR-024)

`linuxmuster-squid-edulution` on the **edulution host** (2.3.117 or newer) offers the same as
the WebUI plugin in two edulution apps: **Squid-Proxy** (global administrators) and
**Internetnutzung** (teachers, school and global administrators, scope from the AD). It keeps
its own connections to the proxies and needs nothing new on the school server.

**Install** (as root on the edulution host):

```bash
docker load -i linuxmuster-squid-edulution-image_<version>.tar.gz   # same release as the .deb
apt install ./linuxmuster-squid-edulution_<version>_all.deb   # postinst runs `up`
linuxmuster-squid-edulution register --user global-admin   # the two app tiles (asks the password)
linuxmuster-squid-edulution doctor --user global-admin     # everything OK?
```

`up` writes `/srv/docker/edulution-plugin-lmn-squid/` (compose file, `.env`), starts the
container on `edulution-ui_default` without a published port and then writes the Traefik route
`<edulution>/data/traefik/config/plugin-lmn-squid.yml`. Options: `--edulution-dir` (default
`/srv/docker/edulution-ui`), `--host-ip` (this host's address as the proxies see it; default the
source address of the default route), `--image` (pins a tag; without it the tag follows the
package version). The settings live in `/etc/linuxmuster-squid-edulution/plugin.conf`.

**First steps in the app Squid-Proxy** (global administrator):
1. *Schulserver und Verzeichnis*: the DC's address, `ldaps://<DC>`, base DN, a read-only bind
   account (edulution's own `CN=edulutionui-binduser,OU=Management,OU=GLOBAL,…` or
   `global-binduser`; password from `/etc/linuxmuster/.secret/<name>` on the DC), fetch the
   LDAPS certificate, compare its fingerprint on the DC (`openssl x509 -noout -fingerprint
   -sha256 -in /etc/linuxmuster/ssl/server.cert.pem`, the `tls certfile` of smb.conf), confirm,
   save, *Test*.
2. Connect the proxies: *Connect an existing host* with the same token as the WebUI's connection
   (`api_token` in `/etc/linuxmuster-squid/config.yml` on the proxy; one token per control
   plane, ADR-018) and the certificate fingerprint; add this host to the proxy's TLS allowlist
   first: `lmnsquid tls enable --bind-host <proxy IP> --allow <DC IP> --allow <edulution IP>`,
   `systemctl restart linuxmuster-squid`. Or set up a new VM with the assistant, which allows
   both hosts.
3. Actions that need the DC (precheck of a new VM, keytab, disabling a service account) ask for
   an SSH login of the DC each time and for the confirmation of the DC's host key
   (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the DC). Nothing is stored.

**Updates.** A new package version: load its image, then `apt install` (postinst runs `up`,
which moves the container to the new image; without the image loaded nothing changes and the
postinst says so). An **edulution update** (`get.edulution.io/update`; read, not yet run in the lab, ADR-024)
replaces edulution's compose file and `edulution.env` (with backups) and runs `pull` and `up -d`
without `down`. A recreation of edulution's stack (`up -d --force-recreate`, tested in the lab)
leaves the plugin's container, compose project, volume, route file and tiles intact; whether the
installer image of the update leaves `data/traefik/config/plugin-lmn-squid.yml` alone is not yet
tested (it is inside the directory the update mounts). Afterwards run
`linuxmuster-squid-edulution doctor --user <global admin>` (if edu-api is missing, the update's
`docker compose up -d` gave up waiting for Keycloak: run it again in the edulution directory); it
warns when the edulution version
is not in `/usr/share/linuxmuster-squid-edulution/tested-versions`. `doctor` also names the version of
`@edulution-io/ui-kit` the pages are built with (2.3.117) and says when edulution runs another
one (the pages may then look slightly different until the plugin is updated). Both come from
`tested-versions` (`TESTED`, `UIKIT`) and are reported as `[WARN]`; `doctor` exits 1 for a
problem, 2 when there are only warnings, 0 when everything matches.

**Remove.** `linuxmuster-squid-edulution unregister --user <global admin>` (the tiles need a
login), then `apt remove linuxmuster-squid-edulution` (container and route gone, data kept) or
`apt purge` (also the volume with the connections and settings, the plugin's images, the
compose project and `/etc/linuxmuster-squid-edulution`). Forgot `unregister`? After a remove the
command is still there until purge:
`/var/lib/linuxmuster-squid-edulution/linuxmuster-squid-edulution unregister --user <global admin>`.
`register`/`unregister`/`doctor` talk to Traefik on this host (loopback, certificate not
checked); with `--url https://<host>` the certificate is verified (`--cafile`, or `--insecure`
only for tests). The proxies keep running; remove the edulution host from
their TLS allowlist if it should not come back.

**When the directory cannot be read** (the DC's certificate was renewed, the bind password
changed, the DC is down): the page *Squid-Proxy* shows a red hint and opens *Schulserver und
Verzeichnis*; only these settings work then (ADR-024 amendment, for members of
`role-globaladministrator`). Fetch the LDAPS certificate again and compare its fingerprint on the
DC, enter the password again (`/etc/linuxmuster/.secret/<account>` on the DC), save, *Verbindung
testen*, reload the page. *Internetnutzung* stays closed meanwhile. Last resort, as root on the
edulution host: `docker exec -it edulution-plugin-lmn-squid sh` and edit
`/var/lib/lmn-squid-edu/settings.json` (or purge and set up again).

**Logs:** `docker logs edulution-plugin-lmn-squid` (requests without query strings or bodies,
management actions with user and target, every request of the activity view with user, role
and scope; never a token or password). The proxies keep their own audit of every activity read.

## Observing

```
systemctl status linuxmuster-squid ; journalctl -u linuxmuster-squid
docker ps --filter name=lmnsquid-                # running proxy containers
lmnsquid status <name>                            # exists/running/health/image
lmnsquid logs <name> --tail 100 --grep teacher1   # live: access + Squid, optionally filtered
lmnsquid logs <name> --since 1783000000            # from Unix epoch second
lmnsquid access-logs <name> --grep blocked.example --since 1782900000  # HISTORY (days/months)
```
API mutations go to the audit log (`logger "lmnsquid.audit"`); changes made through the WebUI
plugin are logged on the school server too (`lmn_squid.audit`, in the WebUI's log, with the
WebUI user). If the Docker daemon
is gone, the API responds with **503** (not a raw 500).

### Alerting & auth health (without a monitoring stack)

- **Report instance down/unhealthy:** hook existing signals into your school infra, e.g.
  `docker events --filter event=health_status --filter event=die` into a script that sends a
  mail/Matrix message on `unhealthy`/`die` (no Prometheus needed).
- **Detect keytab expiry early** (otherwise the whole school goes offline when the service
  account rotates its password): `klist -kt <keytab>` shows KVNO/enctypes; a cron alerts on a
  spike of `Negotiate … BH` / 407-after-ticket in the access log
  (`lmnsquid access-logs <name> --grep BH`). After rotation: re-export the keytab, `restart`
  the instance. See [`keytab-and-dns.md`](keytab-and-dns.md) (KVNO/SPN pitfalls).

## Logs, rotation & retention

**Where they are on disk** (`<name>` = instance name, e.g. `default-school-teachers`; the
container is `lmnsquid-<name>`):

- **Control-plane service:** systemd journal only — `journalctl -u linuxmuster-squid` (no log
  file on disk). API mutations additionally go to the audit log (`logger` tag `lmnsquid.audit`
  → syslog/journal).
- **Squid access log:** container `/var/log/squid/access.log`; on the host in the per-instance
  volume `lmnsquid-logs-<name>` → `/var/lib/docker/volumes/lmnsquid-logs-<name>/_data/`
  (default local driver), with rotated `access.log.<n>.gz` alongside.
- **Squid cache log:** container `/var/log/squid/cache.log`, same volume (rotated weekly, keep 4).
- **Cache spool** (not a log, same scheme): volume `lmnsquid-cache-<name>` → `/var/spool/squid`
  — disposable.

The control-plane install tree itself (`/opt`, `/etc`, `/var/lib/linuxmuster-squid`) holds **no**
logs; all request/cache logs live in the Docker volumes above.

- **Two log paths:** (1) the Squid **access log** is mirrored to container stdout by a tailer
  → `docker/lmnsquid logs` (live view, capped docker-json log); (2) the **durable, searchable
  history** lives gzip-rotated in the **persistent log volume** `lmnsquid-logs-<name>`
  (`/var/log/squid`), surviving restarts/updates.
- **Rotation:** `logrotate` in the container (checked hourly, state in the volume,
  `/var/log/squid/.logrotate.state`) rotates the access log daily (first run on a new calendar
  day, container time = UTC) with `copytruncate` (the content moves to `access.log.1`, the log
  is emptied and squid writes on), gzips it a day later (`access.log.2.gz` …) and keeps
  `--log-retention-days` rotations (default **30**, configurable up to 3650) → that *is* the
  retention/deletion period. `cache.log` is rotated weekly, 4 kept. It rotates as the log's
  owner `proxy` (`su proxy proxy`): the container has no `CAP_FOWNER`, and as root logrotate
  could not set the mode/ACL of the copy (images up to 7.3.9, see below). A failed run writes
  **one** line to the container log: `linuxmuster-squid: logrotate failed (<n> error(s)),
  first: <first error>` (`docker logs lmnsquid-<name> 2>&1 | grep logrotate`). Known limit of
  `copytruncate`: lines squid writes between the copy and the truncation are lost. The window
  grows with the size of the log: for a day's log it is short, but the first rotation of a
  large backlog (GB, see below) can lose a few lines.
- **Check the rotation:** `docker exec lmnsquid-<name> ls -la /var/log/squid` — a few days
  after the start there are `access.log.1` and `access.log.<n>.gz`, all `proxy proxy` with mode
  `-rw-r-----` like `access.log`, none of them empty, `access.log` itself not older than a day;
  `docker exec lmnsquid-<name> cat /var/log/squid/.logrotate.state` shows the last run.
- **After upgrading from an image up to 7.3.9 (broken rotation):** those images never rotated
  in the hardened container: `access.log` grew without limit, and every night left an empty
  `access.log.1` / `access.log.1.gz` / `*.backup` with mode `-rw-------`; the retention did not
  apply. The fixed image deletes these **empty** files when the container starts (only empty
  files with logrotate's names; it logs `removed <n> empty file(s) left by failed log
  rotations`), nothing with content. The backlog is then rotated like any other day: at the
  first hourly run on the next calendar day (at once, if the last attempt was on an earlier
  day) all of it moves to `access.log.1`, one day later to `access.log.2.gz`, and it is deleted
  when it would become rotation `--log-retention-days` + 1, i.e. `--log-retention-days` days
  after it became `access.log.1`: about `--log-retention-days` + 1 to 2 days after the upgrade. **Disk:** the copy needs free space of the
  size of `access.log` for a moment, the compression a day later the size of the `.gz` on top. **Data
  protection (T13):** the backlog's oldest lines (back to when the rotation stopped working)
  are kept until then, longer than the retention promises. To keep the deletion period
  strict, trim them once the backlog has been rotated, while it is `access.log.1` (replace 30
  with the instance's retention):

  ```bash
  docker exec lmnsquid-<name> sh -c 'cd /var/log/squid && c=$(( $(date +%s) - 30*86400 )) &&
    awk -v c="$c" "\$1+0 >= c" access.log.1 > trim && chmod 640 trim &&
    chown proxy:proxy trim && mv trim access.log.1'
  ```

  or, if it is already `access.log.2.gz`:

  ```bash
  docker exec lmnsquid-<name> sh -c 'cd /var/log/squid && c=$(( $(date +%s) - 30*86400 )) &&
    zcat access.log.2.gz | awk -v c="$c" "\$1+0 >= c" | gzip > trim && chmod 640 trim &&
    chown proxy:proxy trim && mv trim access.log.2.gz'
  ```

  Both keep every line whose timestamp (first field) is within the retention.
- **Query history:** `GET /v1/instances/{name}/logs/access?since=&until=&grep=` or
  `lmnsquid access-logs …` searches all rotated `.gz` daily files.
- **Disk space:** roughly `retention-days × ~2 MB packed × instances` — at 90 days
  ≈ 180 MB/instance. Keep an eye on it.
- **For centralized long-term analysis** instead hook the Docker `syslog` log driver into your
  existing syslog/SIEM — the control plane is **not** a log database.

## Activity log (per instance, off by default)

Who visited which domain, per minute (ADR-023): per user, domain and minute the number of
requests, the bytes, the blocked requests and the filter category of a blocked one. No URLs (also
not for HTTP), no client addresses. Users come from the Kerberos ticket (realm removed); requests
without a user (no ticket, domains without authentication) are not recorded.

**Switch on** (restarts the instance once, health-gated):

```bash
lmnsquid activity enable default-school-students --ack-by "Name of who confirmed" --retention-days 7
lmnsquid activity status                 # settings, stored days and size, files waiting
lmnsquid activity retention default-school-students 14
lmnsquid activity disable default-school-students [--delete-data]
lmnsquid activity delete-data default-school-students
```

or in the WebUI, page *Squid proxy* (Software), section *Internet use: settings*, or the tab
*Internet use* of an instance (global administrators). A switch-on that fails (the container does
not come up, the spool cannot be made) changes nothing and says why; switching on again applies
a definition the running container lacks. Switching
on needs the confirmation of the privacy notice (below); who confirmed it and when is stored in
the instance definition (`activity_ack_by`, `activity_ack_at`, in its git change log). Needs a
data-plane image built from 7.3.11 or later (`image_capable` in `GET /v1/instances/<name>/activity`).

**Where the data are:** squid sends each line over UDP to a receiver in the container, which
writes finished files into `/var/spool/linuxmuster-squid/activity/<name>/` (at the latest every
30 s; the directory is 1733, the files 0644, behind `/var/spool/linuxmuster-squid` 0750
lmnsquid; no set-group-id bit, which the service's `RestrictSUIDSGID=yes` refuses);
`linuxmuster-squid-activity.timer` runs `lmnsquid-activity collect` every 30 s as `lmnsquid`,
which sums them into `/var/lib/linuxmuster-squid/activity/<name>/<YYYY-MM-DD>.sqlite` (local day
of `filter_timezone`) and deletes them. Data appear in queries about 30–70 s after the request.
`journalctl -u linuxmuster-squid-activity` shows only runs with work (files, lines, used, without
user, side lines, broken, too old) and errors; idle runs leave nothing, also not systemd's
"Starting/Finished" lines (`LogLevelMax=notice`). An HTTPS visit is one request: squid's
`NONE_NONE` side line (the SNI peek, the error page of a refused CONNECT) goes with its CONNECT
line. If the collector stops, the receiver keeps at most 1 GiB per instance waiting and then
drops new lines (logged in the container log). The spool of an instance whose log is off is
removed once empty.

**Retention:** 1–365 days per instance (default 7; 1 = today only). Whole day files are deleted
by the collector; a query never reads a file older than the retention, even before it is
deleted. Switching off keeps the data until they expire, unless deleted at once. `lmnsquid rm`
deletes the instance's activity data (also with `--keep-logs`); `apt-get purge` deletes all.

**Queries** (API, CLI, WebUI), always with a time range: users active in the range
(`lmnsquid activity users --range today|hour|7d|30d [--user …]`), one user's day with active
minutes and domains (`day <user> [--date YYYY-MM-DD]`), one user's timeline per hour or per minute
(`timeline <user> [--minute [--domain d]]`), top domains (`domains`), blocked attempts per domain
(`blocked`), who was on a domain or a subdomain of it (`search <domain>`), CSV per minute
(`export`, at most 31 days). Domains carry the catalog's categories (also when allowed) and a
background flag (ads, trackers, telemetry). "School hours" of the view: `activity_lesson_hours`
in config.yml (default `07:45-16:00`, local time of `filter_timezone`). Limits: 366 days
per query (minute timeline 2 days), 10 000 users per request, 1 million export rows, 20 s per
query ("query too large": choose a shorter range or fewer users).

**Audit log:** every query and every settings change is written to
`/var/lib/linuxmuster-squid/activity/_audit/<day>.jsonl` before anything is read: time, person
(the WebUI user, or `cli:<user>`), role, what for (class, project, user), time range, instances,
the users (up to 200 names), the domain of a search. A query whose audit line cannot be written is
refused. Kept `activity_audit_retention_days` days (config.yml, default 365, 1–3650).
`lmnsquid activity audit [--days 30] [--actor …]`; in the WebUI page *Squid proxy*, section
*Access log of the internet use* (global administrators only). The WebUI writes its own line for
every request of the view, also for refused ones and for those that needed no proxy (an empty
scope), to the school server's system log: `journalctl -t lmn-squid-activity` (facility
authpriv).

**The view in the WebUI:** *Internetnutzung* under *Klassenzimmer* (teachers, school and global
administrators). Start: find a student, or a tile per class or project; a class lists its
students (last seen, requests, blocked attempts), with the blocked attempts, the most used
domains and "who was on …" of the class on request; a student's page shows one day (date
navigation down to the oldest stored day; whole day, school hours, this hour) as sessions with
blocked minutes, the domains with their active minutes and category, a domain's minutes, and a
heat map of 7 days. Live updates (class 60 s, student 30 s as a delta) pause while the tab is
hidden and end after 15 minutes.

**Who sees what in the WebUI** (decided on the school server from the AD on every request, never
in the browser): global administrators everything (one school at a time); school administrators
every user of their school (teachers of a class only with "Lehrkräfte anzeigen"); teachers only
users with the role student of their own school who are in a class the teacher is a member or
admin of; no projects, also not when the teacher is in one (a project's page answers like any
group outside the scope, a student reached only through a project is outside it); never other
teachers; students and
every other role nothing. Export only for school and global administrators; it is refused as a
whole when a proxy cannot deliver its part. Only the proxies whose instances belong to the school
are asked, all at once with a deadline of 5 s; one that does not answer in time, refuses or
reports a limit is named with the reason. With several proxy servers the domain counts per user
are added up per server. The WebUI caches the scope (10 s) and the proxies' instance lists (60 s),
never activity data: every read is audited on the proxy.

**Load (measured locally, `scripts/tests/activity_load.py`):** 1000 students, 8 school hours a day, about
2.5 million requests per day (5 days a week in practice; measured with 7 days in a row),
Xeon E5-2609 v3 1.9 GHz, one core, SSD, 2026-11-25:

| What | Measured |
|---|---|
| collector, one 30-second file (≈ 2 600 lines, what the timer sees at peak) | 0.05 s (+ ≈ 0.3 s Python start) |
| collector, a whole day as a backlog (960 files, 2.5 million lines) | 66 s, RSS 44 MiB (69 s since HTTPS side lines are paired, 2026-11-25) |
| collector, one spool file of 16 / 24 / 100 MiB (240 000 / 350 000 / 1.46 million lines) | peak RSS 63 / 64 / 68 MiB (streamed in chunks of 20 000 lines; before: 285 / 409 MiB) |
| collector, one spool file of 200 MiB (2.9 million lines) under the unit's `MemoryMax=256M`, no swap | collected, no OOM kill (`scripts/tests/activity_memory.sh`) |
| day file | 28.7 MiB (957 000 minute rows, 91 500 user-domain rows, 17 600 domains) |
| overview of a class (30 students), today / 90 minutes / 7 days | 0.007 / 0.013 / 0.055 s |
| one student: 7 days per hour (heat map) / one hour per minute / one day per minute | 0.006 / 0.001 / 0.005 s |
| top domains of a class, today / 90 minutes | 0.016 / 0.024 s |
| who of a class was on a domain, 7 days | 0.067 s |
| all 1000 users today / 7 days (with distinct domains; 7 days without them 0.06 s) | 0.21 / 1.49 s |
| top domains of everyone today / who of everyone was on a domain today | 0.35 / 0.012 s |
| CSV of a class for a day (28 500 rows) | 0.28 s |
| **student page:** one day / school hours / live delta (answer 24.5 KiB) | 0.004 / 0.004 / 0.004 s |
| **student page:** one domain's minutes of a day | 0.002 s |
| **class list** without domain counts (30 students, today) | 0.002 s |
| blocked attempts of a class today / "who was on" in 90 minutes (one statement) | 0.007 / 0.012 s |
| through the API incl. the audit line: class list / day / heat map 7 days / blocked | 0.012 / 0.014 / 0.015 / 0.017 s |

The WebUI adds its TLS round trip per proxy and the AD scope (cached; a school of 1000 users,
40 classes, 20 projects: `/scope` < 50 ms warm, < 20 KB, `webui/tests/test_activity_views.py`);
the lab measures the end-to-end times.

**Disk:** about 29 MiB per school day per 1000 active students at this rate, i.e. with 190
school days a year about 5.5 GiB per 1000 students at 365 days' retention (10.5 GiB if every
day of the year were a school day), 0.2 GiB at the default 7 days. Scale linearly with users and
requests; plan the space of `/var/lib/linuxmuster-squid` accordingly.

**Quarantine:** a spool file the collector could not take three times (an error, or a run that
ended with it) is moved to `/var/spool/linuxmuster-squid/activity/.quarantine/<instance>/` (beside the spools, a rename on the same filesystem) and named
in the journal (`journalctl -u linuxmuster-squid-activity`); the other files and instances go on.
The WebUI shows "Spool-Datei(en) in Quarantäne" on the instance. Its requests are missing in the
view: move the file back into the instance's spool to try again (after fixing the cause), or
delete it. Removing the instance's data (switching off with deletion) removes the quarantine.

### The bridge of the view on the school server

The page *Internetnutzung* reaches the proxies through a local service of the plugin package
(ADR-023 addendum 2): `linuxmuster-squid-webui-activity.socket` listens on
`/run/linuxmuster-squid-webui/activity.sock` and starts `linuxmuster-squid-webui-activity.service`
(root) on the first request. It reads the connection list with the tokens and the AD; the WebUI's
workers (teachers run with their own UID) only talk to the socket. The package enables and starts
the socket; an upgrade restarts the service.

```bash
systemctl status linuxmuster-squid-webui-activity.socket linuxmuster-squid-webui-activity.service
journalctl -u linuxmuster-squid-webui-activity.service    # one line per request: uid, identity, path, status
journalctl -t lmn-squid-activity                          # the audit lines of the view (who looked at whom)
```

The page says "Der Dienst der Internetnutzung auf dem Schulserver antwortet nicht" when the
socket is stopped, "Interner Fehler des Dienstes der Internetnutzung" or "Das Benutzerverzeichnis
(AD) konnte nicht gelesen werden" with the reason in `journalctl -u
linuxmuster-squid-webui-activity` (e.g. samba's `net conf list` failing when linuxmusterTools is
imported); when the service fails: `systemctl restart linuxmuster-squid-webui-activity.socket`.
"Zu viele Anfragen" = more than 60 requests of one person in 10 s (the page's live updates stay far
below). Overhead of the bridge on top of the proxies: about 1 ms per request (local measurement,
`/scope` from a fixed directory, median 0.95 ms). The bridge process runs from the first request until
the service is stopped. It reads the connection list on every request and the WebUI's
config.yml on every AD read: a new connection, a rotated token or a changed LDAP setting needs no
restart. Its cache of the proxies' overviews lasts 60 s, a change in the management page drops
it.

**Removing or going back to an older build:** removing the package stops the socket and the
service and drops their enable state. Replacing it by a build without the bridge (an older build
of the same version) is cleaned up by a short job after dpkg has finished
(`linuxmuster-squid-webui-bridge-check-*`). A build of 2026-11-25 up to e77bf1e did not do that;
after going back from one of those, clean up by hand:

```bash
systemctl stop linuxmuster-squid-webui-activity.socket linuxmuster-squid-webui-activity.service
rm -f /etc/systemd/system/sockets.target.wants/linuxmuster-squid-webui-activity.socket \
      /var/lib/systemd/deb-systemd-helper-enabled/sockets.target.wants/linuxmuster-squid-webui-activity.socket \
      /var/lib/systemd/deb-systemd-helper-enabled/linuxmuster-squid-webui-activity.socket.dsh-also
systemctl daemon-reload
```

### ⚠️ Data protection (GDPR)

Access logs show **who visited/was blocked from which site** = personal data
(student browsing behavior). Therefore:
- **Keep retention tight** and document it (purpose limitation, deletion period = `log_retention_days`).
- **Access logging can be disabled per instance:** `access_log_enabled: false` → Squid logs
  no requests (the group ACL/filtering still applies unchanged).
- Keep access to the logs (API token) tight; queries go to the audit log.
- **Filter statistics** (`filter.log` in the same volume, ADR-022) hold only the day and the
  category of a filtered request, no user, no address; same retention as the access log, also
  written when the access log is off (nothing in it identifies a person).
- **`lmnsquid rm` deletes the log volume** with the instance (the deletion path); pass
  `--keep-logs` only when a retention obligation requires it.
- **Activity log (ADR-023)** is off by default. Before switching it on for an instance, clarify
  (this is no legal advice, but these points are required in practice): the **legal basis**
  (school law of the state, the school's terms of use for the network, consent where required,
  for employees a service agreement); **inform the people concerned** (students, parents,
  staff) about purpose, content, retention and who can see it; for **employees involve the staff
  council** (Personalrat), monitoring of staff is subject to co-determination; record it in the
  **record of processing activities** and check whether a **data protection impact assessment**
  is needed. Keep the retention as short as the purpose allows. Who confirmed this and when is
  stored when switching on. Teachers see only their own students; every access is in the audit
  log, which only global administrators can read.

## Backup

- `/etc/linuxmuster-squid/config.yml` (API token!), `/etc/linuxmuster-squid/secrets/` (keytabs),
  `/etc/linuxmuster-squid/blocklists/` (per-instance blocklists and noauth lists),
- `instances_dir` (`/var/lib/linuxmuster-squid/instances/*.yaml` — git-versioned = change log;
  the postinst creates and configures the repo as its owner `lmnsquid`, with git's background
  maintenance off; every create/edit/update/rm is one commit:
  `git -C /var/lib/linuxmuster-squid/instances log --oneline` works as root, the postinst
  registers the directory as `safe.directory`; run *writing* git commands as the owner
  (`sudo -u lmnsquid git -C /var/lib/linuxmuster-squid/instances …`): what root writes there
  belongs to root, and the service's commits can fail on it until the next package configure
  hands it back). A git step of the package configure that fails (a damaged repository, a full
  disk) does not fail the install or upgrade: apt shows `WARNING: linuxmuster-squid: change log
  step '<step>' failed (exit <n>) in /var/lib/linuxmuster-squid/instances; …`, the service is
  handled as usual, and only the change log misses that configure's commit; repair the
  repository as `lmnsquid` and run `dpkg-reconfigure linuxmuster-squid`,
- Log **volumes** (`lmnsquid-logs-<name>`) only if the access history is subject to retention
  requirements — the cache volume (`lmnsquid-cache-<name>`) is **disposable**.

## Restore / disaster recovery

Fresh host → running instances:
```
apt install ./linuxmuster-squid_<version>_amd64.deb        # service comes up
# keep the API token: restore config.yml OR accept the new token
cp -a <backup>/secrets/*        /etc/linuxmuster-squid/secrets/      # keytabs
cp -a <backup>/blocklists/*     /etc/linuxmuster-squid/blocklists/   # per-instance blocklists (optional; empty ones are recreated)
cp -a <backup>/instances/*.yaml /var/lib/linuxmuster-squid/instances/
chown -R lmnsquid:lmnsquid /etc/linuxmuster-squid /var/lib/linuxmuster-squid/instances
lmnsquid reconcile      # reads the desired state + pulls the pinned digests -> containers run
```
- **`lmnsquid reconcile`** (`POST /v1/reconcile`) re-applies **all** stored instances
  — also to fix drift after an incident. Containers that already match are left alone, a
  missing one is created, a differing one replaced (old one kept until the new one is
  healthy); one failing instance does not stop the rest (`failed` list, CLI exit 1).
- **Reboot** doesn't need this: `restart_policy: unless-stopped` brings running containers back.
- **Downgrade the tool:** install an older `.deb` → the postinst restarts the service
  (loads the old code); 7.3.6 and older also enable it again. **Cache volume broken**
  (container stays unhealthy after a power outage):
  `docker rm -f <container>` + `docker volume rm lmnsquid-cache-<name>` → `lmnsquid reconcile`.

## Security posture (brief)

- API on `127.0.0.1` only, Bearer token (constant-time comparison); Docker socket access
  is **root-equivalent** → do not expose beyond localhost, socket proxy recommended.
- Proxy ports bind **all interfaces** (`container_bind_ip=0.0.0.0`) by default so LAN clients
  can reach them — access is gated by **Kerberos + the group ACL** (an unauthenticated request
  gets 407). Narrow `container_bind_ip` to a specific IP if the host has an untrusted interface.
- Data-plane container: non-root (`proxy`), **read-only rootfs**, `cap_drop: ALL`,
  `no-new-privileges`, keytab as ro secret. No HTTPS MITM (only SNI splice/CONNECT).
- systemd service hardened (`ProtectSystem=strict`, `NoNewPrivileges`, …).

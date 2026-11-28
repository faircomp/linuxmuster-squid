<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Decisions (ADRs) — linuxmuster-squid

Short Architecture Decision Records. New decision = new entry; if a decision is
revised, set the old entry to `Superseded by ADR-XXX` instead of deleting it.
Status: `Accepted` (confirmed) · `Assumed` (default, still to be confirmed) ·
`Proposed` · `Superseded`.

---

### ADR-000 — License & SPDX
**Status:** Accepted (confirmed 2026-07-04). **Decision:** `GPL-3.0-or-later`, © Kevin Stenzel; every
file carries a REUSE/SPDX header. The project is REUSE 3.3-compliant (`reuse lint` green, 77/77,
gated in CI); license texts live in `LICENSES/`, non-comment files use `.license` sidecars.
**Why:** consistent with the author's rest of the stack and the GPL ecosystem of linuxmuster.net.
**Org/brand:** `faircomp` — canonical repository `github.com/faircomp/linuxmuster-squid`.

### ADR-001 — Explicit forward proxy, no transparent/intercept
**Status:** Accepted (verified). **Decision:** Exclusively explicit
forward proxy. **Why:** In intercept mode Squid cannot do proxy auth (HTTP 407);
Negotiate/NTLM state is tied to the TCP connection. User/group policy strictly
requires explicit mode. **Source:** Squid wiki Features/Authentication.

### ADR-002 — HTTPS: filter without decryption
**Status:** Accepted (user decision). **Decision:** SNI peek+splice or
CONNECT `dstdomain`; **no** SSL-bump MITM. The peek CA is never distributed to clients.
**Why:** privacy-friendly, no client CA rollout, no breaking of
cert pinning; SSL-bumped traffic could no longer carry Kerberos identity.
**Clarification (2026-11-02, measured in the E2E and the lab; Kevin: keep the behaviour):**
traffic to a real target is never decrypted: an allowed CONNECT is spliced. Two things still
happen at the TLS layer. (1) `ssl_bump terminate` closes the connection during the handshake,
without a certificate or a page, for a blocked SNI behind an allowed CONNECT host and, on the
noauth path (ADR-016), for a foreign or missing SNI. (2) A CONNECT that `http_access` denies with
403 (blocked CONNECT host, not in the role or internet group, CONNECT to an IP literal or a port
other than 443, outside the school subnets) is answered by squid itself: on an ssl-bump port it
confirms the CONNECT (`200`), completes TLS with the client using the instance's self-signed
throwaway certificate (`bump.pem`, `generate-host-certificates=off`) and sends its 403 page
inside that session. squid.conf does not describe this; the squid 6 source does
(`client_side_request.cc`: "we will attempt to bump the client to serve the error"). The target is
never contacted. Browsers reject the certificate and show a certificate warning, no block page; a
client that accepts it anyway (`curl -k`, a user clicking through the warning) sends its request
line and headers for that denied name to the proxy, which logs the URL. A 407 is never answered
this way (squid does not bump during authentication). The certificate is presented, never
distributed or trusted.

### ADR-003 — One instance per (school × role)
**Status:** Accepted (user decision). **Decision:** separate Squid containers
per role/school with their own policy/port/log. **Why:** maximum isolation and
different configs; blast-radius containment.

### ADR-004 — Management via REST API + CLI
**Status:** Accepted (user decision). **Decision:** one core engine,
REST API as the interface, CLI as a thin client. **Why:** no duplicated code, one
audited path; covers lifecycle + secure, digest-pinned update.

### ADR-005 — Stack Python/FastAPI + Typer
**Status:** Accepted (default 2026-07-02; changeable at any time). **Decision:** control plane = FastAPI/uvicorn, CLI = Typer;
Docker via **docker-py (`docker`≥7)**, not stdout parsing of `docker compose`.
**Why:** linuxmuster-api7/webui7 are FastAPI/Python (ecosystem proximity); docker-py
provides structured lifecycle/health/digest APIs. **Alternative:** Go
(single binary) — weighed, deferred.

### ADR-006 — Image from `squid-openssl` (not `squid`)
**Status:** Accepted (verified). **Decision:** install `squid-openssl` + `squidclient`.
**Why:** On Ubuntu 24.04 `squid` is built **without** OpenSSL →
`ssl_bump`/peek-splice impossible; `squid-openssl` (6.14) contains SSL **and** all
Kerberos/LDAP helpers. `squidclient` is a separate package; `ntlm_auth` would come from
`winbind` (only if NTLM fallback is needed). **Source:** packages.ubuntu.com noble
filelists.

### ADR-007 — Authorization via `ext_kerberos_ldap_group_acl`
**Status:** Accepted (verified). **Decision:** group check preferably with
`ext_kerberos_ldap_group_acl` (uses the Kerberos ticket, no bind password in the
config, recursive groups, DC discovery via SRV); `ext_ldap_group_acl` as
alternative with explicit bind/GC. **Open (P0):** verify `%u` vs. `%v` placeholder and
exact group DN against the real DC.
**Verified (P1, E2E 4/4):** The helper only works in the container with
(1) package `libsasl2-modules-gssapi-mit`; (2) `/etc/ldap/ldap.conf` with
`SASL_NOCANON on` — otherwise libldap canonicalizes the SASL host via reverse DNS →
wrong `ldap/` SPN → "Local error"; (3) `/etc/krb5.conf` with `rdns=false`;
(4) a **kinit-capable** principal in the keytab (a real account, not just the
HTTP SPN alias); (5) Negotiate `-s GSS_C_NO_NAME`. In production (domain-joined
proxy with a machine-account keytab) (4)/(5) are satisfied automatically.

### ADR-008 — Network model: port-based, one host keytab (default)
**Status:** Accepted (default 2026-07-02; changeable at any time). **Decision:** instances differ by port +
group policy; one host FQDN/keytab (the SPN is port-independent). **Why:**
simplest DNS/keytab maintenance; each instance still enforces its group.
**Alternative:** macvlan with its own IP/FQDN/keytab per instance (max. isolation +
firewall separation) — on demand.

### ADR-009 — Keytabs supplied by the AD admin (default)
**Status:** Superseded for the WebUI path by ADR-020 (2026-11-23); the manual path stays as
described (default 2026-07-02). **Decision:** the control plane consumes externally supplied
keytabs (secret mount). Auto-provisioning (`msktutil`/`samba-tool`) remains a
**disabled** optional feature. **Why:** fewer privileges/attack surface,
safer MVP.

### ADR-010 — Updates: digest pin + Renovate + health rollback, no Watchtower
**Status:** Accepted (verified). **Decision:** git as source of truth,
`image@sha256:` pin, Renovate (`automerge:false`, merge = go/no-go), controlled
`pull`+`up` with health-check auto-rollback; tooling as a signed `.deb`.
**Update 2026-09-25:** the Renovate workflow is disabled (Kevin) until Renovate returns with a
GitHub App; digest bumps are raised by hand in PRs meanwhile, still merged by a human.
**`.deb` upgrade lifts instances:** installing a new package runs `update-all` so every
instance follows that package's pinned `DEFAULT_IMAGE` (the apt install is the human
go/no-go), each with health auto-rollback; `lmnsquid update-all` does the same on demand.
**Why:** Watchtower is archived (2025-12-17), has no rollback, applies breaking
changes blindly, needs a root socket.

### ADR-011 — Packaging: hermetic venv in a debhelper package
**Status:** Accepted (debhelper since 7.3.5). **Decision:** `.deb` with a hermetic venv at build time,
**no** pip-in-postinst. **Why:** reproducible/signable,
no network/pip-as-root at install time (improvement over webui7/api7); layout
otherwise modeled on linuxmuster. **Note:** build and target Python minor must
match (`Depends: python3 (>= 3.12), python3 (<< 3.13)`, `Architecture: amd64` for the wheels'
shared objects). **Implementation:** debhelper 13 without dh-virtualenv:
`packaging/build-venv.sh` builds the venv from the hash-pinned locks inside the package
tree, without root; `debian/venv-relocate` rewrites it for `/opt/linuxmuster-squid/venv` and its
`--verify` fails the build if a file still carries the build path, a pip-installed file no
longer matches its RECORD hash or a `.pyc` is stale.

### ADR-012 — Docker socket behind a proxy (treat as root-equivalent)
**Status:** Accepted (verified). **Decision:** API strictly bound to **`127.0.0.1`** +
token; access to the socket via `docker-socket-proxy` (only the required endpoints) or
rootless Docker. **Why:** write access to `docker.sock` = passwordless root on
the host; otherwise this undermines the systemd hardening.
**Honest limit (P11.4):** The socket proxy needs `CONTAINERS`+`VOLUMES`+`POST` to
run instances — with that a compromised caller can create a container **with a
host bind mount** = still host root. The proxy **reduces the surface,
but does not downgrade below root**; the real answer is **rootless Docker**. Moreover
the proxy listens on `127.0.0.1:2375` without auth → any local process has the same
access (like the `docker` group with the direct socket). Off-host access only over the
optional in-app TLS listener on the management address (ADR-018). The host is the
trust boundary. **Side effect:** `access-logs` (historical) uses `docker exec` →
does **not** work behind the proxy with `EXEC:0`, and neither does `blocklist reload`
(`squid -k reconfigure` via exec, ADR-014); the live `logs` path (container.logs) does.
### ADR-013 — Image registry: GHCR (default)
**Status:** Accepted (default 2026-07-02; changeable at any time). **Decision:**
The data-plane image is published to **GHCR (ghcr.io)**; its digest is pinned
(by Renovate; by hand while Renovate is disabled, see ADR-010). **Why:** free, integrates cleanly with GitHub CI + Renovate
digest pinning. **Alternatives:** Docker Hub (pull rate limits) or self-
hosted/linuxmuster registry (more infrastructure).

### ADR-014 — Blocklist per instance on the host, directory-mounted, reload via `squid -k reconfigure` (exec)
**Status:** Accepted (2026-09-22, campaign fix 7.3.1). **Decision:** each instance owns
`<blocklists_dir>/<name>/blocked.domains` on the proxy host; the control plane creates it
empty on create/reconcile and bind-mounts the **directory** read-only at `/etc/squid/lists`
(the path the template already reads). Managed via `lmnsquid blocklist <name>
list|add|remove|reload`; entries are normalized to `.example.org` (domain + subdomains);
`reload` runs `squid -k reconfigure` inside the container (docker exec). `lmnsquid rm`
deletes the list with the instance.
**Why:** the image stays read-only and unchanged; the list is a per-instance policy like the
group, so it lives beside the other config under `/etc`; a *directory* mount survives the
atomic replace an editor or `blocklist-refresh.sh` does (a single-file bind mount pins the
inode); reconfigure keeps the cache and client connections. **Not** `docker kill -s HUP`,
although squid is PID 1 and would reconfigure: Docker records every kill(), whatever the
signal, as a manual stop, and an `unless-stopped` container then stays down after a reboot
(seen in the lab). Price: like `access-logs`, `reload` needs `docker exec` (ADR-012).
**Limit (documented):** HTTPS to a blocked name never shows a usable block page: a blocked
CONNECT host gets squid's 403 inside TLS with an untrusted certificate (browser: certificate
warning), a blocked SNI behind an allowed CONNECT host is cut during the handshake (ADR-002,
clarification).
**Amendment (2026-10-30, with ADR-016):** squid 6 refuses to load a `dstdomain` /
`ssl::server_name` list in which a name covered by a listed parent domain comes first
(`.a.example.org` before `.example.org`, or `example.org` next to it: `FATAL: Bungled`; a
`reload` fails, the next container start fails), which category lists and hand edits produce
easily. Squid therefore reads copies under `/run/lmnsquid/lists/` built by the image's
`lists-sync.sh` at start and before every `reload`, without covered entries (logged); the
control plane (`add` keeps the parent and drops what it covers) and `blocklist-refresh.sh`
never write them.

### ADR-015 — Build inputs pinned: hashed Python locks, digests, action SHAs, draft-first releases
**Status:** Accepted (2026-09-23, stage A "supply chain" of the linuxmusterDEV archive plan).
**Decision:** every input of the `.deb` build is an immutable reference. The venv's Python
packages (pip included) come from `controlplane/requirements.lock`, compiled with `uv pip
compile --generate-hashes --exclude-newer=P7D` for Python 3.12 on linux/x86_64 (nothing
younger than 7 days is picked) and installed with `--require-hashes --no-deps --only-binary
:all:` (wheels only: building an sdist would fetch its build backend unverified); `lmnsquid` itself is built as a wheel in a throwaway venv whose
setuptools comes from `packaging/requirements-build.lock` (no build isolation, no index), so
nothing unpinned is downloaded while the package is built. The build container
(`lmndev-runner`), the data-plane base image and every GitHub Action are pinned by digest or
commit SHA. Releases are created as drafts, get their assets, are checked against the build and
only then published (the order GitHub's immutable releases need); the release job fails unless
the published release is immutable. Every change comes as a PR a human merges; Renovate
(`renovate.yml`, Thursdays, self-hosted, engine pinned and validated before every run) proposed
them, PyPI releases only once 7 days old, and is disabled since 2026-09-25 (Kevin) until it
returns with a GitHub App, so they are raised by hand meanwhile.
The lock is exactly what its header command produces. The gate (`lock-deps.sh --gate`, the
first step of the fast tier and of every build, so a lock CI would reject is never built) runs
before anything from a lock is installed: nothing of a venv filled from a lock runs, and no such
`bin/` is on PATH, until all locks are proven (a wheel can bring its own `diff` or `python3`
and a `.pth`). It runs, like the whole build, in an allowlisted environment: every entry point
(the gate, `build-venv.sh`, `make-deb.sh`, `run.sh`, the lock tests) sources
`packaging/clean-env.sh` first, which restarts it under `env -i` through `/bin/bash -p` with a
fixed PATH (`/usr/sbin:/usr/bin:/sbin:/bin`) and `LC_ALL=C.UTF-8`, the caller's `HOME`, `TMPDIR`,
proxies (`http_proxy`, `https_proxy`, `no_proxy`, also upper-case) and CA bundles
(`SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `PIP_CERT`: how PyPI is reached; the
hashes still decide what is installed) and the repository's own switches (`LMNSQUID_ALLOW_SKIP`,
`LMNSQUID_ALLOW_REAL`, `LOCK_GATES_VERBOSE`, `LOCK_GATES_NESTED`), and nothing else, whatever its
name; Python is `/usr/bin/python3 -I`. A blocklist was never finished (each review found another
variable: `MAKEFILES`, `PERL5OPT`, `TAR_OPTIONS`, functions named `set` or `.`), the allowlist
needs no names for what it drops. Before the restart only an assignment that turns on POSIX
mode (special builtins win over functions) and `.` run, so no exported function of the caller
does. Not undone, because it ran before the restart: the caller's first bash when a script is
started as `bash <script>` (its `BASH_ENV`; `SHELLOPTS=noexec` makes it read nothing and end
with 0; `make deb`, `run.sh` and CI start the scripts with `/bin/bash -p`), the make that runs
`make deb` (`MAKEFILES`, `MAKEFLAGS`, `GNUMAKEFLAGS`; `make -i deb` ends with 0 without a package)
and `LD_PRELOAD` of that first process, which run code as the caller anyway. It accepts only
lines uv writes; takes uv from
`packaging/requirements-uv.lock`, which must pin uv alone with hashes PyPI publishes and older
than 7 days (checked with the standard library), installs it into a venv of its own and runs it
by absolute path, with `/usr/bin/python3` as its interpreter and PyPI (one line of the script) as
its index; then checks that every hash is one PyPI publishes for exactly that `name==version`,
that the pins are exactly the closure of the inputs within the 7-day cutoff (preferring the
locked versions, so it only moves when the lock or its inputs do) and that every pin has a cp312
manylinux wheel. After installing, each venv must hold exactly its lock (`--verify-freeze`).
**Limit:** the closure check resolves the inputs with the locked versions as preferences and
compares the result with the pins (`name==version`); any locked version the resolver may keep is
kept. So a pin moved to another real release of a needed package, older or newer, at least 7
days old and within the declared requirements, passes every gate (the uv lock likewise with
another real uv); that is left to review.
**Why:** the `.deb` is installed as root on school servers and vouches for everything that ran
in its build; before, each build took whatever PyPI and the moving image/action tags served.
**Tool:** `uv pip compile` over pip-tools because it compiles for a Python version other than
the host's and Renovate's pip-compile manager can re-run it from the lock header. Renovate
rejects `--python-platform`, so the lock is compiled on linux/x86_64 (CI, Renovate, dev box)
with `--python-version=3.12`; environment markers then evaluate as on the target.
**Price:** dependency updates need a merged PR; the lock is regenerated, never hand-edited.

**Addendum (2026-11-26, Kevin: the edulution plugin's pages "im ui style", ADR-024):** npm
enters the build for exactly one output, the pages of the edulution plugin
(`edulution/frontend/`, React + `@edulution-io/ui-kit`), under these rules:
- one place: the first stage of `edulution/Dockerfile`, `node:22-slim` (Debian 12, Node
  22.23.2) pinned by digest `sha256:83f487e0…5e7e5`; nothing of Node reaches the image or a
  package, the output is static files;
- dependencies only from `edulution/frontend/package-lock.json` (every package with its
  `integrity` hash, direct dependencies pinned exactly in `package.json`), installed with
  `npm ci --ignore-scripts` (no install script of any package runs);
- reproducible: `scripts/tests/edulution_frontend.sh` (CI fast tier and `run.sh e2e`) builds
  twice from fresh copies in that image and requires byte-identical output, a clean type check,
  no inline script or style element and no external URL in the output;
- the licence texts of every bundled package are generated into the output
  (`THIRD-PARTY-LICENSES.txt`), the ui-kit version into `build-info.json` (`doctor` names it);
- `make deb` does not touch npm (the .debs hold no page); building the image needs the npm
  registry as it needs the Ubuntu and PyPI mirrors.
The lock moves only in reviewed PRs, like the Python locks; a new ui-kit version follows the
edulution version the plugin is tested with (`tested-versions`, ANLEITUNG §8).

### ADR-016 — Domains without proxy authentication, per instance, beside the blocklist
**Status:** Proposed (2026-10-30, Kevin's request: Microsoft 365 through the proxy, without a
login, no client-side bypass). **Decision:** each instance may list domains in
`<blocklists_dir>/<name>/noauth.domains`, managed like the blocklist (`lmnsquid noauth <name>
list|add|remove|reload`, entries `.example.org` = domain + subdomains; only names below a
top-level domain: IP literals in any form (IPv6; IPv4 in every `inet_aton` notation, i.e. a
name whose labels are all decimal, octal or `0x` numbers) and single labels are refused, and
ignored in the
container when hand-written). A request to a listed
domain from `school_net` is allowed **without** proxy authentication; the rules, in order:
the existing denies (Safe_ports, CONNECT only to 443, no IP literals on CONNECT) stay first;
`deny noauth_domains blocked_domains` (the blocklist wins, 403); `allow noauth_domains
school_net`; then the unchanged chain (`deny !authenticated`, …). The list ACL is `dstdomain
-n`: no reverse DNS for IP-literal URLs, otherwise whoever controls a PTR record could put an
address on the list (measured: without `-n`, `http://<ip>/` with a PTR to a listed name got
200 without a ticket). A CONNECT that came through this way may not hand its tunnel to another
name: at `SslBump2` it is terminated when the SNI is not on the list (`ssl::server_name
--client-requested`) or when the ClientHello carries no SNI (`external_acl_type … %ssl::>sni`
with a four-line helper, because `ssl::server_name` falls back to the CONNECT host without
SNI). Still no decryption (peek, splice, terminate only; ADR-002). The empty list is the
default and there is no built-in content; a recommended Microsoft 365 list lives in
`docs/operations.md` with its source. The file sits in the directory already mounted at
`/etc/squid/lists` (ADR-014), so the container spec does not change: an upgrade replaces no
container for it.
**Why:** Microsoft lists proxy authentication among the techniques that break Microsoft 365
connections and asks to exempt its required endpoints; a client-side bypass (proxy exceptions
+ firewall rules) was not wanted, the traffic should still pass the proxy's domain filter.
**Price (threat model T16):** a listed domain is reachable by everyone in the school subnets
without identity: exam accounts reach it in exam mode, the Internetsperre does not apply to it,
and the access log shows `-` instead of a user for it. **Amendment (2026-11-24, ADR-022):** the category filter applies to listed domains too
(`deny noauth_domains filter_blocked` before the allow line): a noauth domain in an active
category is refused like any other request.
**Rollout:** the template is in the
data-plane image; `DEFAULT_IMAGE` must point at an image built with it before the release
that ships the control plane is tagged (RELEASE.md). Until then the list is
ignored and `lmnsquid noauth <name> reload` answers 409 instead of reporting a reload that
changes nothing (it checks the rendered `squid.conf` in the container). An image with the
template next to a directory without `noauth.domains` (an older control plane) uses an empty
list until the file appears and the next reload reads it.

### ADR-017 — Kerberos clock skew per instance
**Status:** Proposed (2026-11-19, Kevin's request: a school whose Windows clients run 1 h ahead
after a LINBO sync until W32Time corrects them; the proxy is to tolerate 90 min until the
clients are fixed). **Decision:** each instance carries `krb5_clockskew_seconds` (default 300,
MIT's own; range 300–7200), set with `lmnsquid create|edit --krb5-clockskew-seconds`, the API
or by hand in the instance definition, and kept by `update`, `update-all`, `rollback` and
`reconcile` like every other field. The control plane passes it as `KRB5_CLOCKSKEW_SECONDS`;
the entrypoint validates it again (plain decimal 300–7200, else `FATAL`, exit 1) and writes
`clockskew = <n>` into the `[libdefaults]` of the `krb5.conf` it renders. **Names:** the
field and the CLI option follow the existing unit-suffixed fields (`cache_size_mb`,
`log_retention_days`) and MIT's own relation name (`clockskew`), `krb5_` says which
configuration it lands in; the env var is the field in upper case like the others
(libkrb5 reads no variable of that name). **Per instance, no global default in
`config.yml`:** that file configures the control plane (token, paths, Docker), it has no
instance defaults; an inherited default would need an "unset" state in the model and a
resolution step for one setting. **Validation twice:** libkrb5 reads the relation with
`profile_get_integer` and ignores a parse error (`init_ctx.c`), so an invalid value would
silently become 300; the entrypoint check covers containers started without the control
plane. **Default stays out of the env:** at 300 the container env is the one of 7.3.8, so the
spec fingerprint does not move and the upgrade replaces no container for it.
**Why:** MIT applies `clockskew` on the acceptor side — the authenticator time
(`krb5_check_clockskew` from `rd_req_decoded_opt`) and the ticket's start/end time
(`krb5int_validate_times`) — so it is the one knob for "Clock skew too great" from
`negotiate_kerberos_auth` (`gss_accept_sec_context`). Fixing the clients is the root-cause fix
and happens separately; this bridges the time until then. Verified for a client clock **ahead**
only: a client clock behind fails on the client itself (MIT: "Ticket not yet valid" in
`gss_init_sec_context`, nothing reaches the proxy; the KDC refuses new ticket requests), and
Windows (SSPI) behaviour for that case is not verified.
**Price (threat model T17):** a captured authenticator stays usable for the whole window where
the replay cache (in the container's tmpfs, entries kept for the same skew) does not see it.
**Rollout:** the entrypoint change is in the data-plane image; until `DEFAULT_IMAGE` points at
the CI image built after the merge, the setting is accepted and stored but has no effect on
instances running the pinned image.

### ADR-018 — Optional TLS listener in the control plane for off-host clients
**Status:** Proposed (2026-11-23, Kevin: the linuxmuster WebUI on the school server is to manage
the proxies over the management network, with TLS in uvicorn, no reverse proxy, no SSH tunnel).
Replaces the earlier statement "in-app TLS is not implemented; off-host only through an
operator-owned TLS reverse proxy" (ADR-012, T5). **Decision:** `config.yml` may name
`tls_bind_host` (an IP address of this host, the management address); then a **second** uvicorn
server serves the same app over TLS on `tls_bind_host:tls_bind_port` (default 8443) with
`tls_cert_file`/`tls_key_file` (default `/etc/linuxmuster-squid/tls/api.{crt,key}`), next to the
plain listener on `bind_host:bind_port`, which stays as it is (127.0.0.1:8080; the CLI and the
maintainer scripts keep using it). Without `tls_bind_host` the service starts exactly as before
(`uvicorn.run` on `bind_host`), so an upgrade changes nothing until the admin turns TLS on.
**Bind rules:** `tls_bind_host` must be an IP literal and must not be `0.0.0.0`/`::` (the
service refuses to start with a sentence in the journal, exit 2): the listener is pinned to one
network on purpose. The plain listener keeps its old rule (a non-loopback `bind_host` only
warns), so existing configurations do not stop. Missing/unreadable certificate or key, a bad
port, a clash with the plain listener or a bad allowlist entry also refuse the start; a
group/world-readable key warns. **Amendment (2026-11-24):** a TLS listener that passes these checks
but cannot start at run time (its address is no longer on the host after a renumbering, the
port is taken, the key does not load) no longer stops the service: the error goes to the
journal, `/v1/health` reports `"tls": "failed: <reason>"` (else `"ok"`), and the loopback
listener keeps the CLI and the package scripts working. **Certificate:** self-signed (EC P-256, 10 years, CN/SAN = the
host's FQDN), made **once** by the postinst on every installation (`openssl`, already a
dependency), key 0600, never overwritten; clients pin its SHA-256 fingerprint, printed by
`lmnsquid tls fingerprint` (= `openssl x509 -noout -fingerprint -sha256`). A CA-issued
certificate works too (replace both files; a client then may verify against its CAs instead of
pinning). Renewal = new files + restart + new fingerprint in every client (docs/install.md).
**Optional source allowlist:** `tls_allowed_clients` (addresses/CIDRs) answers 403 to every
other peer of the TLS listener (ASGI middleware on that listener only). It complements, not
replaces, a host/network firewall rule. **Token:** unchanged, one bearer token
(`compare_digest`); whoever holds it — now also the WebUI server — has full control of the
control plane, which is root-equivalent on the proxy host (Docker socket, ADR-012). No
per-client tokens or scopes in v1 (the API has one role). **Why not a reverse proxy:** one
more service to install, configure and keep patched on every proxy host, for the same
transport; **why not SSH tunnels:** the WebUI would need SSH keys into the proxy hosts and a
tunnel manager. **Price:** the API is reachable from the management network (threat model T5,
T18): the token, the allowlist and a firewall rule "only the school server" are the gates.

### ADR-019 — WebUI plugin as a second binary package of this repository
**Status:** Proposed (2026-11-23, Kevin). **Decision:** the plugin `lmn_squid` for
linuxmuster-webui7 (lmn73) lives in `webui/` and ships as `linuxmuster-squid-webui`
(Architecture: all) from the same source package, same version, same tag. It depends on
`linuxmuster-webui7 (>= 7.3), (<< 7.4)` and NOT on `linuxmuster-squid` (other host). It manages
a **list of control-plane connections** (name, display name, URL, token, pinned fingerprint,
optional school tags for filtering) in `/etc/linuxmuster-squid-webui/config.yml` (0600 root,
written atomically under a lock); every plugin endpoint names its connection in the path, an
unknown one is 404. Tokens are never sent back to the browser. **Access:** global
administrators only, twice: the WebUI permissions `lm:squid:list`/`lm:squid:change` and the
sidebar entry are `true` for `globaladministrator` only (permissions.yml, merged by the
postinst with the WebUI's `merge-permissions.py` and written to LDAP by `sophomorix-ui`, which
the WebUI reads the permissions from), and every endpoint checks the session's
`sophomorixRole` on the server again, so a permission granted to another role by hand still
gets 403. **Client:** standard library only (`http.client`, `ssl`): with a fingerprint the
TLS handshake trusts no CA and the certificate hash must equal the pin before the request and
its token are sent; without one the certificate must verify against the system CAs; plain
http only to a loopback address. No new Python dependency inside the WebUI's venv.
**Frontend build:** webui7 commits `resources/build/all.js` made by `ajenti-dev-multitool`
(babel, node). Here the `.es` sources are ES5 and `webui/build_plugin.py` makes the bundle and
the locale JSON at package build time (no node, no npm in the build: ADR-015); it refuses
ES2015 syntax instead of shipping it untranspiled. **Why one repo:** plugin and API change
together (the plugin uses `/v1/status` and `/v1/schema`, added for it); one version says which
plugin matches which control plane. A third package can join the same way (`debian/<pkg>.*`,
a directory beside `controlplane/` and `webui/`).

### ADR-020 — Keytab from the WebUI: made on the DC, sent write-only over the pinned connection
**Status:** Proposed (2026-11-23, Kevin: "Keytab per Knopf"). Supersedes ADR-009 for hosts
managed from the WebUI. **Decision:** the plugin (running as root on the school server, which
is the Samba AD DC) creates one service account per proxy host, `squid-<short host name>`
(AD's 20-character sAMAccountName limit: longer names keep 9 characters plus 4 hex digits of a
hash of the FQDN; unique because the short host name is unique in the domain's DNS), with a
random password nobody knows (`samba-tool user create --random-password`) and no expiry
(`setexpiry --noexpiry`, KDC_ERR_KEY_EXP otherwise). The keytab is exported by the same
`provision-keytab.sh` the manual path uses (SPN conflict checks incl. the `host/` alias,
idempotent SPN add, fresh export), shipped in the plugin package and called with an argument
list (no shell), into a private directory on `/run` (tmpfs), read into memory and deleted.
It goes to the control plane with `PUT /v1/secrets/<name>`: write-only (name checked like
`keytab_secret`, at most 64 KiB, `0600` as `lmnsquid`, atomic replace, audit log with name and
size only; `GET` answers only `exists` and `mtime`, there is no read path). It is written under
every keytab name the host's instances use (default `proxy.keytab`), and the instances of the
host are restarted **one after another**, each counted only when its status is healthy within
180 s (missing containers are created, see the start rule of 7.3.11); the job names every
instance that did not come back. **Rotation (2026-11-24):** an export alone changes nothing in
AD (same key, same KVNO; `keytab-and-dns.md`), so a leaked keytab could never be revoked. For an
account that exists already the button therefore sets a new random password first
(`samba-tool user setpassword --random-password`, KVNO + 1, `provision-keytab.sh
--rotate-keep-previous`): older keytabs get no tickets any more; the new keytab also carries the
previous key so service tickets clients already hold keep working until they expire. The
option "invalidate the previous key at once" (`--rotate`) leaves it out, for a suspected
compromise (clients with a ticket must log in again). **Account reuse:** an existing
`squid-<host>` account is used only if its description is the plugin's marker and it is not
privileged (adminCount, membership in an admin/operator group); otherwise the job refuses, so
no foreign or privileged account's key ends up in a container. **Remove:** deleting a
connection can disable the account (optional, default off, again only the plugin's account);
accounts and SPNs are never deleted automatically and survive `apt-get purge` of the plugin.
`samba-tool user setpassword` enables a disabled account as a side effect (Samba's
`samdb.setpassword` calls `enable_account`, python3-samba 4.19): a keytab job or a re-setup on a
disabled plugin account therefore re-enables it and says so in its output ("war deaktiviert und
wurde wieder aktiviert"); the admin started it on purpose. **Before anything in AD changes
(2026-11-24, cold verification):** the FQDN must belong to the proxy of the chosen connection
(its A record points to the connection's address, and it equals the connection's stored FQDN if
there is one) and pass the setup's rules (inside the AD DNS domain, matching PTR, no computer
account, no foreign `HTTP/`/`host/` SPN), checked in the endpoint and again in the job; then the
control plane is asked over the pinned connection (version with the token, instances, `GET
/v1/secrets/<name>`, which an older control plane without the secrets endpoint answers 404:
"Control Plane zu alt"). Only then the key is rotated; the PUT is retried three times, and a
transfer that still fails says that the key in AD changed, what that means for the instances
(issued tickets work until they expire, new logins get 407) and that the button must be pressed
again on this proxy's connection. A free write test of `secrets_dir` does not exist (the API
has no delete), so a full disk on the proxy is found only by the PUT itself. **AES only:** the
plugin sets `msDS-SupportedEncryptionTypes = 24` (AES128 + AES256) on a new account,
`provision-keytab.sh` does it in its rotate modes before the new password; without it the KDC
issued RC4 service tickets for the account (seen in the e2e Samba DC: `tkt: arcfour-hmac`). An
exported keytab without AES keys is not sent. **Why:** the key leaves the DC only over the TLS connection whose
certificate the admin pinned, never via a workstation, a shell history or an SSH copy; the
token holder could already replace the whole host, so a write-only secret path adds no power.
**Price:** the WebUI process creates AD accounts and SPNs; that is the global administrator's
right anyway (threat model T18, T20).

### ADR-021 — Set up a new proxy host over SSH from the WebUI (paramiko, once)
**Status:** Proposed (2026-11-23, Kevin: both stages, paramiko, this PR). **Decision:** the
plugin turns a fresh Ubuntu 24.04 VM into a connected proxy host. **Precheck first (D0),
read-only:** the proxy's row in the school's `devices.csv` (path as sophomorix names it), its
role without a computer account (`COMPUTER_ACCOUNT` of `sophomorix.ini`), A/PTR records, no
computer account and no foreign `HTTP/`/`host/` SPN, the target is not the DC and not yet a
connection. `devices.csv` is never written by the plugin (Kevin): a failed check names the fix.
**Trust on first use with confirmation:** step 1 fetches the SSH host key and shows its
SHA256 fingerprint; step 2 runs only after the admin confirmed it (compared on the VM's
console), with that key as the only known host key and `RejectPolicy` (never
`AutoAddPolicy`), `allow_agent=False`, `look_for_keys=False`, timeouts; the key stays on the
server, the browser only confirms the fingerprint, and a confirmation is used once within 15
minutes. **Credentials:** root or a sudo user with a password; the password reaches the job
process on stdin only and `sudo -S -k -p ''` reads it from the SSH channel; never in a
command line, a file, the environment, a log or an answer to the browser (aj does not log
request bodies, see "Logging" below; they pass gate → worker in memory). The job's progress file is scrubbed of
the passwords and the API token as a second line of defence. **Fixed steps** in the package,
every input checked against a pattern and passed through `shlex.quote`: preflight (Ubuntu
24.04, amd64, RAM ≥ 2 GB, disk ≥ 3 GB, clock), time from the DC (timesyncd or chrony), DNS on
the DC if the DC's name does not resolve, host name, `/etc/hosts` and the cloud-init template
(install.md), `docker.io`, the `linuxmuster-squid` .deb **bundled in the plugin package from the
same build** (no download; sha256 checked on the DC and on the target, version must equal the
plugin's), `lmnsquid tls enable` with the school server as the only client, the token and
certificate fingerprint read over the same SSH session, the connection created and tested,
the keytab (ADR-020). Every step is idempotent, so a failed setup is simply started again.
**No residual access:** no key is generated or copied, temp files are removed, `sudo -K` drops
a cached credential, the SSH session is closed; afterwards only the token and the pinned TLS
connection remain (as for a host connected by hand). **Jobs** run detached from the WebUI
worker, progress in `/run/lmn_squid/jobs/<id>.json` (0600). **Hardening (2026-11-24):** the
runner is started with `systemd-run --pipe --collect` as the transient unit
`lmn-squid-job-<id>` outside the WebUI's cgroup (fallback without systemd: a child in its own
session), so a WebUI restart or upgrade does not kill a setup; SIGTERM and an overall limit of
90 min end a job cleanly (running step failed with the reason); a job whose state says
`running` while its locks are free lost its process and is shown as failed ("abgebrochen").
One flock per host key (address and FQDN), shared by setup and keytab jobs; the lock file names
the job, a refused start answers 409 with that job's id and the page shows its progress again
(`GET /jobs` after a reload). On the target a `settle` step waits for cloud-init and finishes an
interrupted dpkg run; `settle`, `docker` and `package` run as transient units
`lmn-squid-setup-<step>` polled over SSH, so a dropped session never leaves dpkg half done and
a new run waits for a unit still working; `apt-get update` is retried while the lists lock is
held; dpkg keeps changed conffiles (`--force-confdef --force-confold`); a working Docker
(docker-ce or docker.io) is left alone and apt never removes packages (`--no-remove`); the .deb
is copied into a root-only directory and checked and installed from there; cloud-init keeps the
host name (`preserve_hostname`); the preflight refuses an address that is not on the target;
the `tls` step checks the listener itself and shows the journal on failure; a
`linuxmuster-squid` on the VM newer than the bundled one stops the `package` step before
apt with a German sentence (no downgrade); the status files of the detached steps are root-only
(0700/0600) and, like the staged .deb, removed after every job, successful or failed, unless a
step of it still works; a dropped SSH session is reported in German with "start again"; every SSH channel
has a read timeout, the transport a keepalive, SFTP a timeout; the script's stdin is
`/dev/null`, so a password sudo did not read cannot reach a command. The pre-release version of
the API (`7.3.11rc1`) is compared with the package's (`7.3.11~rc1`) by the rule of
`controlplane/setup.py`. **Browser requests:** aj has no CSRF protection (verified in aj 2.2.16
on the lab server: no token, session cookie without SameSite, JSON parsed whatever the
Content-Type, no CORS headers), so every state-changing endpoint of the plugin requires
`Content-Type: application/json` and a same-origin `Origin`/`Referer` when the browser sends
one (aj's `trusted_domains` are accepted as well). **Logging (verified 2026-11-24, aj 2.2.16 on
the lab server):** aj logs per request only method, path, status and size, never the body, so
the passwords of `setup/start` do not reach a log. **Why paramiko:** already in the WebUI's Python (5.0.0), the password stays in
memory; Ansible would need ansible-core and sshpass on the DC and the password in a file or
the environment. **Price:** threat model T19 (password over the network, TOFU) and T20.

### ADR-022 — Category filter: host-wide SQLite catalog, external ACL helper, settings per instance
**Status:** Proposed (2026-11-24, Kevin: "bau das ein"; revised the same day: "remove the exam mode
again, but extend and improve the selection of the lists and add more lists"; task
`work/tasks/squid-filterkategorien.md`, research `work/linuxmuster-squid/recherche-filterlisten.md`
incl. section 7). **Decision:** category lists are not squid lists any more.
`lmnsquid-catalog update` (nightly systemd timer as `lmnsquid`, or `POST /v1/catalog/update`)
downloads the sources of the packaged `sources.yml` with conditional GETs and builds **one SQLite
file** per proxy host, `/var/lib/linuxmuster-squid/catalog/current.sqlite` (symlink, switched
atomically; one previous version kept): domain → bit mask of **feeds**, one feed = one source for
one category (catalog format 2). Each category has **variants** (which sources, how strict), one
of them the recommended default; the catalog carries them (`vars`), so the helper needs nothing
else. A source no variant names (an admin's own) counts in every variant.
**Sources** (licences read at the primary source, research §1 and §7): UT1 (CC BY-SA 4.0, one
archive for all its categories), HaGeZi (GPL-3.0: NSFW, Gambling medium/full, TIF mini/medium/full,
Fake, Bypass, DoH, Safesearch-not-supported, Multi Light/Normal/Pro/Pro++, native trackers of ten
vendors, Social, Anti-Piracy, Pop-up Ads, DynDNS, Most Abused TLDs, URL Shortener), ShadowWhisperer
(Unlicense), StevenBlack's extension-only files gambling/social/fakenews (MIT, all their
sources MIT), Sinfonietta (MIT), durablenapkin scam list (MIT), dibdot DoH (GPL-3.0),
PeterDaveHello url-shorteners (CC BY-SA 4.0), NoCoin (MIT), and a small package list of AI host
names. Not used, with the reasons in the research: OISD, URLhaus, Phishing Army, Block List
Project, StevenBlack porn and base, 1Hosts, AdGuard DNS filter, AdAway, Phishing.Database,
WindowsSpyBlocker, KADhosts, GoodbyeAds, Clefspeare13.
**What is downloaded:** the default variant of every category outside the expert group, every
source an instance on the host uses (its variant, an expert category), every own source of the
admin, and UT1's archive (its 42 offered categories in one download). Other sources are not
downloaded; a setting that needs one starts a catalog update in the background (`PUT …/filter`
answers `missing_sources`, `catalog_update_started`). Measured (2026-11-24, image Python 3.12):
defaults 28 sources, 5.65 million domains, 58 feeds, 237 MiB, 96 s; defaults plus a broad expert
selection (every strict variant incl. TIF full and Pro++, abused TLDs, DynDNS, URL shorteners,
pop-ups, fake news, crypto, mixed adult) 48 sources, 7.84 million domains, 78 feeds, 327 MiB,
140 s; RSS 47–49 MiB plus 64–69 MiB for `sort` in both, and both complete under a 400 MiB memory
limit (the unit's `MemoryMax`). The build streams (parse to a file, GNU `sort` on disk, merge,
insert in order).
**Categories:** 48 in groups youth protection, security (malware/phishing, scam), bypass, ads,
telemetry per vendor, distraction, downloads/AI/cheating, **experts** (the remaining usable UT1
categories and the stricter HaGeZi lists, each with a warning where false positives are likely)
and **own**. Not offered (named in the UI with the reason): UT1's "DO NOT USE" lists, its allow
lists, and categories whose block harms school use (bank, jobsearch, press, radio, translation,
webmail, remote-control, shortener, sexual_education, cleaning and webhosting — the last two list
apple.com, avast.com, airtable.com). Every category has a German description and example domains;
`GET /v1/catalog` reports per variant the sources with licence, entries and last download.
**Own lists:** an admin adds own sources (https URL, format domains/hosts/wildcard/adblock/rpz,
target category, licence note, `min_entries`, size limit up to 200 MB; validated, then built and
checked like the packaged ones) and own categories (`own_<name>`) with a hand-entered domain list
(`/v1/catalog/custom…`, CLI `lmnsquid catalog own …`, WebUI "Eigene Listen"). The sources live in
`/etc/linuxmuster-squid/catalog-custom.yml`; the hand-entered lists in `custom/` next to the
catalog, where the helper reads them directly: effective after up to ~60 s (squid's answer cache, ttl=60), no build, no reload.
**Profiles:** students, primary school, teachers, staff, guest WLAN; never applied automatically;
the WebUI and `lmnsquid filter <name> profile <id> --dry-run` show the changes before applying.
**The helper** per instance (`lmn-filter-acl`, Python stdlib, `concurrency=100`, `ttl=60`,
children 1–4 for `%DST` and 1–2 for `%ssl::>sni`) decides with `filterdecision.py`
(byte-identical in the control plane and the image, a test enforces it) from the instance's
`filter.json`, `allowed.domains`, the catalog and the own lists. Order: **exceptions**
(`allowed.domains`) → **protected list** → **categories** (in the instance's order, with their
variant, schedules). Settings per instance in the instance's list directory (ADR-014, no mount of
its own): `filter.json` (categories, variants, schedules, SafeSearch; written by the control plane
only; keys of older builds such as `exam` are ignored and dropped at the next write),
`allowed.domains`, `safesearch.hosts`. Changes are applied at once with `squid -k reconfigure`,
which (measured with squid 6.14) also empties squid's cache of helper answers; a new catalog or an
own list needs no reconfigure (the helper notices the file within 5 s, squid's cache ttl is 60 s).
Without `filter.json` the helper blocks nothing: **an upgrade changes no behaviour**.
**squid.conf (image):** `deny filter_blocked` after `deny !authenticated` and the own blocklist
(→ 403 with a German block page via `deny_info ERR_LMN_BLOCKED`, `%o` = the helper's message,
written in ISO-8859-1 because squid writes every byte of `%o` as `&#NNN;`, so umlauts arrive
correctly, measured with squid 6.14; the first build sent ASCII and showed "verfuegbar"); `deny noauth_domains filter_blocked` before the
noauth allow line, so categories apply to noauth domains too (ADR-016 amended);
`ssl_bump terminate filter_blocked_sni`; `hosts_file /run/lmnsquid/hosts` (= the container's
`/etc/hosts` plus `safesearch.hosts`, built by `lists-sync.sh`); the own blocklist now reads
`deny blocked_domains !allowed_domains` (an empty exception list = the old rule).
**Fail-closed:** while the catalog is missing or unusable (also an older format) and a category
marked `fail_closed` (the five youth protection categories) is active, every request except
exceptions and the protected list is refused (block page "Filterkatalog nicht
verfügbar"); with only other categories the filter opens. A hand-broken `filter.json` also
refuses. The helper never answers `BH` (squid would skip the deny line). **One bad source does not stop the others** (lab retest 2026-11-24: an own source with 0 entries
failed every run): each source is parsed and checked on its own; one that cannot be downloaded,
cannot be read, has fewer than `min_entries` or would shrink a feed by more than half is built
from its **last good download** (kept per source in the cache), or left out if it never had one,
and the rest of the catalog is rebuilt and activated. A refused download is forgotten, so the
next run downloads it in full instead of getting a 304. `GET /v1/catalog`, `lmnsquid catalog
status` and the WebUI list such sources with the reason and since when; after 7 days it is a
warning (`problems_old`, instance problem `catalog_lists_old`). A youth protection category of
which no list ever reached the catalog fails closed like a missing catalog. Only when no source
at all can be used does the run fail and the active catalog stay; `status` reports its age, older
than 7 days is a warning.
**SafeSearch** through squid's `hosts_file`, no decryption: Google (187 country domains of
`google.com/supported_domains`, pinned in the package, `www.`, bare and `images.`), YouTube
restricted strict/moderate, Bing, DuckDuckGo, Ecosia, Brave Search (both by their documented DNS
override). The control plane resolves the services' addresses at every change and every container
creation; a failed lookup keeps the last known address, per instance and host-wide
(Google/YouTube/Ecosia: the documented address as the last resort). Amendment after the cold
check (2026-11-24): an engine switched on without any known address is blocked by the helper
(fail closed, decision `safesearch_unavailable`) and reported as `safesearch_unresolved`;
before, its lines were silently left out and the engine stayed reachable unfiltered. Engines
with no forceable SafeSearch (Startpage, Qwant, …) are a packaged supplement feed of
`nosafesearch`, since HaGeZi's list does not name them. An instance whose image lacks the
filter (label `org.faircomp.linuxmuster-squid.filter`, e.g. after a rollback or the
`update-all` to an older pinned image) reports `image_without_filter` instead of a healthy
filter. A source refused by the last run neither counts as missing for `PUT …/filter` nor
causes a rebuild when it brings the same bytes again (the fingerprint hashes content); a
`PUT …/filter` without a change writes, reloads and starts nothing. Measured: CONNECT
`www.google.de` goes to `216.239.38.120` with a valid certificate; the certificates of
`strict.bing.com` and `safe.duckduckgo.com` verify too, whether their content is then filtered is
not verified. Switching SafeSearch on pre-selects "search engines without SafeSearch".
**Time zone of the schedules** (lab 2026-11-24: a VM set up from a cloud image runs in UTC, the
windows were one or two hours off): `filter_timezone` in `config.yml`, default `Europe/Berlin`,
written into `filter.json` and evaluated by the helper with zoneinfo (daylight saving time
included, tested across the change of 2027-03-28); the WebUI shows it next to every time window
and the server's times in it; the WebUI setup also sets the VM's zone to the school server's
(`timedatectl set-timezone`, idempotent, in the time step).
**Statistics:** `filter.log` in the log volume with only the day and the category of a filtered
request (`logformat lmnfilter %{%Y-%m-%d}tl %{category}note`), rotated with the access log's
retention; summed by `GET …/filter/stats`.
**Removed again (Kevin, 2026-11-24):** the exam mode of the first version (only listed domains
until a time). Its endpoints, CLI commands and WebUI are gone; linuxmuster's own exam mode (exam
accounts in no role group, T12) is unaffected.
**Deviations from the task, and why:** (1) the protected list protects against *categories*
only, not against the instance's own blocklist: an explicit block by the admin is intent, and
otherwise an upgrade could unblock entries of existing lists. (2) Statistics in a separate file
instead of `%et` in `access.log`: the access log's format stays as it was, and the statistics
file carries no person at all, also with the access log switched off. (3) The CLI help is English
like every other command. (4) A nightly run in which every source answered 304 and the configuration and selection did not
change builds nothing (the catalog carries a fingerprint of its inputs; measured in the lab before
this: 80 s of work for an identical file); such a run counts as a confirmation for the age check.
(5) Expert
categories and strict variants are downloaded only when used (Kevin's suggestion), the defaults
always, so a newly enabled recommended category works at once.
**Why:** squid's `dstdomain` builds a splay tree per list and instance at every start and
reconfigure (2 million entries: 25 s + 2 × 55 s; UT1 `adult` alone has 4.6 million), the helper
keeps one file in the page cache per host and lets lists and categories change without a restart;
squidGuard/ufdbGuard/e2guardian are unmaintained, unpackaged or break the Kerberos chain (research
§4.1). **Price:** a Python helper per instance (14–17 MiB RSS each, 11 000–14 000 lookups/s per
process against the full catalog, +1.7 ms for the first lookup of a name), the catalog directory
as a fifth mount (one replacement of every container, done by the `update-all` of the release that
pins the image), 0.5–0.7 GB on disk (two catalog versions plus downloads), python3 and tzdata in
the image. HTTPS still shows no block page (ADR-002 unchanged).
**Rollout:** the helper, template and block page are in the data-plane image: until
`DEFAULT_IMAGE` points at an image built with them, filter settings are stored but have no effect
(`PUT …/filter` answers `"applied": false, "reason": "image"`, the exception reload answers 409),
as for ADR-016. A catalog of the first test build (format 1) is reported as unusable until the
next `lmnsquid catalog update`.

### ADR-023 — Activity log: UDP receiver in the container, spool files, one SQLite file per day, scope by user list
**Status:** Proposed (2026-11-25, Kevin: task `work/tasks/squid-aktivitaetsprotokoll.md`).
**Decision:** per instance, off by default, an activity log of who visited which domain, per
minute: one row per user, domain and minute with requests, bytes, blocked requests and the filter
category of a blocked one. No URLs (also not for HTTP), no client address. Switching it on
(`PUT /v1/instances/{name}/activity`, CLI `lmnsquid activity enable --ack-by`, WebUI settings)
needs who confirmed the privacy notice; who and when are stored in the instance definition (and
so in its git change log). Retention per instance, 1–365 days, default 7.
**Capture:** squid writes the `lmnactivity` format (`%ts %un %>rd %>Hs %Ss %<st
%{category}note`) to `udp://127.0.0.1:3130` with `buffer-size=0KB` (one datagram per line, sent
at once); the receiver `lmn-activity-logd` (Python, in the image, started by the entrypoint as
`proxy` in a restart loop) writes the lines into `.part-*` files in the instance's spool
(`/var/spool/linuxmuster-squid/activity/<name>/` on the host, mounted only while the log is on)
and renames a part to `act-*.log` at the latest after 30 s or 16 MiB. A finished file is never
written again. The collector `lmnsquid-activity collect` (systemd timer every 30 s, as
`lmnsquid`, `MemoryMax=256M`) reads the finished files one at a time, sums them per user, domain
and minute, adds them to `/var/lib/linuxmuster-squid/activity/<name>/<YYYY-MM-DD>.sqlite` (local
day of `filter_timezone`) and deletes them. The file's name is inserted into the day file's table
`ingested` in the same transaction as its rows: a run that stops anywhere (before the commit,
between the commit and the delete) neither loses a file nor counts it twice; a part left by a
receiver that died is taken once nobody wrote to it for 5 minutes, under the ledger name of the
finished file it would have become. Lines without a user (no ticket, noauth domains, the health
check) are not stored; a line cut short or broken is counted and skipped.
**Day file:** tables `act(u, m, h)` (per minute, primary key user+minute+domain, WITHOUT ROWID),
`uh(u, hr)` (per user and hour: overview, heat map), `uhd(u, h)` (per user and domain for the
day, with an index on the domain: top domains and "who was on X"), `users`/`hosts` dictionaries;
WAL. Retention deletes whole day files (`retention_days` = 1 keeps today only), also before a
query reads them; no DELETE over big tables.
**Queries:** `POST /v1/activity/{users,timeline,domains,search,export}`, each with a time range,
the instances and optionally `users`: the list of users the caller may see. Every SQL statement is
restricted to that list (`json_each`), so the proxy never returns another user. Limits: range up
to 366 days (minute timeline 2 days, export 31 days and 1 million rows), at most 10 000 users per
request, page sizes, 20 s per query (SQLite progress handler, then 422 "query too large").
**Audit:** every query (and every settings change) is written to
`/var/lib/linuxmuster-squid/activity/_audit/<day>.jsonl` before anything is read (who, role, what
for, time range, instances, the users list up to 200 names, the user of a timeline, the domain of a
search); a query whose audit line cannot be written is refused (503). Own retention
(`activity_audit_retention_days`, default 365). `GET /v1/activity/audit`; in the WebUI only for
global administrators.
**WebUI:** a second page (first "Internetprotokoll", now "Internetnutzung", see the addendum) with its own permission `lm:squid:activity` (true for
globaladministrator, schooladministrator and teacher); the management keeps its global-admin-only
permissions. The scope is computed on the school server from the AD on every request (cached
10 s for the person, 60 s for the school's users), the way the official plugins read it
(linuxmusterTools: `/users/<name>`, `/rawusers` of the school, `/projects/<cn>`): a global
administrator sees everything (or one school), a school administrator every user of their school,
a teacher only users with `sophomorixRole` student of their school who are in a class or project
the teacher is in (sophomorix syncs members and admins of a group into its `member`, so the
teacher's `memberOf` holds both; a project's member and admin groups count with their students;
role groups such as `students` never count as a class). Other roles 403, also with the permission
granted by hand, and the role comes from the AD, not from the session. Only that list goes to the
proxies; a user or group outside it is 403 before any proxy is asked. Export (CSV) for school and
global administrators only. Every proxy whose instances belong to the school is asked in
parallel; one that does not answer is named and does not block the page.
**Deviations from the task, and why:** (1) Capture by UDP to a receiver that writes finished files
instead of reading the access log by offset and inode: squid's `daemon:` module ends squid when its
log daemon dies (measured with squid 6.14, also with `on-error=drop`), the access log can be off
(`access_log_enabled: false`) and holds full URLs and client addresses, and reading the Docker
volume needs root or `docker exec`. With finished files the collector needs no offsets: rotation
and restarts cannot double-count or skip, which is what offset + inode is for. Price: lines squid
sends while the receiver restarts (1 s) are lost, and a burst larger than the socket buffer
(`net.core.rmem_max`, 208 KiB by default ≈ 2500 lines) would be dropped; measured load is far
below. (2) No separate index "domain + time" on the minute table: the day table `uhd` has the
domain index and the first/last minute; a partial-day search refines the candidates through the
primary key (user + minute). The minute table stays as small as possible. (3) The settings
(switch, retention, confirmation) live in the new page's tab for global administrators, not in the
management page, so the two pages stay independent.
**Why per day files:** retention is a file deletion, a day file is written by one collector run at
a time and read by any number of queries (WAL), a broken file costs one day, and the size per day
is known. **Price:** a few minutes of the day can sit in the spool when the collector is stopped
(the receiver stops accepting at 1 GiB waiting per instance); a multi-day query opens one file per
day and instance.

**Addendum (2026-11-25, Kevin: "improve all views, the menu etc. again, centre the view of the web
sites on individual students, mind performance when viewing"; spec
`work/linuxmuster-squid/ux-ueberarbeitung.md`, lab test `lab-activity-2026-11-25.md`):**
- **E1:** the settings (switching on with the privacy notice, retention, switching off with
  deletion) and the proxies' audit log moved into the management page *Squid proxy* (global
  administrators): sections "Internet use: settings" and "Access log of the internet use", and
  the instance's tab "Internet use". The activity page is a pure view (supersedes deviation 3).
- **E2:** the menu entry is *Internetnutzung* (msgid "Internet use") under upstream's category
  *Klassenzimmer* (`category:class`, weight 30, after *Einschreiben*); the management stays under
  *Software*. Category, name and weight are kept in one place (`webui/lmn_squid/main.py`), since
  upstream's category name cannot be changed by the plugin.
- **E3:** for school and global administrators the teachers of a class are hidden unless "show
  teachers" is chosen (amends deviation 4); a teacher never sees teachers.
- **E4:** every query stays one audit line, also the live updates (no merging); live updates are
  sparing instead: only the visible student (30 s, a delta of minutes) or class list (60 s),
  paused while the tab is hidden, ended after 15 minutes.
- **The view, centred on one student:** start page = find a student (from the AD, no proxy
  request) and tiles of the person's classes and projects; no "all users" query any more by
  default. Class = one cheap list from the hour table (no distinct-domain count) plus blocked
  attempts, top domains and "who was on …" of the class, each on request. Student page = one
  `POST /v1/activity/day` (the active minutes and the domains with their minutes, from the
  primary key user + minute only; sessions are computed by the browser from the minutes, gaps up
  to 4 minutes) plus one hourly timeline for the 7-day heat map; a domain's minutes on click
  (timeline per minute with a domain). Categories also for allowed domains (catalog and own
  lists, looked up for the shown domains only) with a background flag (catalog groups ads,
  telemetry), labels from the catalog description.
- **Performance:** the WebUI caches the computed scope (10 s), a project's member groups (300 s)
  and every proxy's light overview (`GET /v1/activity?usage=false`, 60 s, dropped on a settings
  change), never activity data; one request per proxy and view; all proxies in parallel from one
  pool with an overall deadline of 5 s (2 s connect, 5 s read); a failure is typed (unreachable,
  timeout, too old, token, certificate, limit with the proxy's code, error). Day and timeline
  answers carry an ETag; a repeated request is audited and then answered 304 (the browser keeps
  its copy). The domain search over a partial day is one statement instead of one per candidate.
  Queries over 1 s are logged without names. Measured numbers: operations.md.
- **Lab findings fixed:** (A1) the spool is 1733 without a set-group-id bit, the receiver's files
  0644 behind the 0750 parent: the service's `RestrictSUIDSGID=yes` refused 3733 and switching on
  ended in a 500; switching on or off now writes the definition only after the container matches
  it (a failure changes nothing and says so), and switching on again applies a definition the
  container lacks; switching off removes the empty spool. (A2) limits and errors of a proxy reach
  the page with their reason; an export is refused as a whole when a proxy cannot deliver its
  part. (A4) the WebUI writes every request of the view, refused ones and those that needed no
  proxy included, to the system log (tag `lmn-squid-activity`, authpriv). One HTTPS visit is one
  request: squid's `NONE_NONE` side line (SNI peek, error page of a refused CONNECT; logged by
  squid 6.14 next to the CONNECT) goes with its CONNECT line and only marks it blocked. The
  collector unit runs with `LogLevelMax=notice`, so idle runs (every 30 s) leave no journal lines.
- **Not done (spec "Could"):** filter tab in two columns with a sticky save bar, filter per school
  as a matrix tab, setup wizard in steps, own lists with generated ids, bulk dialog with selects,
  TLS connection reuse, "active now" on the class tiles (it would read activity data on the start
  page).

**Addendum 2 (2026-11-25, lab recheck of the WebUI, `lab-activity-2026-11-25.md` section
"Nachtest Runde 2"):** three blockers of the real WebUI that the plugin's unit tests could not see.
- **A7, the activity bridge (new trust boundary):** the WebUI runs the workers of teachers (and
  students) with the person's own UID (lmn_auth `get_isolation_uid`); administrators' workers run
  as root. A teacher's worker cannot read `/etc/linuxmuster-squid-webui/config.yml` (0600 root,
  the proxies' root-equivalent tokens, T18) and must not. Every request of the view, of every role,
  now goes through one code path: the WebUI endpoint (`activity_views.py`, a thin forwarder that
  checks the permission and the origin) sends `{"v": 1, identity, method, path, query, body}` over
  the unix socket `/run/linuxmuster-squid-webui/activity.sock` to the bridge
  `linuxmuster-squid-webui-activity.service` (root, socket-activated, `bridge.py`), which runs
  the whole view logic (`activity_core.py`: scope from the AD, proxy requests with the tokens,
  audit, merging). The bridge takes the caller from the kernel (`SO_PEERCRED`): a non-root
  caller *is* the account of its UID (`getpwuid`, winbind domain prefix removed); a claimed
  identity must be that one. Only root callers (administrators' workers, which can read the
  tokens anyway) name the logged-in person. The scope is computed in the bridge from the AD; a
  users list of the caller is never trusted. Limits: 256 KiB per request, 10 s to send it, one
  request per connection, at most 32 at once, per UID 60 requests in 10 s (root 600), no shell,
  no path from the caller. The socket is 0666: a local group cannot list the AD's teacher UIDs in
  advance, and the authorisation is per request from the UID (a local process of a student or of
  `nobody` gets 403). Considered and rejected: sudo for teacher workers (upstream gives teachers
  `sudo ALL` through `webui-sudoers`, so it would work on today's servers, but it would tie the
  view to a sudo rule upstream may narrow, and a sudo helper started per request is slower and
  parses arguments from the caller); a token readable by a group (exposes the tokens to every
  teacher process); a fixed per-teacher token on the proxy (the proxies would need the AD).
- **A6:** the worker held a module-level `ThreadPoolExecutor`; aj forks the workers with gevent
  (gipc), and the pool's threads did not survive: from the second request on "operation on
  destroyed loop" (500). The worker now does only a cooperative socket call; the bridge, a normal
  threaded process, fans out to the proxies (its pool is created lazily per process). A bridge
  that is down or slow becomes a German message on the page (503/504), never an empty table.
- **A5:** the entry under `category:class` broke the whole sidebar (500 "Attachment point not
  found") whenever aj loaded the plugin before lmn_common, which defines the category. The plugin
  now depends on lmn_common with a hard `!PluginDependency` like every upstream `lmn_*` plugin
  (aj 2.2.16 orders an `!OptionalPluginDependency` unreliably: its "less strict" pass put
  lmn_squid first in the integration test), and attaches to `category:class` only when
  lmn_common was imported before it; otherwise under *Software* (lmn_common can fail at import
  while its dependents still load).
- **A8:** a proxy holding no instance of the requested school (its connection is tagged with
  other schools) is not asked, and a proxy whose control plane predates the activity log
  (`too_old`) holds no data; neither refuses an export any more. A proxy of the school that does
  not answer still refuses it.
- **Tests that would have caught them:** `scripts/tests/webui_ajenti_it.sh` (e2e tier) loads the
  plugin into the real aj 2.2.16 with ajenti.plugin.core 0.116 and the real upstream lmn_common
  and linuxmusterTools (lmn73), builds the sidebar for every role and calls the view in forked
  gevent workers demoted to the teacher's and the student's UIDs, through the bridge, against a
  real control plane; then talks to the bridge directly as those UIDs. Against 54448dc it fails
  with exactly the lab's A5, A6 and A7 errors.

**Addendum 3 (2026-11-25, lab round 3 against e77bf1e, `lab-activity-2026-11-25.md` section
"Runde 3"):**
- **B1, the bridge could not read the AD:** importing linuxmusterTools runs samba's
  `net conf list`, which lists the network interfaces over netlink; the unit's
  `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6` refused that ("Could not determine network
  interfaces"), every request ended in a 500 with the class name `CalledProcessError`. The unit
  now allows `AF_NETLINK`. The rest of the sandbox was checked against what linuxmusterTools
  needs as root: LDAPS to `localhost:636` (AF_INET), reading `/etc/linuxmuster/webui/config.yml`,
  `/etc/linuxmuster/.secret/administrator`, `sophomorix.ini`, `devices.csv` and `smb.conf`, and
  samba's registry and lock files under `/var/lib/samba` and `/run/samba`
  (`ProtectSystem=full` keeps `/var` and `/run` writable). Errors of the bridge are German texts
  on the page and details in its journal, never an exception class; every request, a failed
  one included, is logged with UID and identity; the WebUI never passes a 500 on (Ajenti would
  show its English "Server error occured" dialog), a bridge error is 502.
- **B2, the management page did not start:** `stateText(detail.inst)` in the (hidden) instance
  page threw on every digest while no instance was open; Ajenti turned each exception into an
  error toast, the toast started the next digest: `$rootScope:infdig`, "Angular bootstrap has
  failed". It was already in 54448dc, hidden behind A5. Every function a template evaluates now
  answers on undefined arguments, and no template iterates a function that builds a new array per
  digest (`schools()` became `schoolList`, kept with the groups).
- **Packaging:** removing the plugin package left the enable symlink of the socket behind, and
  replacing it by a build without the bridge (the lab's way back to an older build of the same
  version) left the socket listening: dpkg deletes our unit files only after our `postrm
  upgrade`, and the older build's scripts do not know them. `postrm remove`/`purge` now stop both
  units and drop their enable state; `postrm upgrade` starts a transient job that waits until
  dpkg is done with the package and, if the socket unit is gone, stops and forgets both units.
  debhelper's own `dh_installsystemd` snippets would not cover that downgrade either.
- **Tests:** `webui_ajenti_it.sh` now also runs the real ajenti-panel with headless Chromium
  (every page, tab and dialog of the plugin for global admin, school admin, teacher and student;
  any console error, page error, bootstrap failure, Ajenti error dialog, 5xx or unexpected 4xx
  fails); `webui_bridge_systemd.sh` imports the real linuxmusterTools with samba's `net` under
  exactly the unit's sandbox and checks remove, purge and the downgrade. Both are red against
  e77bf1e.

**Addendum 4 (2026-11-25, lab round 4 against 7045c2a, B3):** the bridge still read no AD:
linuxmusterTools' YAML loader (`lmnfile.py`, `YAMLLoader.__enter__`) chmods every file it opens to
0600 when it runs as root, also for reading, and creates it if it is missing. Under
`ProtectSystem=full` `/etc` is read-only: `chmod /etc/linuxmuster/webui/config.yml` failed with
EROFS before the LDAP bind. The same loader opens `/etc/linuxmuster/sophomorix/<school>/
custom_fields.yml` on every LDAP read when the school has one (linuxmusterTools outside the
WebUI: `WEBUI_IMPORT` is false in the bridge). **Decision: `ProtectSystem=true`** (`/usr` and
`/boot` read-only, `/etc` writable). Considered:
- `ReadWritePaths=/etc/linuxmuster/webui/config.yml` (one file): a bind mount of the inode; a
  config.yml replaced by rename would stay stale in the running bridge, and custom_fields.yml
  of a school would still fail.
- `ReadWritePaths=/etc/linuxmuster/webui` (+ `/etc/linuxmuster/sophomorix`): works today, but the
  list has to follow linuxmusterTools' internals (every YAML file it may open as root), and a
  missed path is the next outage on one school only.
- reading the AD without linuxmusterTools' loader (own LDAP code or patching it): diverges from
  the official plugins and breaks with linuxmusterTools upgrades.
- what `ProtectSystem=full` would add: protection of `/etc` against the bridge itself. The bridge
  runs as root and reads the AD with the domain's Administrator password
  (`/etc/linuxmuster/.secret/administrator`); a compromised bridge owns the domain whether or not
  `/etc` is read-only, so the read-only `/etc` buys little against what it breaks. The other
  protections stay (`NoNewPrivileges`, `ProtectHome`, private `/tmp`, kernel and control-group
  protections, address families, `RestrictNamespaces`, `RestrictSUIDSGID`).
The bridge process lives from the first request until the service is stopped (socket
activation, no idle exit); it reads the plugin's connection file on every request and the WebUI's
config.yml on every AD read, so a new connection, a rotated token or a changed LDAP setting
needs no restart (tested: a connection added by rename is used by the running process). An export
refused by the proxies' own size limit now reads "Export zu groß" (`export_too_large`) instead of
"a proxy cannot deliver its part". **Test:** `webui_bridge_systemd.sh` runs real requests through
the installed unit against an OpenLDAP stand-in of the AD (LDAPS, sophomorix attributes, a
school with custom_fields.yml): linuxmusterTools opens config.yml with its own loader, binds and
reads the scope and a class. Red against 7045c2a with the lab's EROFS, green at HEAD.

**Addendum 5 (2026-11-25, cold check of 8a9e458, `kalte-pruefung-activity-2026-11-25.md`):**
- **M1, the collector's memory:** it read a spool file whole and kept every parsed line: 209 MB
  (cold check) to 285 MiB (here) for one 16-MiB file under `MemoryMax=256M`; a bigger file
  killed every run and with it the collection of the other instances. It now streams: a file is
  read line by line and stored in chunks of 20 000 lines, each chunk per day in one transaction
  with the ledger name `<file>#<chunk>` (chunk boundaries depend only on the file's content, so
  a run killed mid-file continues where it stopped and counts nothing twice; a ledger entry of a
  whole file from the earlier collector is honoured). The pairing of HTTPS side lines with their
  CONNECT line works across chunks: the CONNECT lines of the last seconds stay in a window (lines
  up to 30 s out of order), a side line waits until no partner can follow, and marks a partner
  stored with an earlier chunk blocked within the current chunk's transaction. Every count is the
  same as reading the file whole; where a user had several categories on one domain in one minute
  (or day), which of them is stored can depend on the chunking, as it already depended on the
  file order. Peak RSS: 63 MiB for 16 MiB, 64 MiB for 24 MiB, 68 MiB for 100 MiB; a 200-MiB
  file is collected under the unit's own limit (`scripts/tests/activity_memory.sh`).
  Every file on its own: an attempt is counted before the file is read (so a run the file kills
  counts too); a failing file does not stop the other files or instances; after 3 attempts it
  goes to `<data>/<instance>/quarantine/` with an error line in the journal, and the WebUI shows
  "N Spool-Datei(en) in Quarantäne" on the instance (removing the data removes the quarantine).
  The receiver already rolls a file at 16 MiB and stops writing at 1 GiB waiting; no change in
  the image.
- **m1:** a request outside the caller's classes is answered 404 by the WebUI (the bridge keeps
  403 `scope`): Ajenti adds a "Sicherheitsfehler" toast with English JSON to every 403; the page
  shows its own German message as before. aj's own permission refusals stay 403.
- **m3:** "whose data" of the access log is stored machine-readable (`class 5a`, `user s5a1`,
  `all visible users (default-school)`) and shown in German.
- **m4:** a state-changing request (every query of the view is a POST) without `Origin` and
  without `Referer` is refused; browsers send at least one of them for these requests.

**Addendum 6 (2026-11-25, cold recheck of cd05f65, section "Nachprüfung cd05f65"):**
- **m1 (regression):** the page took only a 403 as "not in your classes"; with the WebUI's 404
  it showed two toasts and an empty student page. It now recognises the refusal by its error
  `scope` (404 or 403) and shows its inline message.
- **N1, update-all never downgrades:** the package's postinst runs `update-all` onto
  `DEFAULT_IMAGE`. While that pin still names an older image (the log rotation build, without
  the filter and activity labels), every upgrade moved the instances onto it and turned the
  category filter and the activity log off without a word. `update-all` now inspects the target
  image first and keeps an instance on its image when the target is older (`Created`), has an
  older capability label, lacks the category filter while the instance has categories or
  SafeSearch on, or lacks the activity log while it is on; the result says so (`kept`, reason),
  the audit log warns, `lmnsquid update-all` exits 1 and the postinst shows "kept on its image"
  in the apt output, the WebUI warns. An explicit `lmnsquid update NAME IMAGE` is still applied
  (the administrator's decision). The pin itself stays a release step (RELEASE.md): it comes
  before the tag. `feat/filter-categories` has the same pin and the same postinst step, so a
  build of that branch has the same problem; this branch fixes it in the updater.
- **N2, switching on raced the collector:** the spool exists ~10 s before the definition says
  "on" (the container is replaced first, ADR-023 addendum on A1); a collector run in between took
  the definition's "off" and removed the empty spool, and Docker then created the missing mount
  source as root (squid could not write, every collector run and every `update` failed). The
  control plane now holds the collector's lock while it switches the log (a busy collector is
  waited for up to 120 s, else 409 `busy`), so a run sees only confirmed states; the spool is
  repaired on every start, restart, update and reconcile (a spool that is not the control
  plane's is removed or put aside and created again; a running container is restarted so its
  mount sees the new directory); the overview reports `spool_ok` and `last_data`, and the WebUI
  says "An, aber keine Daten seit …" (nothing for 24 hours, or for an hour after switching on)
  or that the spool is missing.
- **N3/N4, quarantine:** under the unit, spool and data directory are separate mounts; moving
  a file into the data directory's quarantine was a copy, which failed for a file the collector
  cannot read (the counter started again), or left a copy behind when the source could not be
  removed. The quarantine is beside the spools now (`<spool>/.quarantine/<instance>/`, same
  filesystem, an atomic rename that needs no read access); a failed move keeps the counter; a
  file stored completely is never a failed attempt, even when it cannot be removed (the ledger
  skips it next time). Quarantined files of the earlier location are still listed and deleted.
- **m5:** the action column of "Filter per school" stays in view (sticky) when the table
  scrolls sideways.

**Addendum 7 (2026-11-26, Kevin: scope "own classes" = a + b):** a teacher sees only the
classes they are a member or admin of, **no projects** any more, also when they are in one: no
project tile, a project's members answer like any group outside the scope (404 `scope` in the
WebUI), and a student reached only through a project is outside the scope (day, timeline,
search, users). School and global administrators keep their view, projects included. Every
access stays audited as before; no further allowlist (decision a). Why: a project is often
school-wide or voluntary and joined by any teacher; its members are not "the teacher's
students" the way a class is. Supersedes the project rule of the scope paragraph above.

### ADR-024 — edulution plugin as a third binary package: container behind Traefik, own connections
**Status:** Proposed (2026-11-26, Kevin: task `work/tasks/squid-edulution.md`, decisions 1–3;
hub defaults 4–9). **Decision:** everything the WebUI plugin does is also offered in edulution
(2.3.117), as the binary package `linuxmuster-squid-edulution` (Architecture: all, same source,
same version) for the edulution host, plus a container image built like the squid image.
**Architecture:** one container `edulution-plugin-lmn-squid` (Ubuntu 24.04 by digest, Python
venv only from the hashed `edulution/requirements.lock`: paramiko, ldap3, PyYAML; user 10001,
read-only root, no capabilities, `no-new-privileges`, an init) in its own compose project
`/srv/docker/edulution-plugin-lmn-squid`, attached to `edulution-ui_default` as an external
network, **no `ports:`**. Traefik reaches it through the file
`data/traefik/config/plugin-lmn-squid.yml` (router `PathPrefix(/plugin/lmn-squid/)`, middlewares
`edulution-keycloak-auth@file` and a stripPrefix); the file name is no app name (edulution
deletes `<app>.yml` when an app's proxy setting is empty). Two apps of type `frame` (`/edu-api/
appconfig`, created and updated by `linuxmuster-squid-edulution register` with a global
administrator's login, removed by `unregister`): **Squid-Proxy** (`/plugin/lmn-squid/manage/`,
access group `role-globaladministrator`) and **Internetnutzung** (`…/activity/`, global and school
administrators, teachers). The tiles only decide who sees a tile; every request is checked on the
server. **Shared code instead of a copy:** the management routes moved from the WebUI's
`views.py` into `webui/lmn_squid/manage_core.py` (one route table, a test keeps the aj endpoints
and the table in step); the activity view is `activity_core.ActivityService` as in the WebUI's
bridge; setup and keytab are `sshsetup`'s steps with an injectable keytab maker and TLS client
list; jobs, connections and the pinned client are the same modules. `edulution/build_app.py`
copies exactly these modules (with an `__init__` of their own, without aj) into the image and
into the tests. **Data path:** the container has its **own** connections (pinned TLS, bearer
token) to the control planes, in its volume (`connections.yml`, `settings.json`, 0600, user
10001); nothing new on the DC. The control plane has one token (ADR-018): the WebUI and the
edulution plugin share it, each in its own file; the proxy's TLS allowlist names both hosts (the
setup from either side now keeps the clients already allowed, `sshsetup.tls_script`). Rotating
the token means updating both connections.
**Identity:** `X-Auth-User` from the forwardAuth middleware (Traefik overwrites a header the
browser sends); because other containers on `edulution-ui_default` could reach the plugin
directly with any header, the request must also carry the person's edulution token (cookie
`authToken` or `Authorization: Bearer`), which the plugin checks itself with the middleware's own
probe `GET http://edu-api:3000/edu-api/auth/verify` (cached 30 s by the token's hash); the user it
names must equal the header, else 401. That probe also gives the session's groups. `root` is
refused (the shared scope code treats `root` as the WebUI's superuser).
**Roles:** management = the session's group `role-globaladministrator` **and**, once the
directory is set up, `sophomorixRole` globaladministrator in the AD (the AD wins; the group alone
only lets a global administrator reach the settings to set the directory up). Activity view =
`sophomorixRole` from the AD in globaladministrator, schooladministrator, teacher (the WebUI's
permission `lm:squid:activity`), else 403 before any proxy is asked; scope refusals are 404 as in
the WebUI (m1). **Scope source: LDAPS to the AD, not `/edu-api/lmn-api`.** The scope is
`activity_scope.scope_for` unchanged, fed by `LdapsDirectory`, which reads the attributes
linuxmusterTools reads (person by `sAMAccountName`; users below `OU=<school>,OU=SCHOOLS`;
classes and projects from `memberOf` by linuxmusterTools' `extract_schoolclasses`/
`extract_projects` rules; a project's `sophomorixMemberGroups`/`sophomorixAdminGroups`). Teachers see
no projects (ADR-023 addendum 7); the rule lives in the shared `scope_for`, so edulution has it
too (tested on both sides).
Why not lmn-api with the user's token: it works only while edulution holds the person's
linuxmuster password (409 `LmnApiCredentialMissing` otherwise), `school-classes` lists the whole
school, there is no endpoint for "all users of a school with their classes" for a school
administrator, its answers are not versioned (ANLEITUNG §8), and the scope would be a second
implementation that could drift from the WebUI's. LDAPS gives the same code path and the same
answers. **Price:** a read-only directory account stored in the plugin's volume (write-only in the
API, never sent back). edulution already holds one (`edulutionui-binduser`); `global-binduser`
works too; no new kind of trust. The server certificate is pinned (SHA-256, shown and confirmed
by the global administrator in the settings; a new LDAP URL needs a new confirmation); the bind
is sent only after the certificate matched; plain `ldap://` is refused.
**DC access (task decision 7): per action over SSH, nothing stored.** Precheck of a new proxy
host, keytab and disabling a service account need the DC (devices.csv, sam.ldb, samba-tool,
provision-keytab.sh). For each of these actions the global administrator fetches the DC's SSH
host key, compares and confirms its fingerprint (15 minutes; a read-only precheck may be followed
by the setup, a changing action uses the confirmation up) and gives an SSH login (root or a sudo
user) for this action only. The plugin then connects with exactly that key (`RejectPolicy`,
password only, no agent, no key files, as ADR-021), copies `dc_agent.py`, the **unchanged**
WebUI modules `keytab`, `precheck`, `sitefacts`, `runtime`, `client`, `connections` and
`provision-keytab.sh` into a root-only directory, runs one fixed action with `sudo -S python3 -I`
(arguments as base64 JSON; nothing from the browser is executed), reads one JSON line (a keytab
as base64, into memory) and removes the directory, the upload and the sudo credential. So the DC
runs the same checked steps as with the WebUI plugin; the keytab travels DC → plugin over SSH
and plugin → proxy over the pinned TLS connection. Passwords exist only in memory: the request
body is scrubbed after use, jobs get them on stdin (`jobs.spawn`), the job's progress file is
scrubbed (`Reporter.scrub`). Why not linuxmuster-api: it has no keytab, no samba-tool and no
devices.csv precheck; why not a stored key or a service on the DC: a permanent root path from
the edulution host to the DC is exactly what decision 7 rules out.
**CSRF:** edulution's `authToken` cookie is `SameSite=None`; every state-changing request needs
`Content-Type: application/json` and an `Origin` (else `Referer`) equal to the origin the
request came in on (`X-Forwarded-Proto` + host), none at all is refused (m4).
**Frontend (revised 2026-11-26, Kevin: "ich will es im ui style"):** React + TypeScript with
edulution's own component library `@edulution-io/ui-kit` 2.3.117 (the version edulution 2.3.117
ships, its Tailwind preset and theme, Lato bundled), built by the ADR-015 addendum's Node stage
into static files; same `data-test` hooks and API as the first, vanilla version, so the browser
walk is unchanged. CSP: `script-src 'self'`; `style-src 'self' 'nonce-…'` with a fresh nonce per
page answer, for the `<style>` elements Radix' scroll lock inserts (`get-nonce`); no inline
script, no external resource. Licence: the built pages combine GPL-3.0-or-later code with the
AGPL-3.0-or-later ui-kit (GPLv3 §13); users of the pages over the network are offered the
source (this public repository; README, debian/copyright). First version (until c3b1347):
plain ES2020 modules without a build, replaced. **Contrast (cold check ui-kit MA1):** every text reaches WCAG AA in both
themes. edulution's status colours are made for its dark theme (green on light 1.2:1) and white on
its primary blue is 4.24:1, so the pages use theme-specific status and link shades
(`--lmn-ok/warn/bad/link`), a primary one step darker (`0 112 173`, white 5.4:1) and dark text on
the green button; the walk checks it. **The ui-kit's `LICENSE_EXCEPTIONS.md` (cold check ui-kit m2; described here,
Kevin decides):** besides the AGPL text, the ui-kit 2.3.117 ships branding conditions of Digitale
Schule Innovationsberatung GmbH: the name *edulution*, its logos and trademarks are DSI's; whoever
redistributes, modifies or derives from *this software* must keep its original branding, logo and
name and must not change or remove them in a way that misrepresents its origin; the name or
branding must not be used in *unrelated* projects, products or services without DSI's
authorisation; a modified version with other branding needs DSI's prior written approval
(info@edulution.io). How it meets this plugin: the ui-kit is bundled unmodified (its package name,
licence files and these conditions travel with it in THIRD-PARTY-LICENSES.txt); the plugin uses no
edulution logo (its tile icons and page icons are its own); it names *edulution* only to say what
it is for (the package `linuxmuster-squid-edulution`, "edulution plugin" in texts, the footer line
naming the ui-kit) and is itself a plugin for edulution, i.e. not an unrelated product. Open
questions for Kevin: whether the package name and descriptions count as an authorised or
descriptive use or need DSI's consent; and how these conditions relate to AGPL-3.0 section 7, under
which a recipient may remove "further restrictions" (whether they are such, or permitted
trademark terms under section 7(e), is a legal question, not answered here).
**Stability over edulution updates (ANLEITUNG §8):** the plugin relies on the middleware file
(`# version: v1.0`), the headers, the cookie and the endpoints `auth/verify`, `auth`,
`appconfig`, `groups`, `health/version`; nothing in MongoDB, no edulution container is changed.
`doctor` checks the edulution version (warns outside `tested-versions`), the middleware's
version line, the route file, container, health, network, that no port is published, the route
(401 without login, 200 with), and the tiles.
**Packaging:** the image is not in the .deb (built with `edulution/build-image.sh` from the
linuxmuster-squid .deb of the same build; a release attaches it as
`linuxmuster-squid-edulution-image_<version>.tar.gz` next to the three packages, built and smoked
by the install-smoke job of `ci.yml`/`release.yml`; loaded with `docker load`, later a registry); the package's postinst runs `up` when
the image is there (else it says what to do), prerm `remove` runs `down` (container and route),
postrm `purge` deletes the volume, the project directory and the command's configuration. The
tiles need a login and are removed with `unregister` before removing the package (the prerm
reminds). The setup assistant installs the linuxmuster-squid .deb bundled in the image from the
same build, as the WebUI plugin does.
**Lab (2026-11-26, edulution 2.3.117 on VM 1100, bound to lmn-test only):** package install with and
without the image loaded, `register` twice, `doctor`; settings with `edulutionui-binduser` and
the pinned DC certificate (61 users, 2 schools); its own connection to lmnt-sqc (shared token,
allowlist DC + edulution host) while the WebUI plugin on lmn-test kept working; management
actions, activity switch, scope for every test account through real Keycloak tokens (students
403, a teacher without class sees nobody, another class 404); headless Chromium through the real
login form over every page and dialog, and both apps inside edulution's frame; a keytab job with
a DC login per action (KVNO 23 → 24, both instances healthy, Kerberos 200 afterwards, nothing left
on the DC); the setup assistant on a throwaway VM (all 12 steps, TLS allowlist with both hosts);
removing a connection with disabling the service account; package reinstall, remove, purge.
`docker compose up -d --force-recreate` of edulution's own stack (what its update script does,
without new images) left the plugin's container, network, route file and tiles intact; Keycloak
needed a second `up -d` on the 4-GB VM, as during the update of 2026-11-23. The official update
script itself was not run.
**The official update script, read (2026-11-26; not run: the agent's permission system refused
it twice, so the behaviour below comes from its source, sha256 de279777…2aee76, installer 2.2.4):**
it runs the installer image `ghcr.io/edulution-io/edulution-installer` (by digest) with only
`/srv/docker/edulution-ui/` mounted, which rewrites edulution's `docker-compose.yml` and
`edulution.env` (backups in `docker-compose-backups/`; local changes belong in
`docker-compose.override.yml`), and then runs `docker compose --project-directory
/srv/docker/edulution-ui pull` and `up -d` — no `down`, no network removal. The plugin's compose
project, volume and container are outside that directory; the route file
`data/traefik/config/plugin-lmn-squid.yml` is inside the mounted directory, so whether the installer
leaves it alone, and whether the tiles in MongoDB survive, is still to be tested with a snapshot.
**Amendment (2026-11-26, cold check `kalte-pruefung-edulution-2026-11-26.md`):**
- **M1, break-glass for the directory settings only.** The management checked the AD role on
  every request; with the AD unreadable (a renewed DC certificate against the old pin, a changed
  bind password, the DC down) every route answered 503, also the settings that repair it.
  Now, only while the AD cannot be read, the four settings routes (read, save, fetch the LDAPS
  certificate, test) accept the role group `role-globaladministrator` of the session, as
  edu-api's `auth/verify` confirms it for this person's token (never a header; CSRF, token and
  header comparison unchanged). Every other route stays 503 with a German hint where to repair
  it; the activity view stays closed (no role without the AD). `whoami` reports
  `directory_error` and the page opens the settings with that hint; `settings/test` answers
  `ok: false` with the reason instead of 503. Why not a fallback to the group for all routes:
  the AD role is the authority (the session group can be stale), and only the repair needs to
  work without it. Why no host command for the repair: the page can do it, and a command that
  writes the bind password into a container from the host adds a second path for a secret.
  Every use of the break-glass is logged (`break-glass`). Docker access to the volume stays the
  last resort (operations.md).
  **Limits (cold recheck, finding 1):** in break-glass only the configured directory host can
  be repaired: its pin, the bind password and its port. Another LDAP host (also for fetching a
  certificate), another DC, base DN or bind DN are refused (403 `breakglass`) until the AD answers
  again, because whoever chooses the directory chooses the roles. Residual risk: a session still
  in `role-globaladministrator` whose AD role was taken away can, during an AD outage, change the
  pin and password of the real DC; it gains nothing by that (the DC still decides the roles), and
  a wrong pin or password only prolongs the outage the next global administrator repairs.
- **G1:** the prerm of a remove keeps a copy of the command in
  `/var/lib/linuxmuster-squid-edulution/` (removed at purge), so `unregister` still works after
  `apt remove`. **G2:** `PROJECT_DIR` must be exactly `/srv/docker/edulution-plugin-*` or
  `/opt/edulution-plugin-*`, without `..` or a symlink, in the command and in the postrm (which
  falls back to the default otherwise). **G3:** with `--url` the command verifies the
  certificate (system CAs or `--cafile`; `--insecure` only explicitly); without `--url` it
  talks to Traefik on loopback as before. **G4:** purge also removes the plugin's images.
  **G5:** a keytab job uses one SSH session to the DC for the target check and the key; the
  route no longer checks the target itself (the job does, before anything changes in AD). A
  setup opens one session for the precheck when started and one in the job for the keytab.
  **Recheck, finding 3:** the keytab job logs in to the DC (SSH and `sudo true`) before
  anything else, in that same session, and records the result; the route waits for it (up to
  30 s) and answers a refused login at once with 409 `dc_auth` in German, as before G5, without
  a second login.

---

## Site facts to be verified (P0, enter with source/date)

- Real `REALM` + base DN/DC suffix of the target environment.
- Exact group DN (`ldbsearch '(sAMAccountName=teachers)' dn`), prefix rule confirmed.
- LDAP helper placeholder `%u` vs. `%v` (empirical).
- Subnet→school mapping; relationship to the existing OPNsense proxy (replace/parallel).

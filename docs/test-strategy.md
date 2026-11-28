<!--
SPDX-FileCopyrightText: Kevin Stenzel
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Test Strategy — linuxmuster-squid

Two tiers. The **fast tier** runs locally/in CI; the **heavy tier** (Docker +
Kerberos) runs on a **Linux host with Docker**. Aggregator:
`bash scripts/tests/run.sh [lint|unit|quick|e2e|all]` — summary
`N passed, M failed, K skipped`, every step dep-gated. Skipped is not passed: exit 0 only
without failures and skips, exit 1 on a failure, exit 3 when a step was skipped (a missing
tool, `e2e` without permission), and the last line names what failed and every step that was
not checked (skipped, or not run because the lock gate failed); `LMNSQUID_ALLOW_SKIP=1` accepts
skips on purpose (exit 0, the last line still names them). run.sh runs in the allowlisted
environment of `packaging/clean-env.sh`: its tools come from `.venv/bin` or the system, never
from the caller's PATH.
`e2e`/`all` refuse to run without `LMNSQUID_ALLOW_REAL=1`.

## Fast tier (everywhere)

- **Python:** `ruff check`, `ruff format --check`, `mypy`, `pytest`
  (control-plane logic, API handlers with the httpx TestClient, CLI client). CI runs them
  against the locked dependency versions the `.deb` ships (`controlplane/requirements.lock`).
- **WebUI plugin (`pytest -q webui/tests`, `mypy` on `webui/`):** the plugin against
  stand-ins of the WebUI's `aj`/`jadi` modules (`webui/tests/conftest.py`, modelled on aj
  2.2.17): every endpoint authorized and global-admin-only, other roles 403 on every endpoint
  (also with the permission granted by hand), tokens never in an answer, connection file
  0600/atomic, unknown connection 404; and against real control planes (the lmnsquid app with
  the fake Docker service) on a TLS listener with a self-signed certificate: two connections
  with one down (fast 502, the other answers), wrong fingerprint sends nothing, no pin = CA
  check fails for a self-signed certificate, wrong token 502 (never 401), the whole lifecycle,
  both lists, bad instance names/domains never reach the API. The build script: bundle order,
  ES2015 refused, PO parsing, every text translated to German, `node --check` when node is
  present. The control plane's TLS listener (`controlplane/tests/test_tls.py`): refused binds
  and files, the unchanged start without TLS settings, allowlist, fingerprint = `openssl`,
  both real listeners. Package: `scripts/tests/webui_deb_smoke.sh` (CI install-smoke)
  installs the plugin package without linuxmuster-webui7 next to recording stand-ins of
  `merge-permissions.py`/`sophomorix-ui`. The WebUI itself (menu, 403 in a real session, LDAP
  permissions) needs the lab.
- **Setup and keytab from the WebUI (`webui/tests/test_precheck.py`, `test_setup.py`,
  `test_setup_views.py`, `controlplane/tests/test_secrets.py`):** every abort condition of the
  read-only precheck (devices.csv row missing/double/mismatched, role with computer account or
  unknown, no A/PTR, computer account, foreign HTTP/ or host/ SPN, target is the DC, already a
  connection, bad input); the SSH setup against a fake paramiko and a real control plane on TLS
  (RejectPolicy with the confirmed key, no agent/key files, password only on sudo's stdin and
  never in a command or the job file, bundled .deb with sha256, keytab through
  `PUT /v1/secrets`, wrong OS / wrong sudo password / rejected host key / bad payload stop
  early); the job runner bootstraps without the WebUI; the endpoints refuse an unconfirmed or
  different host key and a failed precheck; the secrets endpoint is write-only. The real
  end-to-end run on a fresh VM is a lab test.
- **Hardening of setup, jobs and keytab (`webui/tests/test_jobs.py`, `test_remote.py`,
  `test_csrf.py`, `test_connections.py`; `controlplane/tests/test_tls.py`, `test_secrets.py`):**
  a runner killed with SIGKILL is reported as aborted, SIGTERM and the time limit end a job
  cleanly, a runner that cannot start leaves a failed job, the systemd-run command line, one
  lock per host shared by setup and keytab (the 409 names the running job), clean-up of
  `.json`/`.log`/`.lock`; the remote scripts run for real under `/bin/sh` with stubbed apt,
  dpkg, docker, systemctl, cloud-init (working Docker untouched, apt lists lock retried,
  `--no-remove`, interrupted dpkg finished, TLS step shows the journal), detached steps (wait,
  failure, lost unit, timeout), the sudo password cannot reach the script's stdin, missing exit
  status and SFTP timeouts, pre-release version comparison, allowlist 403 apart from a bad
  token; keytab rotation flags, foreign/privileged accounts refused, health-gated restarts one
  by one, a keytab job does not undo a concurrent edit, disabling the account on remove;
  cross-site requests (text/plain, foreign/`null` Origin, foreign Referer) refused on every
  state-changing endpoint; a YAML error, one bad entry, the format version; the control plane
  keeps its loopback API when the TLS listener cannot bind, and the secret size limit holds
  while reading. `provision_keytab_smoke.sh` case I (rotation, KVNOs) needs the e2e Samba DC.
- **Lock files:** `bash packaging/lock-deps.sh --gate`, the first step of the fast tier and of
  every package build (`packaging/build-venv.sh`), before anything from a lock is installed
  anywhere: every line is one uv writes; `packaging/requirements-uv.lock` pins uv and nothing
  else, with hashes PyPI publishes and older than 7 days (standard library only); with that
  uv, installed into a venv of its own and run by absolute path, every hash of the three locks
  is one PyPI publishes for exactly that `name==version`, the pins are exactly the closure of
  `controlplane/pyproject.toml` and the `.in` files within the 7-day cutoff, every pin has a
  CPython 3.12 manylinux x86_64 wheel, and the header is the canonical command. No program,
  interpreter or `bin/` of a venv filled from a lock runs or is on PATH before that, also when
  started from a developer's venv (`/usr/bin/python3 -I`; the gate restarts itself under
  `env -i` through `/bin/bash -p` with the allowlist of `packaging/clean-env.sh`, which names it
  and what ran before the restart). After installing, the build venv must be exactly the build lock plus ensurepip's pip
  and the shipped venv exactly the lock plus lmnsquid, every line `name==version`
  (`--verify-freeze`).
  `bash scripts/tests/lock_gates.sh` keeps the manipulations of the cold verifications
  rejected for good, each for its own reason: an indented `name @ url#sha256=` line,
  `--extra-index-url`, a pin's hashes removed, a changed hash (the wheel's and the sdist's),
  an extra pin with valid hashes, a pin without hash, in the locks where it matters; for the
  uv lock an extra pin, a changed hash, a foreign package and a uv younger than 7 days; and
  the K1 wheel, with its own `diff`, `comm`, `sort`, `awk`, `grep`, `cut`, `cp`, `python3`,
  `uv`, `pip` and 34 more tools in `bin/` (each checked to be installed executable and to run)
  and a marker-writing `.pth`, "published" with its real hash by a local PEP 691 index (the
  copy's gate asks that index: one line of `lock-deps.sh` changed, nothing in the environment),
  in the build lock alone and in both locks: only the closure check can stop it, and nothing of
  it may run (no marker). The same wheel as an activated venv of the caller (PATH,
  `VIRTUAL_ENV`, `CONDA_PREFIX`, `UV_PYTHON`, a `PYTHONPATH` with its own `venv` module, exported
  functions named like the tools and like builtins: `compgen`, `unset`, `export`, `set`,
  `shopt`, `.`, `builtin`, `exec`, `dirname`; a makefile in `MAKEFILES`, `TAR_OPTIONS` with a
  checkpoint action, `PERL5OPT` with a module of its own) and as `.venv/` in the checkout: the gate still rejects a real extra pin and passes the committed
  locks without a marker, `run.sh quick` stops at the gate before any `.venv` tool runs; the
  counter-proof (the gate without its restart under the allowlist) sees the wheel's tools
  run. `--verify-freeze` must reject a direct-URL, editable, extra, missing or re-versioned
  package. CI also runs `lock_gates.sh --build`: every lock case through `make deb`, also from
  the poisoned shell, which must stop in the gate before any venv of the build exists, without
  a .deb and without a marker; its counter-proof (the gate switched off in the build) sees the
  wheel's `bin/pip` run.
- **`make deb`:** `scripts/tests/make_deb.sh` (CI, as root in the build image): a git worktree
  of a repository owned by another user, with umask-002 modes, a lost x bit, secrets, venvs and
  junk, and git configuration that runs programs (fsmonitor, filters, textconv, hooks), built
  from the poisoned shell (also functions named like the builtins, `builtin` and `exec` among
  them, a makefile in `MAKEFILES`, `DEST=/opt/caller-override` for the makes of `debian/rules`
  in `MAKEOVERRIDES`, `TAR_OPTIONS` with a checkpoint action, `SHELLOPTS=noexec`), gives
  byte-for-byte the `.deb`, `.dsc` and source tarball of the package job; the tarball holds
  exactly the tracked files (without `.github/`, `.claude/`, `.gitignore`) with git's modes,
  and nothing of the traps or the shell ran (counter-proof: `git status` there does run them).
  A dirty tree (modified, deleted, staged, new) is built as it is and named in a warning with
  the version; a tracked symlink stays a symlink; a worktree
  whose repository is not reachable, or whose repository names another working tree, stops the
  build and writes nothing; a tree without `.git` is built as it is.
- **Shell:** `shellcheck` for `image/*.sh`, `scripts/**`.
- **Squid config:** `squid -k parse` against rendered templates (in the container;
  green only with `squid-openssl` once `ssl_bump` is active).

## Heavy tier — Kerberos E2E (Docker)

docker-compose stack: `samba-dc` + `squid` + `origin` + `test-client` (details in
the `/test` skill), on the fixed network `10.228.0.0/24`: outside Docker's default address
pools (`172.17–31.0.0/16`, `192.168.0.0/16`), which other compose projects on the same host take
one after the other, so the stack does not fail with "Pool overlaps". `run.sh e2e` (and `all`) also runs the admin-script smokes against the
same Samba DC image: `provision_keytab_smoke.sh` (SPN/alias conflicts, idempotence, fail-closed
cases) and `discover_ad_facts_smoke.sh` (groups, realm from the DC, templates). Not in GitHub
CI: the heavy tier stays out of it (`ci.yml` header), and a new job would be a new required
check of the `main` ruleset. **Core proof** (P1), assertions on `%{http_code}`:

| Case | Action | Expectation |
|---|---|---|
| Teacher allowed | `kinit teacher1`; via teacher instance | **200** |
| Student denied (authN ok, authZ fail) | `kinit student1`; via teacher instance | **403** (not 407) |
| Blocked domain (HTTP) | Teacher → entry from `blocked.domains` | **403** |
| Blocked domain (HTTPS) | Teacher → CONNECT to a blocked name | **not 200** behind the tunnel (`curl -k`): squid answers the CONNECT itself and serves its 403 inside TLS with the throwaway certificate (the noauth case asserts `200 403`; the certificate itself is not asserted, it was checked by hand in the lab) |
| No ticket | `kdestroy`; request | **407** |

The 403-vs-407 split is the actual proof (authenticated-but-unauthorized
vs. not-authenticated). The compose stack bind-mounts `deploy/e2e/blocked.domains` (and the
directories `deploy/e2e/lists-noauth/`, `deploy/e2e/lists-legacy/` for the noauth cases); the
**product path** (`lmnsquid blocklist <name> add … && … reload` on a managed instance →
403) is proven against a real domain in the lab (7.3.1 campaign fix) and is part of the
acceptance list in `deployment-gpo.md`.

## Heavy tier — the WebUI plugin in the real WebUI core (Docker)

`scripts/tests/webui_ajenti_it.sh` (in `run.sh e2e`/`all` when the hub's upstream checkouts are
there; image `scripts/tests/webui_ajenti_it/Dockerfile`): aj 2.2.16 and ajenti.plugin.core 0.116
(the lab's versions) in a venv like `/opt/linuxmuster`, the real upstream `lmn_common` and
`linuxmusterTools` exported from `upstream/linuxmuster-webui7` and `upstream/linuxmuster-tools`
at `lmn73` (`sophomorix.ini` from sophomorix4), a test authentication provider that demotes
workers like lmn_auth (administrators root, teacher and student with their own UIDs), the bridge
(root, fixed directory), a real control plane with activity data, the connection file 0600 root.
Checks: load order (lmn_common before lmn_squid); `GET /api/core/sidebar` for global admin,
school admin, teacher and student (200; *Internetnutzung* under *Klassenzimmer*, not for the
student); the view's endpoints in the forked gevent workers, three times in a row; teacher scope
(own class yes, other class 403, export 403, management 403); school admin lists and export;
student 403; then the bridge directly from processes running as the teacher, the student,
`nobody` and root (`SO_PEERCRED`: claiming another identity 403, students and unknown accounts
403). `webui_ajenti_it.sh broken` makes lmn_common fail at import: the sidebar still builds, the
entry goes under *Software*. Against 54448dc the test fails with the lab's A5 (sidebar 500), A6
("operation on destroyed loop" from the second request on) and A7 (teacher 409, config not
readable) — evidence in the hub, `work/linuxmuster-squid/lab-activity-2026-11-25/runde3-it/`.
Then the same container runs the real `ajenti-panel` (the flags of linuxmuster-webui, the real
core, lmn_common and plugin bundles) and `browser.py` drives headless Chromium (Playwright)
through every page of the plugin as global admin, school admin, teacher and student: the
management page (servers, both internet-use sections, the instance page with all eight tabs and
all thirteen dialogs, opened through the controller's own functions, nothing confirmed), the
internet use page (start, class with its blocked attempts, domains, "who was on", teachers on,
the student's day, school hours, a domain, the previous day, another class's student) and the
refusals. A step fails on a console error, an uncaught page error, an Angular bootstrap failure
or digest loop, Ajenti's "Server error occured" dialog, any 5xx and any 4xx the role does not
expect; some steps also need their data on the page. `LMNSQUID_IT_OUT=<dir>` keeps screenshots of
failed steps. Against e77bf1e it fails with the lab's B2 (digest loop on the management page). It also opens a person
outside the scope for every role and requires the page's own message without a toast (cold
recheck m1), and checks that the row buttons of "Filter per school" stay inside the visible area
with a long server name (m5).
Not covered: real AD/LDAP (fixed directory in the bridge); the lab recheck does that.
`scripts/tests/webui_bridge_systemd.sh <linuxmuster-squid-webui .deb>` (by hand after `make deb`)
installs the built package in a container with systemd as PID 1, with the real linuxmusterTools
(lmn73), samba's `net` and an OpenLDAP stand-in of the AD (`webui_bridge_systemd/`: LDAPS on
localhost:636 with a trusted certificate, the bind DN and password linuxmusterTools uses, a
sophomorix-like tree, a school with custom_fields.yml). Real requests go through the installed
unit: linuxmusterTools opens the WebUI's config.yml with its own loader (which chmods it, lab B3)
and reads the scope of a school admin and of a teacher (by UID) and a class; a connection added
to the plugin's config.yml by rename is used by the running bridge (same PID); with the AD
stopped, a German 503 logged with UID and identity. Also: linuxmusterTools is imported by `systemd-run` with exactly the
`[Service]` sandbox options of the shipped unit (lab B1: `net conf list` needs netlink), a bridge
request reaches the LDAP step (503 "directory" in German, logged with UID and identity); the socket enabled and active
(0666), the service started by the first connection (socket activation, root), `SO_PEERCRED`
through the systemd-passed socket (a local user claiming another identity: 403), no traceback
reinstall keeps it working; remove, purge and a downgrade to a build without the bridge leave
nothing listening, no dangling symlink and no enable state. Against e77bf1e: red (B1 and the
leftovers of the lab's rollback).

## The edulution plugin (ADR-024)

Fast tier, `pytest -q edulution/tests` (apart from `webui/tests`: both import `lmn_squid`), on the
module set the image ships (`edulution/build_app.py` into a temporary directory): the real HTTP
server on a port, a real control plane (FastAPI app, fake Docker, TLS listener, pinned), a fake
directory with linuxmusterTools' shapes and a fake `auth/verify`. Identity (no `X-Auth-User` 401,
a header without or with another person's token 401, `root` 401, Bearer and cookie, the
verification cached), roles (management for global admins only, the AD role wins over a stale
session group), CSRF (text/plain 415, foreign Origin/Referer 403, none 403, also for the
activity queries), the settings password write-only and the file 0600, a confirmed DC host key
per action, the management routes end to end against the control plane (connections,
instances, lists, filter, bulk, lifecycle, logs, activity switch with the checked identity as
`ack_by`), the activity scope for every role (teacher: own classes only, never a project, also their own: 404 scope; another
class 404; school admin: the school; students 403), every answer searched for the proxy token;
LDAPS: a certificate that does not match the pin gets neither bind DN nor password, the right
one gets the bind; the DC agent with stubbed samba-tool (foreign account refused, root only);
the host command against an edu-api stand-in over HTTPS (`register` twice = POST then PUT,
keeps the position an admin set; `unregister`; `up`/`down`/`--purge` with a docker stub; `doctor`
names a missing route, a published port, a foreign network, a missing middleware version).
Cold check M1 (`test_breakglass.py`, the real `LdapsDirectory`): a pin mismatch, a refused bind (LDAP 49) and an unreachable DC each leave the four settings routes working for a global admin (repair saved), every other route 503 with the hint, the activity view 503, school admin, teacher and student 403, a header without or with another person's token 401, a foreign Origin 403; red against 7012201 (503 on the settings). Also: `register` with `--url` refuses an unverified certificate before sending the password, `PROJECT_DIR` validation in the command and the postrm, one SSH session per keytab job. Counter-checks (2026-11-26): removing the token/header comparison, the CSRF check, the activity
role gate or the management role check, leaking the token in the connection answer, or letting a
teacher see teachers turns the suite red (one to three failing tests each).

The pages (`edulution/frontend`, React + ui-kit): `scripts/tests/edulution_frontend.sh` (CI fast
tier and `run.sh e2e`) runs `npm ci --ignore-scripts`, `tsc` and two builds from fresh copies in
the pinned Node image of the Dockerfile and requires byte-identical output, no inline script or
style element, no external URL (in the pages and the CSS; in the JS bundles every URL must be on an
explicit allowlist: XML namespaces, React's error-decoder text, the source link, the form's
placeholder; an injected `fetch('https://evil.example/…')` turns it red), the third-party licence file with the ui-kit's AGPL entry and
`build-info.json`.

Package and image, `scripts/tests/edulution_deb_smoke.sh` (CI and release install-smoke, after
the image is built from the job's linuxmuster-squid .deb and saved as the release's tarball):
installed without edulution (the postinst succeeds and names the missing installation, nothing
starts), then next to an edulution stand-in (its directory with a compose file, the middleware
file, the network `edulution-ui_default`): `up` brings the container to healthy, read-only, all
capabilities dropped, no published port, on that network, with the route file verbatim; a
reinstall keeps it running; remove takes container and route and keeps the volume; purge removes
volume, image, configuration and project directory and leaves edulution's files alone.

Heavy tier, `scripts/tests/edulution_it.sh` (in `run.sh e2e`; Docker, `traefik:v3.7.19` and the
WebUI IT image): Traefik with the package's route file verbatim and the middleware as edulution
2.3.117 writes it, an edu-api stand-in for `auth/verify`, the plugin image built from the tree
and started with the package's compose file on a network named `edulution-ui_default`, an
OpenLDAP stand-in of the AD over LDAPS and a real control plane with activity data.
`api_checks.py`: no published port; 401 without a session, a forged `X-Auth-User` overwritten by
Traefik, the route only under `/plugin/lmn-squid/`; past Traefik (another container) the header
alone is 401; CSRF; the settings over the API with the pinned LDAPS certificate; the connection;
roles and scope with LDAP (teacher: class 5a, not their project p_robotik (404 scope), another class 404, only own
students' activity; students 403); the proxy's audit names the checked identity. `browser.py`:
headless Chromium (1366×768) through Traefik over every page, tab and dialog for global admin,
school admin, teacher, a teacher without classes and a student (dialogs must fit the window);
a console error, a page error, a 5xx or an unexpected 4xx fails the step. The plugin's log is
searched for tokens and passwords. After every step and with every dialog open, the walk measures the WCAG AA contrast of every
visible text (text colour against the composited background it sits on; 4.5:1, large text 3:1,
disabled controls exempt); the management walk runs in the dark and in the light theme
(`prefers-color-scheme`), the activity walks in one each. Against the colours of 29350a8 it
reported 69 failing steps (status tags 1.5:1 and danger tags 2.2:1 in light, white on edulution's
primary 4.24:1). `edulution_it.sh broken` appends a throwing line to the page
script: it must fail (it does: every role's first page). Lab mode of `browser.py`: `EDU_URL`,
`EDU_PASSWORD` log in through edulution's real login form.

## Collector memory (systemd user manager)

`scripts/tests/activity_memory.sh [MiB]` (default 200): one spool file of that size (2000 users,
3000 domains, 6 hours) is collected by `systemd-run --user` with the `MemoryMax` of
`linuxmuster-squid-activity.service` and no swap, in a directory on disk (a tmpfs would charge the
day files to the unit's memory); it must finish and count every line. The fast tier has
`controlplane/tests/test_activity_stream.py`: chunks give what the whole file gives (side lines
across chunk boundaries), a run cut short counts nothing twice, a failing file stops neither the
other files nor the other instance and goes to quarantine, peak RSS of a 24-MiB file under 96 MiB.

## Negative/security catalog (grows per phase; part of the DoD)

- **P1:** no ticket→407; student→403; SPN mismatch/FQDN-as-IP → no 200.
- **P2:** blocked HTTPS domain: CONNECT host blocked → squid's 403 inside TLS (untrusted
  throwaway certificate), blocked SNI → TLS handshake terminated; never 200,
  **without** client CA; allowed→200; behavior on missing SNI defined.
- **P3:** teacher of school A via school-B instance→403; prefixed group names take effect;
  subnet scope takes effect.
- **P4:** API without token→401, wrong token→403; invalid instance definition
  rejected; reconcile idempotent (matching container untouched); one instance failing to
  come up does not block the others (`failed` list) and the previous container is kept.
- **P5:** update to a broken image→auto-rollback, service stays available;
  `rollback` deterministic.
- **P9:** `.deb` install→systemd `active`, API/CLI smoke; package upgrade/rollback;
  the same `.deb` configured 30 times in a row (`scripts/tests/install_loop.sh`, CI
  install-smoke: 15× purge + fresh install, 15× reinstall/`dpkg-reconfigure`, stop at the
  first failure) — an intermittent postinst race (7.3.1–7.3.3) passed single installs;
  none of these configures prints the change log warning; then a change log git cannot read
  (`.git/HEAD` destroyed): `dpkg-reconfigure` succeeds, prints the postinst's warning with the
  failed step and the repository, the package stays `ii` and the service as enabled/active as
  before, and once `HEAD` is back the next configure commits again without a warning;
  upgrade over a release with root-owned files in the change log repository → handed
  back to `lmnsquid`, history kept; a service the admin disabled (`systemctl disable
  --now`) before the upgrade from the release stays disabled and stopped across two upgrades
  in a row, with the "instances not updated" line in the apt output (CI upgrade-smoke).
- **Domains without proxy auth (ADR-016)** (E2E, instance `squid-noauth` with the list
  directory mounted like the control plane, `school_net` = the test client only): listed
  domain and subdomain without ticket → 200, HTTPS → tunnel + TLS; unlisted → 407 (HTTP and
  CONNECT); listed **and** blocked → 403 (HTTP; HTTPS: squid's 403 inside TLS); CONNECT to a
  listed name with a foreign SNI, a blocked SNI or **no** SNI → TLS cut (openssl s_client);
  IP-literal URL whose address maps back to a listed name → 407 (`dstdomain -n`); request from
  outside `school_net` → 407 (HTTP and CONNECT, squidclient from another container); with a
  ticket the 200/403/407 matrix is unchanged on that instance. Empty list (`squid`) and a list
  directory without `noauth.domains` (`squid2`, as an older control plane mounts it) → 407 as
  before, the latter logs a notice. The image from before ADR-016 (`squid-old`, the digest
  7.3.7 pins, a constant that does not follow `DEFAULT_IMAGE`) next to a directory with
  `noauth.domains`: unchanged
  (407 without ticket, 200/403 with). Counter-runs: without `-n` the IP-literal case and
  without the SNI rule the foreign-SNI case fail. `cp-docker-it` (real DockerService): both
  list files exist before the container starts, the new image reads the noauth list and
  reloads, the image from before ADR-016 is healthy with it and `noauth_active` is false. Unit: name
  normalization (IDNA, leading dot, invalid names; IP literals as dotted, short, hex, dotted hex
  (`0x7f.0x1`, `1.2.3.0x4`), octal, decimal
  and IPv6 forms and single labels refused for noauth, accepted for the blocklist; E2E: such
  hand-written lines ignored and logged, `http://<ip>/` → 407), unsafe instance names, API 401/403 without
  or with a wrong token, 404/422, reload 409 when the container ignores the list or is stopped,
  CLI and `--help` warnings.
- **Python and the image agree:** `controlplane/tests/test_lists_sync.py` runs
  `image/lists-sync.sh` itself (sh + awk) and `normalize_noauth_domain` on the same cases (every
  IPv4 notation, IPv6, single labels, valid names with numeric or hex-looking labels) and
  requires the same verdict; the covered-entry rule likewise against `uncovered()`.
- **Category filter (ADR-022):** `test_catalog.py` (every list format and the normalisation incl.
  TLD lists, UT1 archive mapping, the packaged configuration: categories, variants with one
  default, warnings on strict levels, excluded UT1 categories, profiles, licences; only needed
  sources downloaded; streaming build under a memory bound via tracemalloc, `min_entries`, shrink
  per source with fallback to the last good download (the rest is built; problems with "since";
  a source that never had data is left out and its youth category fails closed; unused sources
  leave catalog and cache), atomic publish keeping one previous, the update run with its fallbacks, lock,
  status with variants/sources/counts, conditional GET / 304 / cached download, http redirect
  refused), `test_filterdecision.py` (rule order, variants choose the sources, own categories,
  schedules in local time, fail-closed, broken `filter.json`, ignored `exam` keys of an older
  build, image copy identical), `test_filter_helper.py` (the image's helper as squid runs it:
  channel ids, files changing underneath incl. own lists, catalog swap, fail-closed, Latin-1
  message, rate), `test_filter_api.py` and `test_cli.py` (settings, variants, missing sources start
  an update, own categories and sources with validation, apply/old image/stopped, exceptions,
  lookup, stats, catalog endpoints, profile preview, SafeSearch hosts with fallback),
  `test_lists_sync.py` (exceptions list, hosts file), webui (`test_control_plane.py`, bulk,
  permissions/CSRF lists incl. the own-list endpoints, node checks of groups, search, variants,
  profile preview, bulk diff, overview, own lists). Measured in the real image with squid 6.14
  (local Docker): block page with reason, notes in `filter.log` also for cached answers,
  reconfigure empties the helper cache, SafeSearch CONNECT to the VIP with a valid certificate,
  SNI terminate, fail-closed and catalog swap without reconfigure. **E2E** (`squid-filter`,
  squid7, a small real catalog made by `scripts/tests/make_test_catalog.py` with the production
  builder): category → 403 with the German block page and its reason, subdomain and second
  category, not listed → 200, exception beats the category, no ticket → 407, student → 403, a
  noauth domain in a category → 403 without ticket, HTTPS CONNECT to a category name → squid's 403
  inside TLS, SNI in a category behind an allowed CONNECT → cut (counter-check: SNI not listed →
  handshake); the variant of `ads` switched from light to pro (the other list's name blocked, the
  first one free again); an own category's list changed without reconfigure; fail-closed while
  the catalog is missing (exception still 200), back after it returns; `filter.log` holds day and
  category only; a search engine in `safesearch_block` refused with the SafeSearch text.
  Cold check 2026-11-24 adds: SafeSearch without an address blocks the engine and is reported,
  last addresses kept host-wide (`test_filter_api.py`); a source refused again with the same
  bytes builds nothing, the supplement of `nosafesearch` (`test_catalog.py`); a no-op
  `PUT …/filter` reloads and starts nothing, a refused source is not "missing", a removed own
  source leaves the problems at once, an image without the filter label is reported
  (`test_filter_api.py`, `test_docker_integration.py`); templates repeat only over stable
  collections and keep lines under lintian's 512 characters (`webui/tests/test_build.py`).
  `scripts/tests/postinst_catalog_smoke.sh` (in a throw-away ubuntu:24.04 container, recording
  systemctl): an upgrade starts the catalog unit without blocking, not with the timer disabled,
  not on a new installation, and a failed start does not fail the configure.
  Lab plan: `work/tasks/squid-filterkategorien.md`.
- **Activity log (ADR-023):** `controlplane/tests/test_activity.py` (line parser: realm stripped,
  `%40`, blocked by 403/TCP_DENIED/category, no user; broken and cut lines counted; collector:
  per-minute sums, a file collected twice counted once, restart between files, stale parts taken
  once under the finished file's name, split at local midnight, future lines, retention by whole
  day files and dropped old lines, spool mode 1733 never with a set-id bit (mocked, and run by
  `systemd-run --user` with the service's own restrictions incl. `RestrictSUIDSGID=yes`, which
  refuses the old 3733), purge, lock, one HTTPS visit = one request (squid 6.14's side lines),
  the empty spool of a disabled instance removed, day/blocked/drill-down queries, categories of
  allowed domains and the background flag; the image's UDP receiver as a
  process: finished files on time and on SIGTERM, mode 0644, lines dropped while 1 GiB waits,
  survives a missing directory; queries: scope by user list, partial and whole days, active now,
  hour and minute timeline, top domains with users and category, subdomain search with literal
  LIKE characters, CSV, limits, time budget, retention also before deletion),
  `test_activity_api.py` (off by default and no container change, old definitions load, switching
  on needs the confirmation, retention without replacement, switching off deletes on request,
  every query audited with person/scope/users before reading, unwritable audit log → 503, input
  checks, 401/403, the instance's deletion removes its activity data, PATCH cannot switch it on,
  spool mounted only while on and the fingerprint independent of retention), `test_cli.py`
  (`lmnsquid activity …`), `test_activity_api.py` round 2 (a failed switch-on changes nothing and
  names the cause, switching on again applies a missing log, the empty spool goes on switching
  off, the light overview, day query audited and 304 after the audit, blocked and drill-down,
  limit codes), webui `test_activity_views.py` (real control plane, fake AD shaped like
  linuxmusterTools: teacher sees only students of own classes, never a project (not in the
  overview, its members and a student reached only through it 404 scope, also for a teacher in
  the project), never a teacher of the same class, never another school, role groups ignored;
  out-of-scope group/user/school 403 before any proxy is asked; school administrator the whole
  school, export allowed, audit not; students/staff 403 also with the permission granted by hand;
  role from the AD not the session; global settings with the confirmation; a proxy that does not
  answer is named; CSRF; round 2: people search only in the scope and without proxy request,
  teachers of a class only on request for administrators, the day merged and revalidated, limits
  named as limits, export refused when a proxy cannot deliver, refused and empty-scope requests in
  the system log, a hanging proxy costs at most the deadline, `/scope` of 1000 users < 50 ms and
  < 20 KB), `test_permissions.py` (`lm:squid:activity` for the three roles only,
  management unchanged), node `webui/tests/js/activity_check.js` (the page from the query string and the requests each
  page makes, ranges in the proxies' zone from a browser in another zone, sessions, heat map,
  live delta, German numbers and times), `controller_check.js` (settings and audit in the
  management, the instance page and the unsaved-changes guard). **E2E** (`squid-filter` with `ACTIVITY_LOG_ENABLED=1`): the spool holds
  the Kerberos user, the domain, 403 and the category of a blocked request, no URL and no client
  address; the production collector turns it into a day file and empties the spool. Measured
  locally with squid 6.14: a killed receiver does not stop squid (the `daemon:` module did).
  Load: `scripts/tests/activity_load.py` (numbers in operations.md).
- **Lists squid 6 refuses** (`FATAL: Bungled`: a name covered by a listed parent before it,
  or the bare apex next to it), both lists: unit (`uncovered`, `add` keeps the parent and
  drops what it covers, a hand-edited file is cleaned on the next write), blocklist smoke
  (`blocklist-refresh.sh` drops `a.bad3.example` under `bad3.example`), E2E (`squid-noauth`
  mounts such hand-edited lists: starts, logs the ignored entries, reloads, comes back after a
  restart, blocked subdomain → 403), cp-docker-it (real DockerService: such lists written after
  the start → reload ok → restart → healthy; counter-check with an image whose `lists-sync.sh`
  only copies: the reload fails with `Bungled`).
- **Kerberos clock skew (ADR-017):** E2E with the tickets fetched at the true time and curl
  under libfaketime: client +0 → 200 at 300 s (`squid`) and at 5400 s (`squid-skew`); +60 min →
  407 at 300 s, 200 at 5400 s; +100 min → 407 at 5400 s (a client clock behind is not covered); the rendered
  `krb5.conf` carries `clockskew = 300` resp. `5400`; a container with 299, 7201 or `abc` stops
  with `FATAL` (exit 1). Unit (`test_clockskew.py`): 299/7201/non-numbers refused (model, POST,
  PATCH → 422 without touching the container, CLI exit 1), 300/5400/7200 accepted; env only off
  the default (the 7.3.8 env keys and the spec fingerprint unchanged at 300); kept by update,
  rollback after a failed update, rollback, update-all, reconcile; a hand-edited definition is
  picked up by reconcile/update, an invalid one skipped; the entrypoint check itself
  (`sh image/entrypoint.sh` up to a stubbed `mkdir`).
- **Log rotation (T13):** cp-docker-it (`test_log_rotation_*`, containers from the real
  DockerService, so with its `cap_drop ALL` + four caps, read-only rootfs, no-new-privileges and
  log volume): forced rotation moves the content completely into `access.log.1`, empties the
  log, squid writes on without NULs and the tailer follows; modes `640 proxy:proxy` kept;
  after six rotations exactly `access.log.1`, `.2.gz` (retention 2) and `cache.log.1..4.gz`;
  a volume as 7.3.9 left it (backlog, empty `.1`/`.1.gz`/`*.backup`, state from yesterday):
  the empty leftovers are removed and logged, a non-empty `*.backup` and an unrelated empty
  file stay, the first unforced run rotates the backlog byte-identical, the next compresses
  it; a rotation that fails logs exactly one `logrotate failed … first: error:` line. All three
  are red against the 7.3.9 image (`LMNSQUID_IT_IMAGE=<old image>`).
- **P10:** keytab perms; manager ACL not reachable externally; API bind ≠ 0.0.0.0;
  bypass/traversal; DC outage does not stall (ttl/grace).

## Rules

- **New/changed auth/filter/lifecycle journey ⇒ add an E2E case** (mandatory,
  part of "done").
- **Never claim "green" without a real run** — cite the `run.sh` summary; SKIP =
  "not verified".
- Assertions on plain-HTTP targets (proxy status visible inline in `%{http_code}`);
  for HTTPS CONNECT cases, mind the exit-code/header semantics.

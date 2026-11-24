# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Typer CLI — a thin client of the control-plane REST API (no direct Docker access)."""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx
import typer

from .config import load_settings
from .tls import fingerprint_sha256

app = typer.Typer(
    help="linuxmuster-squid control-plane CLI (thin REST client).",
    no_args_is_help=True,
)


def _get_client() -> httpx.Client:
    """Build an HTTP client for the API from settings (localhost, bearer token)."""
    settings = load_settings()
    headers = {"Authorization": f"Bearer {settings.api_token}"} if settings.api_token else {}
    # Only skip TLS verification for a loopback API (self-signed localhost); the token
    # is a full-privilege credential, so verify certs for any off-host api_url.
    loopback = any(s in settings.api_url for s in ("://127.0.0.1", "://localhost", "://[::1]"))
    # `update` / `update-all` are health-gated server-side (up to ~90s per instance,
    # times the instance count), so cap only connect and let reads run as long as the
    # (bounded) server operation needs — otherwise the CLI aborts a working update.
    timeout = httpx.Timeout(30.0, connect=10.0, read=None)
    return httpx.Client(
        base_url=settings.api_url, headers=headers, timeout=timeout, verify=not loopback
    )


def _emit(resp: httpx.Response) -> None:
    """Print the response as pretty JSON; exit non-zero on HTTP error."""
    if resp.status_code >= 400:
        typer.secho(f"error {resp.status_code}: {resp.text}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if resp.status_code == 204 or not resp.content:
        typer.echo("ok")
        return
    try:
        typer.echo(json.dumps(resp.json(), indent=2, ensure_ascii=False))
    except ValueError:
        typer.echo(resp.text)


@app.command("list")
def list_() -> None:
    """List all instances."""
    with _get_client() as c:
        _emit(c.get("/v1/instances"))


@app.command()
def show(name: str) -> None:
    """Show one instance."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{name}"))


@app.command()
def create(
    school: str = typer.Option(...),
    role: str = typer.Option(...),
    ad_group: str = typer.Option(...),
    internet_group: list[str] = typer.Option(
        [],
        "--internet-group",
        help="require the linuxmuster 'internet' group (Internetsperre); repeat per school "
        "(internet, <school>-internet, ...) so it covers visitors too — a user passes if in any",
    ),
    realm: str = typer.Option(...),
    visible_hostname: str = typer.Option(...),
    keytab_secret: str = typer.Option(...),
    image: Optional[str] = typer.Option(
        None, help="data-plane image; omit to use the maintained pinned digest"
    ),
    http_port: int = typer.Option(3128),
    school_subnets: list[str] = typer.Option(
        ["0.0.0.0/0"], help="client subnet CIDR(s); repeat --school-subnets for several"
    ),
    cache_size_mb: int = typer.Option(1000),
    log_retention_days: int = typer.Option(30, help="access-log retention (days)"),
    access_log_enabled: bool = typer.Option(
        True, help="log requests (privacy: --no-access-log-enabled)"
    ),
    krb5_clockskew_seconds: int = typer.Option(
        300,
        help="Kerberos clock skew the proxy accepts, 300-7200 s (krb5.conf clockskew); "
        "raise only while client clocks are off, it widens the window for stolen tickets",
    ),
) -> None:
    """Create (and reconcile) an instance."""
    body: dict[str, Any] = {
        "school": school,
        "role": role,
        "ad_group": ad_group,
        "realm": realm,
        "visible_hostname": visible_hostname,
        "keytab_secret": keytab_secret,
        "http_port": http_port,
        "school_subnets": " ".join(school_subnets),
        "cache_size_mb": cache_size_mb,
        "log_retention_days": log_retention_days,
        "access_log_enabled": access_log_enabled,
        "krb5_clockskew_seconds": krb5_clockskew_seconds,
    }
    if image is not None:
        body["image"] = image
    if internet_group:
        body["internet_group"] = ":".join(internet_group)
    with _get_client() as c:
        _emit(c.post("/v1/instances", json=body))


@app.command()
def rm(
    name: str,
    keep_logs: bool = typer.Option(
        False,
        "--keep-logs",
        help="keep the access-log volume lmnsquid-logs-<name> (personal data); "
        "default removes it together with the cache volume",
    ),
) -> None:
    """Remove an instance: container, cache + log volumes, both lists and definition."""
    with _get_client() as c:
        _emit(
            c.delete(f"/v1/instances/{name}", params={"keep_logs": "true"} if keep_logs else None)
        )


blocklist_app = typer.Typer(
    help="Per-instance domain blocklist (HTTP -> 403; HTTPS -> certificate warning in the "
    "browser, the blocked server is never contacted). "
    "Changes take effect after `reload`.",
    no_args_is_help=True,
)
app.add_typer(blocklist_app, name="blocklist")


@blocklist_app.callback()
def _blocklist(ctx: typer.Context, name: str = typer.Argument(..., help="instance name")) -> None:
    """Manage the blocklist of one instance: list | add <domain> | remove <domain> | reload."""
    ctx.obj = name


@blocklist_app.command("list")
def blocklist_list(ctx: typer.Context) -> None:
    """Show the blocked domains."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/blocklist"))


@blocklist_app.command("add")
def blocklist_add(ctx: typer.Context, domain: str) -> None:
    """Block a domain and all its subdomains (then `reload`)."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{ctx.obj}/blocklist", json={"domain": domain}))


@blocklist_app.command("remove")
def blocklist_remove(ctx: typer.Context, domain: str) -> None:
    """Unblock a domain (then `reload`)."""
    with _get_client() as c:
        _emit(c.delete(f"/v1/instances/{ctx.obj}/blocklist/{quote(domain, safe='')}"))


@blocklist_app.command("reload")
def blocklist_reload(ctx: typer.Context) -> None:
    """Apply the list to the running proxy without a restart (squid reconfigure)."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{ctx.obj}/blocklist/reload"))


noauth_app = typer.Typer(
    help="Per-instance domains reachable WITHOUT proxy authentication, from --school-subnets "
    "only (e.g. Microsoft 365). The blocklist still wins; HTTPS only when the TLS SNI is on "
    "the list too. WARNING: anyone in the school subnets reaches these domains without a "
    "ticket, so exam accounts reach them in exam mode (OneDrive, Teams, Outlook ...) and the "
    "Internetsperre does not apply to them. Add the organisation's own domains only, never a "
    "public suffix such as co.uk or github.io. Changes take effect after `reload`.",
    no_args_is_help=True,
)
app.add_typer(noauth_app, name="noauth")


@noauth_app.callback()
def _noauth(ctx: typer.Context, name: str = typer.Argument(..., help="instance name")) -> None:
    """Manage the noauth list of one instance: list | add <domain> | remove <domain> | reload."""
    ctx.obj = name


@noauth_app.command("list")
def noauth_list(ctx: typer.Context) -> None:
    """Show the domains reachable without proxy authentication."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/noauth"))


@noauth_app.command("add")
def noauth_add(ctx: typer.Context, domain: str) -> None:
    """Let a domain and all its subdomains through without authentication (then `reload`)."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{ctx.obj}/noauth", json={"domain": domain}))


@noauth_app.command("remove")
def noauth_remove(ctx: typer.Context, domain: str) -> None:
    """Require authentication for a domain again (then `reload`)."""
    with _get_client() as c:
        _emit(c.delete(f"/v1/instances/{ctx.obj}/noauth/{quote(domain, safe='')}"))


@noauth_app.command("reload")
def noauth_reload(ctx: typer.Context) -> None:
    """Apply the list without a restart; fails if the instance's image ignores the list."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{ctx.obj}/noauth/reload"))


allowlist_app = typer.Typer(
    help="Per-instance exceptions (ADR-022): a listed domain and its subdomains are let through "
    "although the instance's blocklist or a filter category names them. Not in exam mode. "
    "Changes take effect after `reload`.",
    no_args_is_help=True,
)
app.add_typer(allowlist_app, name="allowlist")


@allowlist_app.callback()
def _allowlist(ctx: typer.Context, name: str = typer.Argument(..., help="instance name")) -> None:
    """Manage the exceptions of one instance: list | add <domain> | remove <domain> | reload."""
    ctx.obj = name


@allowlist_app.command("list")
def allowlist_list(ctx: typer.Context) -> None:
    """Show the exceptions."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/allowlist"))


@allowlist_app.command("add")
def allowlist_add(ctx: typer.Context, domain: str) -> None:
    """Except a domain and all its subdomains (then `reload`)."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{ctx.obj}/allowlist", json={"domain": domain}))


@allowlist_app.command("remove")
def allowlist_remove(ctx: typer.Context, domain: str) -> None:
    """Remove an exception (then `reload`)."""
    with _get_client() as c:
        _emit(c.delete(f"/v1/instances/{ctx.obj}/allowlist/{quote(domain, safe='')}"))


@allowlist_app.command("reload")
def allowlist_reload(ctx: typer.Context) -> None:
    """Apply the exceptions without a restart; fails if the instance's image ignores them."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{ctx.obj}/allowlist/reload"))


catalog_app = typer.Typer(
    help="The host-wide category catalog of the filter (ADR-022): UT1 (CC BY-SA 4.0) and "
    "HaGeZi (GPL-3.0) lists, downloaded on this host, rebuilt nightly by a systemd timer.",
    no_args_is_help=True,
)
app.add_typer(catalog_app, name="catalog")


@catalog_app.command("status")
def catalog_status() -> None:
    """Age, size, categories, sources and licences, the last update run and the profiles."""
    with _get_client() as c:
        _emit(c.get("/v1/catalog"))


@catalog_app.command("update")
def catalog_update(
    wait: bool = typer.Option(False, "--wait", help="wait for the build and show its result"),
) -> None:
    """Download the sources and build a new catalog (in the background, about a minute)."""
    with _get_client() as c:
        resp = c.post("/v1/catalog/update")
        if not wait or resp.status_code >= 400:
            _emit(resp)
            return
        for _ in range(1800):
            time.sleep(2)
            info = c.get("/v1/catalog")
            if info.status_code >= 400 or not info.json().get("building"):
                break
        if info.status_code >= 400:
            _emit(info)
        last = info.json().get("last_run", {})
        typer.echo(json.dumps(last, indent=2, ensure_ascii=False))
        if last.get("state") != "ok":
            raise typer.Exit(1)


@catalog_app.command("lookup")
def catalog_lookup(domain: str) -> None:
    """The categories and sources that list a domain (independent of an instance)."""
    with _get_client() as c:
        _emit(c.get("/v1/catalog/lookup", params={"domain": domain}))


filter_app = typer.Typer(
    help="Per-instance filter (ADR-022): categories, schedules, SafeSearch, exam mode, "
    '"why is X blocked?" and statistics. Changes apply at once to a running instance.',
    no_args_is_help=True,
)
app.add_typer(filter_app, name="filter")


@filter_app.callback()
def _filter(ctx: typer.Context, name: str = typer.Argument(..., help="instance name")) -> None:
    """Manage the filter of one instance."""
    ctx.obj = name


@filter_app.command("show")
def filter_show(ctx: typer.Context) -> None:
    """Show categories, schedules, SafeSearch and the exam mode."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/filter"))


def _put_settings(c: httpx.Client, name: str, settings: dict[str, Any]) -> None:
    _emit(c.put(f"/v1/instances/{name}/filter", json=settings))


def _current(c: httpx.Client, name: str) -> dict[str, Any]:
    resp = c.get(f"/v1/instances/{name}/filter")
    if resp.status_code >= 400:
        _emit(resp)
    return dict(resp.json()["settings"])


@filter_app.command("set")
def filter_set(
    ctx: typer.Context,
    category: list[str] = typer.Option(
        [], "--category", help="category id (repeat); replaces the active set"
    ),
    add: list[str] = typer.Option([], "--add", help="activate a category (repeat)"),
    remove: list[str] = typer.Option([], "--remove", help="deactivate a category (repeat)"),
    none: bool = typer.Option(False, "--none", help="deactivate every category"),
    google: Optional[bool] = typer.Option(None, help="SafeSearch for Google search"),
    youtube: Optional[str] = typer.Option(
        None, help="YouTube restricted mode: off|strict|moderate"
    ),
    bing: Optional[bool] = typer.Option(None, help="SafeSearch for Bing"),
    duckduckgo: Optional[bool] = typer.Option(None, help="SafeSearch for DuckDuckGo"),
) -> None:
    """Change categories and SafeSearch; only what you pass changes. Ids: `catalog status`."""
    with _get_client() as c:
        settings = _current(c, ctx.obj)
        cats: list[str] = [] if none else (list(category) or list(settings["categories"]))
        cats += [x for x in add if x not in cats]
        cats = [x for x in cats if x not in remove]
        settings["categories"] = cats
        settings["schedules"] = {k: v for k, v in settings["schedules"].items() if k in cats}
        safe = settings["safesearch"]
        for key, value in (
            ("google", google),
            ("youtube", youtube),
            ("bing", bing),
            ("duckduckgo", duckduckgo),
        ):
            if value is not None:
                safe[key] = value
        _put_settings(c, ctx.obj, settings)


@filter_app.command("profile")
def filter_profile(
    ctx: typer.Context, profile: str = typer.Argument(..., help="students | teachers")
) -> None:
    """Apply a profile: its categories and SafeSearch replace the current ones."""
    with _get_client() as c:
        catalog = c.get("/v1/catalog")
        if catalog.status_code >= 400:
            _emit(catalog)
        profiles = catalog.json().get("profiles", {})
        if profile not in profiles:
            typer.secho(
                f"unknown profile {profile!r}; known: {', '.join(profiles)}",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1)
        chosen = profiles[profile]
        _put_settings(
            c,
            ctx.obj,
            {
                "categories": chosen["categories"],
                "schedules": {},
                "safesearch": chosen.get("safesearch", {}),
            },
        )


@filter_app.command("schedule")
def filter_schedule(
    ctx: typer.Context,
    category: str,
    days: str = typer.Option(..., help="e.g. mo,tu,we,th,fr"),
    start: str = typer.Option(..., "--from", help="HH:MM"),
    end: str = typer.Option(..., "--to", help="HH:MM"),
    replace: bool = typer.Option(False, help="replace the category's windows instead of adding"),
) -> None:
    """Block an active category only inside time windows (local time of the proxy host)."""
    with _get_client() as c:
        settings = _current(c, ctx.obj)
        window = {
            "days": [d.strip() for d in days.split(",") if d.strip()],
            "start": start,
            "end": end,
        }
        windows = [] if replace else list(settings["schedules"].get(category, []))
        settings["schedules"][category] = [*windows, window]
        _put_settings(c, ctx.obj, settings)


@filter_app.command("unschedule")
def filter_unschedule(ctx: typer.Context, category: str) -> None:
    """Block the category all the time again (drop its windows)."""
    with _get_client() as c:
        settings = _current(c, ctx.obj)
        settings["schedules"].pop(category, None)
        _put_settings(c, ctx.obj, settings)


@filter_app.command("exam-start")
def filter_exam_start(
    ctx: typer.Context,
    minutes: int = typer.Option(..., help="duration; the exam mode ends by itself"),
    allow: list[str] = typer.Option([], "--allow", help="reachable domain (repeat)"),
    school_server: bool = typer.Option(
        True, help="also allow the school's AD domain (the realm in lower case)"
    ),
) -> None:
    """Exam mode: only the allowed domains, at once, until the time is up. Domains without
    proxy login (noauth) are NOT reachable in exam mode."""
    with _get_client() as c:
        domains = list(allow)
        if school_server:
            inst = c.get(f"/v1/instances/{ctx.obj}")
            if inst.status_code >= 400:
                _emit(inst)
            domains.append(str(inst.json()["realm"]).lower())
        _emit(
            c.post(f"/v1/instances/{ctx.obj}/exam", json={"minutes": minutes, "allowed": domains})
        )


@filter_app.command("exam-stop")
def filter_exam_stop(ctx: typer.Context) -> None:
    """End the exam mode now."""
    with _get_client() as c:
        _emit(c.delete(f"/v1/instances/{ctx.obj}/exam"))


@filter_app.command("lookup")
def filter_lookup(ctx: typer.Context, domain: str) -> None:
    """Why is a domain blocked (or not) for this instance: rule, category, list entry, source."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/filter/lookup", params={"domain": domain}))


@filter_app.command("stats")
def filter_stats(ctx: typer.Context, days: int = typer.Option(30)) -> None:
    """Filtered requests per day and category (no users, no addresses)."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/filter/stats", params={"days": days}))


@app.command()
def start(name: str) -> None:
    """Start the instance container."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{name}/start"))


@app.command()
def stop(name: str) -> None:
    """Stop the instance container."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{name}/stop"))


@app.command()
def restart(name: str) -> None:
    """Restart the instance container."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{name}/restart"))


@app.command()
def status(name: str) -> None:
    """Show container status for the instance."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{name}/status"))


def _log_params(
    tail: int, since: Optional[int], until: Optional[int], grep: Optional[str]
) -> dict[str, Any]:
    params: dict[str, Any] = {"tail": tail}
    if since is not None:
        params["since"] = since
    if until is not None:
        params["until"] = until
    if grep is not None:
        params["grep"] = grep
    return params


@app.command()
def logs(
    name: str,
    tail: int = typer.Option(100),
    since: Optional[int] = typer.Option(None, help="only lines after this Unix epoch second"),
    until: Optional[int] = typer.Option(None, help="only lines before this Unix epoch second"),
    grep: Optional[str] = typer.Option(None, help="substring filter"),
) -> None:
    """Show recent container log lines (access + squid), optional time/substring filter."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{name}/logs", params=_log_params(tail, since, until, grep)))


@app.command("access-logs")
def access_logs(
    name: str,
    tail: int = typer.Option(200),
    since: Optional[int] = typer.Option(None, help="only lines after this Unix epoch second"),
    until: Optional[int] = typer.Option(None, help="only lines before this Unix epoch second"),
    grep: Optional[str] = typer.Option(None, help="substring filter (e.g. a user or domain)"),
) -> None:
    """Query the retained (gzip-rotated) access-log history."""
    with _get_client() as c:
        _emit(
            c.get(
                f"/v1/instances/{name}/logs/access",
                params=_log_params(tail, since, until, grep),
            )
        )


@app.command()
def update(
    name: str,
    image: Optional[str] = typer.Argument(
        None, help="new image; omit to update to the maintained pinned digest"
    ),
) -> None:
    """Digest-pinned update with health-check auto-rollback."""
    body = {} if image is None else {"image": image}
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{name}/update", json=body))


def _fail_if(names: list[str], what: str) -> None:
    """Non-zero exit when a batch operation left instances behind (postinst relies on it)."""
    if names:
        typer.secho(
            f"{what}: {len(names)} instance(s) failed: {', '.join(names)}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)


@app.command("update-all")
def update_all() -> None:
    """Lift every instance onto the maintained default image (health auto-rollback).

    Exits 1 if any instance was rolled back or errored (the others are still done).
    """
    with _get_client() as c:
        resp = c.post("/v1/update-all")
    _emit(resp)
    results = resp.json().get("results", [])
    _fail_if([r["name"] for r in results if "error" in r or "rolled_back_to" in r], "update-all")


@app.command()
def edit(
    name: str,
    ad_group: Optional[str] = typer.Option(None),
    internet_group: list[str] = typer.Option(
        [],
        "--internet-group",
        help="one 'internet' group per school (repeat); replaces the current set",
    ),
    realm: Optional[str] = typer.Option(None),
    visible_hostname: Optional[str] = typer.Option(None),
    image: Optional[str] = typer.Option(None),
    keytab_secret: Optional[str] = typer.Option(None),
    http_port: Optional[int] = typer.Option(None),
    school_subnets: list[str] = typer.Option(
        [], "--school-subnets", help="client subnet CIDR(s) (repeat); replaces the current set"
    ),
    cache_size_mb: Optional[int] = typer.Option(None),
    log_retention_days: Optional[int] = typer.Option(None),
    access_log_enabled: Optional[bool] = typer.Option(None),
    krb5_clockskew_seconds: Optional[int] = typer.Option(
        None,
        help="Kerberos clock skew the proxy accepts, 300-7200 s; 300 = the default "
        "(replaces the container)",
    ),
) -> None:
    """Change fields of an existing instance without rm+create (re-validated + reconciled).

    Only the options you pass are changed; school/role (the identity) are not editable.
    """
    body: dict[str, Any] = {}
    if ad_group is not None:
        body["ad_group"] = ad_group
    if internet_group:
        body["internet_group"] = ":".join(internet_group)
    if realm is not None:
        body["realm"] = realm
    if visible_hostname is not None:
        body["visible_hostname"] = visible_hostname
    if image is not None:
        body["image"] = image
    if keytab_secret is not None:
        body["keytab_secret"] = keytab_secret
    if http_port is not None:
        body["http_port"] = http_port
    if school_subnets:
        body["school_subnets"] = " ".join(school_subnets)
    if cache_size_mb is not None:
        body["cache_size_mb"] = cache_size_mb
    if log_retention_days is not None:
        body["log_retention_days"] = log_retention_days
    if access_log_enabled is not None:
        body["access_log_enabled"] = access_log_enabled
    if krb5_clockskew_seconds is not None:
        body["krb5_clockskew_seconds"] = krb5_clockskew_seconds
    if not body:
        typer.secho(
            "nothing to change — pass at least one option", fg=typer.colors.YELLOW, err=True
        )
        raise typer.Exit(1)
    with _get_client() as c:
        _emit(c.patch(f"/v1/instances/{name}", json=body))


@app.command()
def version() -> None:
    """Show the control-plane version."""
    with _get_client() as c:
        _emit(c.get("/v1/version"))


@app.command()
def rollback(name: str) -> None:
    """Roll the instance back to the last known-good image."""
    with _get_client() as c:
        _emit(c.post(f"/v1/instances/{name}/rollback"))


@app.command()
def health() -> None:
    """Check the control-plane API health (no auth required)."""
    with _get_client() as c:
        _emit(c.get("/v1/health"))


@app.command()
def reconcile() -> None:
    """Re-apply all stored instances (reconverge drift / restore on a fresh host).

    Containers that already match their definition are left alone. Exits 1 if any
    instance could not be brought up (the others are still reconciled).
    """
    with _get_client() as c:
        resp = c.post("/v1/reconcile")
    _emit(resp)
    _fail_if(resp.json().get("failed", []), "reconcile")


tls_app = typer.Typer(
    help="The optional TLS listener for off-host clients such as the WebUI plugin (ADR-018).",
    no_args_is_help=True,
)
app.add_typer(tls_app, name="tls")


@tls_app.command("fingerprint")
def tls_fingerprint() -> None:
    """Print the SHA-256 fingerprint of the API certificate (tls_cert_file) to pin in a client."""
    settings = load_settings()
    try:
        typer.echo(fingerprint_sha256(settings.tls_cert_file))
    except (OSError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None


_TLS_KEYS = ("tls_bind_host", "tls_bind_port", "tls_allowed_clients")


def set_tls_config(path: str, bind_host: str, port: int, allow: list[str]) -> None:
    """Set the three TLS listener keys in ``path``, keeping every other line and comment.

    Lines of an earlier ``tls_*`` setting are replaced; the file keeps its mode and owner and
    is replaced atomically.
    """
    addr = ipaddress.ip_address(bind_host)
    if addr.is_unspecified:
        raise ValueError("the TLS listener needs the management address, not 0.0.0.0/::")
    if not 1 <= port <= 65535:
        raise ValueError(f"port {port} out of range")
    clients = [str(ipaddress.ip_network(a, strict=False)) for a in allow]
    cfg = Path(path)
    st = cfg.stat()
    kept = [
        line
        for line in cfg.read_text(encoding="utf-8").splitlines()
        if line.split(":", 1)[0].strip() not in _TLS_KEYS  # comments keep their "# " prefix
    ]
    kept += [
        f"tls_bind_host: {addr}",
        f"tls_bind_port: {port}",
        f"tls_allowed_clients: {json.dumps(clients)}",
    ]
    fd, tmp = tempfile.mkstemp(dir=cfg.parent, prefix=".config.", suffix=".tmp")
    try:
        os.fchmod(fd, stat.S_IMODE(st.st_mode))
        os.fchown(fd, st.st_uid, st.st_gid)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(kept) + "\n")
        os.replace(tmp, cfg)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@tls_app.command("enable")
def tls_enable(
    bind_host: str = typer.Option(..., help="management address of this host (never 0.0.0.0)"),
    port: int = typer.Option(8443, help="port of the TLS listener"),
    allow: list[str] = typer.Option(
        [], "--allow", help="client address/CIDR allowed on the TLS listener; repeat"
    ),
) -> None:
    """Turn the TLS listener on in config.yml; restart the service afterwards."""
    path = os.environ.get("LMNSQUID_CONFIG", "/etc/linuxmuster-squid/config.yml")
    try:
        set_tls_config(path, bind_host, port, allow)
    except (OSError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    typer.echo(f"TLS listener set in {path}: systemctl restart linuxmuster-squid")


def main() -> None:
    app()


if __name__ == "__main__":
    main()

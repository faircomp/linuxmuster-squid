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


def error_lines(status: int, text: str) -> list[str]:
    """An error answer as readable lines: one per invalid field of a 422, else the sentence."""
    try:
        detail = json.loads(text).get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, list):
        lines = []
        for item in detail:
            if not isinstance(item, dict):
                continue
            loc = [str(x) for x in item.get("loc") or [] if x not in ("body", "query", "path")]
            msg = str(item.get("msg") or "invalid").removeprefix("Value error, ")
            lines.append(f"error {status}: {'.'.join(loc) or 'input'}: {msg}")
        if lines:
            return lines
    if isinstance(detail, str) and detail:
        return [f"error {status}: {detail}"]
    return [f"error {status}: {text.strip() or 'no details'}"]


def _emit(resp: httpx.Response) -> None:
    """Print the response as pretty JSON; exit non-zero on HTTP error (readable lines)."""
    if resp.status_code >= 400:
        for line in error_lines(resp.status_code, resp.text):
            typer.secho(line, fg=typer.colors.RED, err=True)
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
    "although the instance's blocklist or a filter category names them. "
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
    """Age, size, categories, sources and licences, the last update run and the profiles;
    sources whose current download was refused are listed at the end."""
    with _get_client() as c:
        resp = c.get("/v1/catalog")
    _emit(resp)
    _print_problems(resp.json())


def _print_problems(info: dict[str, Any]) -> None:
    for item in info.get("problems") or []:
        what = "last good list used" if item.get("state") == "stale" else "not in the catalog"
        typer.secho(
            f"warning: source {item['source']} ({what} for {item.get('age_days', 0):.1f} days): "
            f"{item.get('error')}",
            fg=typer.colors.RED if item.get("old") else typer.colors.YELLOW,
            err=True,
        )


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
        _print_problems(info.json())
        if last.get("state") != "ok":
            raise typer.Exit(1)


@catalog_app.command("categories")
def catalog_categories() -> None:
    """Categories by group: id, label, entries, variants (* = default), sources and licences."""
    with _get_client() as c:
        resp = c.get("/v1/catalog")
        if resp.status_code >= 400:
            _emit(resp)
        info = resp.json()
    labels = {g["id"]: g["label"] for g in info.get("groups", [])}
    for group in info.get("groups", []):
        cats = [x for x in info.get("categories", []) if x["group"] == group["id"]]
        if not cats:
            continue
        typer.echo(f"\n{labels[group['id']]}")
        for cat in cats:
            count = cat.get("count")
            typer.echo(f"  {cat['id']:<22} {cat['label']} ({'-' if count is None else count})")
            for var in cat.get("variants", []):
                srcs = ", ".join(f"{s['name']} [{s['license']}]" for s in var["sources"])
                mark = "*" if var["default"] else " "
                vid = var["id"] or "-"
                typer.echo(f"     {mark} {vid:<10} {srcs}")


custom_app = typer.Typer(
    help="Own list sources (URL, https only, checked like the packaged ones) and own categories "
    "with a hand-entered domain list (effective at once). Use them like any category.",
    no_args_is_help=True,
)
catalog_app.add_typer(custom_app, name="own")


@custom_app.command("show")
def own_show() -> None:
    """Own sources and categories."""
    with _get_client() as c:
        _emit(c.get("/v1/catalog/custom"))


@custom_app.command("add-category")
def own_add_category(
    cat_id: str = typer.Argument(..., help="own_<name>"),
    label: str = typer.Option(..., help="name shown in the WebUI and on the block page"),
    description: str = typer.Option(""),
) -> None:
    """Create an own category."""
    with _get_client() as c:
        _emit(
            c.post(
                "/v1/catalog/custom/categories",
                json={"id": cat_id, "label": label, "description": description},
            )
        )


@custom_app.command("remove-category")
def own_remove_category(cat_id: str) -> None:
    """Remove an own category with its list and its own sources."""
    with _get_client() as c:
        _emit(c.delete(f"/v1/catalog/custom/categories/{quote(cat_id, safe='')}"))


@custom_app.command("domains")
def own_domains(
    cat_id: str,
    add: list[str] = typer.Option([], "--add", help="domain (repeat)"),
    remove: list[str] = typer.Option([], "--remove", help="domain (repeat)"),
) -> None:
    """Show or change the domain list of an own category (effective after up to ~60 s)."""
    url = f"/v1/catalog/custom/categories/{quote(cat_id, safe='')}/domains"
    with _get_client() as c:
        resp = c.get(url)
        if resp.status_code >= 400 or not (add or remove):
            _emit(resp)
            return
        domains = [d for d in resp.json()["domains"] if d not in remove] + list(add)
        _emit(c.put(url, json={"domains": domains}))


@custom_app.command("add-source")
def own_add_source(
    src_id: str = typer.Argument(..., help="own-<name>"),
    url: str = typer.Option(..., help="https URL of the list"),
    category: str = typer.Option(..., help="category id (packaged or own_...)"),
    license_: str = typer.Option(..., "--license", help="licence of the list (shown to users)"),
    name: Optional[str] = typer.Option(None),
    fmt: str = typer.Option(
        "domains", "--format", help="domains | hosts | wildcard | adblock | rpz"
    ),
    min_entries: int = typer.Option(10, help="fewer entries = download refused"),
    max_mb: int = typer.Option(50, help="size limit of the download"),
) -> None:
    """Add a list source; the catalog is updated in the background."""
    body = {
        "id": src_id,
        "name": name or src_id,
        "url": url,
        "category": category,
        "license": license_,
        "format": fmt,
        "min_entries": min_entries,
        "max_mb": max_mb,
    }
    with _get_client() as c:
        _emit(c.post("/v1/catalog/custom/sources", json=body))


@custom_app.command("remove-source")
def own_remove_source(src_id: str) -> None:
    """Remove an own source (gone from the catalog at the next update)."""
    with _get_client() as c:
        _emit(c.delete(f"/v1/catalog/custom/sources/{quote(src_id, safe='')}"))


@catalog_app.command("lookup")
def catalog_lookup(domain: str) -> None:
    """The categories and sources that list a domain (independent of an instance)."""
    with _get_client() as c:
        _emit(c.get("/v1/catalog/lookup", params={"domain": domain}))


filter_app = typer.Typer(
    help="Per-instance filter (ADR-022): categories and their variants, schedules, SafeSearch, "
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
    """Show categories, variants, schedules and SafeSearch."""
    with _get_client() as c:
        _emit(c.get(f"/v1/instances/{ctx.obj}/filter"))


def _put_settings(c: httpx.Client, name: str, settings: dict[str, Any]) -> None:
    settings = {k: v for k, v in settings.items() if k != "timezone"}  # read-only
    resp = c.put(f"/v1/instances/{name}/filter", json=settings)
    _emit(resp)
    body = resp.json()
    for item in body.get("warnings") or []:
        typer.secho(
            f"warning: {item['label']}: {item['warning']}", fg=typer.colors.YELLOW, err=True
        )
    if body.get("missing_sources"):
        started = "started" if body.get("catalog_update_started") else "needed"
        typer.secho(
            f"note: lists not in the catalog yet ({', '.join(body['missing_sources'])}): "
            f"catalog update {started}",
            fg=typer.colors.YELLOW,
            err=True,
        )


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
    variant: list[str] = typer.Option(
        [],
        "--variant",
        help="<category>=<variant> (repeat), e.g. ads=normal; ids: `catalog categories`",
    ),
    google: Optional[bool] = typer.Option(None, help="SafeSearch for Google search"),
    youtube: Optional[str] = typer.Option(
        None, help="YouTube restricted mode: off|strict|moderate"
    ),
    bing: Optional[bool] = typer.Option(None, help="SafeSearch for Bing"),
    duckduckgo: Optional[bool] = typer.Option(None, help="SafeSearch for DuckDuckGo"),
    ecosia: Optional[bool] = typer.Option(None, help="SafeSearch for Ecosia"),
    brave: Optional[bool] = typer.Option(None, help="SafeSearch for Brave Search"),
) -> None:
    """Change categories and SafeSearch; only what you pass changes. Ids: `catalog status`."""
    with _get_client() as c:
        settings = _current(c, ctx.obj)
        cats: list[str] = [] if none else (list(category) or list(settings["categories"]))
        cats += [x for x in add if x not in cats]
        cats = [x for x in cats if x not in remove]
        settings["categories"] = cats
        for item in variant:
            cat_id, sep, var_id = item.partition("=")
            if not sep or not cat_id or not var_id:
                typer.secho(f"--variant {item!r}: expected <category>=<variant>", err=True)
                raise typer.Exit(2)
            settings.setdefault("variants", {})[cat_id] = var_id
        settings["schedules"] = {k: v for k, v in settings["schedules"].items() if k in cats}
        safe = settings["safesearch"]
        for key, value in (
            ("google", google),
            ("youtube", youtube),
            ("bing", bing),
            ("duckduckgo", duckduckgo),
            ("ecosia", ecosia),
            ("brave", brave),
        ):
            if value is not None:
                safe[key] = value
        _put_settings(c, ctx.obj, settings)


def profile_diff(current: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    """What applying ``profile`` changes in ``current`` (the preview before applying)."""
    now, new = set(current.get("categories") or []), set(profile.get("categories") or [])
    safe_now = current.get("safesearch") or {}
    safe_new = profile.get("safesearch") or {}
    return {
        "categories_on": sorted(new - now),
        "categories_off": sorted(now - new),
        "variants_reset": sorted((current.get("variants") or {}).keys() & new),
        "schedules_dropped": sorted(current.get("schedules") or {}),
        "safesearch": {
            k: [safe_now.get(k), v] for k, v in safe_new.items() if safe_now.get(k) != v
        },
    }


@filter_app.command("profile")
def filter_profile(
    ctx: typer.Context,
    profile: str = typer.Argument(..., help="students | primary | teachers | staff | guests"),
    dry_run: bool = typer.Option(False, "--dry-run", help="only show what would change"),
) -> None:
    """Apply a profile: its categories (default variants) and SafeSearch replace the current
    ones, schedules are dropped. --dry-run shows the changes first."""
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
        current = _current(c, ctx.obj)
        if dry_run:
            typer.echo(json.dumps(profile_diff(current, chosen), indent=2, ensure_ascii=False))
            return
        _put_settings(
            c,
            ctx.obj,
            {
                "categories": chosen["categories"],
                "variants": chosen.get("variants", {}),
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
    """Block an active category only inside time windows, in the zone filter_timezone of
    config.yml (default Europe/Berlin; `filter show` names it), not the host's clock zone."""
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
    for r in results:
        if r.get("kept"):
            # never a silent downgrade: the package's postinst shows these lines in apt
            typer.secho(
                f"update-all: {r['name']} kept on its image {r.get('image')}: {r.get('reason')}",
                fg=typer.colors.YELLOW,
                err=True,
            )
    _fail_if(
        [r["name"] for r in results if "error" in r or "rolled_back_to" in r or r.get("kept")],
        "update-all",
    )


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


# ------------------------------------------------------------------ activity log (ADR-023)
activity_app = typer.Typer(
    help="Activity log: who visited which domain, per minute (off by default, per instance).",
    no_args_is_help=True,
)
app.add_typer(activity_app, name="activity")

_RANGES = {"hour": 3600, "today": None, "7d": 7 * 86400, "30d": 30 * 86400}


def _actor() -> str:
    try:
        import getpass

        return f"cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001 - no passwd entry in a container
        return "cli"


def activity_range(
    range_: str, since: Optional[int], until: Optional[int], zone: str
) -> tuple[int, int]:
    """(since, until) from --since/--until (epoch seconds) or a named range in ``zone``."""
    now = int(time.time())
    if since is not None or until is not None:
        end = until if until is not None else now + 1
        start = since if since is not None else end - 86400
        return start, end
    if range_ == "today":
        import datetime
        from zoneinfo import ZoneInfo

        local = datetime.datetime.now(ZoneInfo(zone))
        return int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()), now + 1
    if range_ not in _RANGES:
        raise typer.BadParameter(f"range must be one of {', '.join(_RANGES)}")
    return now - int(_RANGES[range_] or 0), now + 1


def _query_body(
    range_: str,
    since: Optional[int],
    until: Optional[int],
    users: list[str],
    instance: list[str],
    scope: Optional[str],
) -> dict[str, Any]:
    zone = load_settings().filter_timezone
    start, end = activity_range(range_, since, until, zone)
    return {
        "since": start,
        "until": end,
        "users": users or None,
        "instances": instance or None,
        "audit": {"actor": _actor(), "role": "cli", "scope": scope},
    }


_RANGE_OPT = typer.Option("today", "--range", help="hour | today | 7d | 30d")
_SINCE_OPT = typer.Option(None, help="start, epoch seconds (instead of --range)")
_UNTIL_OPT = typer.Option(None, help="end, epoch seconds (exclusive)")
_USER_OPT = typer.Option([], "--user", help="restrict to this user; repeat")
_INST_OPT = typer.Option([], "--instance", help="read only this instance; repeat")
_SCOPE_OPT = typer.Option(None, help="what the query is for (written to the audit log)")


@activity_app.command("status")
def activity_status() -> None:
    """Activity log settings and stored days of every instance."""
    with _get_client() as c:
        _emit(c.get("/v1/activity"))


@activity_app.command("enable")
def activity_enable(
    name: str,
    ack_by: str = typer.Option(
        ...,
        help="who confirmed the privacy notice (legal basis, informing the people concerned, "
        "staff council for employees; docs/operations.md)",
    ),
    retention_days: Optional[int] = typer.Option(None, help="days to keep (1-365, default 7)"),
) -> None:
    """Switch the activity log of an instance on (replaces its container, health-gated)."""
    body: dict[str, Any] = {"enabled": True, "ack_by": ack_by, "actor": _actor()}
    if retention_days is not None:
        body["retention_days"] = retention_days
    with _get_client() as c:
        _emit(c.put(f"/v1/instances/{quote(name, safe='')}/activity", json=body))


@activity_app.command("disable")
def activity_disable(
    name: str,
    delete_data: bool = typer.Option(False, help="delete the stored data at once"),
) -> None:
    """Switch the activity log of an instance off (replaces its container)."""
    body = {"enabled": False, "delete_data": delete_data, "actor": _actor()}
    with _get_client() as c:
        _emit(c.put(f"/v1/instances/{quote(name, safe='')}/activity", json=body))


@activity_app.command("retention")
def activity_retention(name: str, days: int) -> None:
    """Set the days the activity log of an instance is kept (1-365)."""
    with _get_client() as c:
        current = c.get(f"/v1/instances/{quote(name, safe='')}/activity")
        if current.status_code >= 400:
            _emit(current)
        body = {"enabled": current.json()["enabled"], "retention_days": days, "actor": _actor()}
        _emit(c.put(f"/v1/instances/{quote(name, safe='')}/activity", json=body))


@activity_app.command("delete-data")
def activity_delete_data(name: str) -> None:
    """Delete the stored activity data of an instance now."""
    with _get_client() as c:
        _emit(
            c.delete(
                f"/v1/instances/{quote(name, safe='')}/activity/data", params={"actor": _actor()}
            )
        )


@activity_app.command("users")
def activity_users(
    range_: str = _RANGE_OPT,
    since: Optional[int] = _SINCE_OPT,
    until: Optional[int] = _UNTIL_OPT,
    user: list[str] = _USER_OPT,
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
    sort: str = typer.Option("requests", help="requests | blocked | last | name | bytes"),
    limit: int = typer.Option(100),
    offset: int = typer.Option(0),
) -> None:
    """Users active in the range: requests, blocked, domains, last seen."""
    body = _query_body(range_, since, until, user, instance, scope)
    body.update({"sort": sort, "limit": limit, "offset": offset})
    with _get_client() as c:
        _emit(c.post("/v1/activity/users", json=body))


@activity_app.command("timeline")
def activity_timeline(
    name: str = typer.Argument(..., help="user (sAMAccountName)"),
    range_: str = _RANGE_OPT,
    since: Optional[int] = _SINCE_OPT,
    until: Optional[int] = _UNTIL_OPT,
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
    minute: bool = typer.Option(False, help="per minute and domain (at most 2 days)"),
    domain: Optional[str] = typer.Option(None, help="with --minute: only this domain"),
    limit: int = typer.Option(1000),
    offset: int = typer.Option(0),
) -> None:
    """One user's activity per hour, or per minute and domain."""
    body = _query_body(range_, since, until, [], instance, scope)
    body.update(
        {
            "user": name,
            "resolution": "minute" if minute else "hour",
            "limit": limit,
            "offset": offset,
            "domain": domain,
        }
    )
    with _get_client() as c:
        _emit(c.post("/v1/activity/timeline", json=body))


@activity_app.command("day")
def activity_day(
    name: str = typer.Argument(..., help="user (sAMAccountName)"),
    date: Optional[str] = typer.Option(None, help="YYYY-MM-DD (default: today)"),
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
) -> None:
    """One user's day: active minutes and the domains with the minutes they were used in."""
    import datetime
    from zoneinfo import ZoneInfo

    day = (
        date or datetime.datetime.now(ZoneInfo(load_settings().filter_timezone)).date().isoformat()
    )
    body = {
        "user": name,
        "day": day,
        "instances": instance or None,
        "audit": {"actor": _actor(), "role": "cli", "scope": scope},
    }
    with _get_client() as c:
        _emit(c.post("/v1/activity/day", json=body))


@activity_app.command("blocked")
def activity_blocked(
    range_: str = _RANGE_OPT,
    since: Optional[int] = _SINCE_OPT,
    until: Optional[int] = _UNTIL_OPT,
    user: list[str] = _USER_OPT,
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
    limit: int = typer.Option(100),
) -> None:
    """Blocked attempts per domain: how often, by how many users, the category."""
    body = _query_body(range_, since, until, user, instance, scope)
    body["limit"] = limit
    with _get_client() as c:
        _emit(c.post("/v1/activity/blocked", json=body))


@activity_app.command("domains")
def activity_domains(
    range_: str = _RANGE_OPT,
    since: Optional[int] = _SINCE_OPT,
    until: Optional[int] = _UNTIL_OPT,
    user: list[str] = _USER_OPT,
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
    limit: int = typer.Option(50),
) -> None:
    """Top domains (of the given users, or of everyone)."""
    body = _query_body(range_, since, until, user, instance, scope)
    body["limit"] = limit
    with _get_client() as c:
        _emit(c.post("/v1/activity/domains", json=body))


@activity_app.command("search")
def activity_search(
    domain: str,
    range_: str = _RANGE_OPT,
    since: Optional[int] = _SINCE_OPT,
    until: Optional[int] = _UNTIL_OPT,
    user: list[str] = _USER_OPT,
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
    limit: int = typer.Option(200),
) -> None:
    """Who was on DOMAIN (or a subdomain of it)."""
    body = _query_body(range_, since, until, user, instance, scope)
    body.update({"domain": domain, "limit": limit})
    with _get_client() as c:
        _emit(c.post("/v1/activity/search", json=body))


@activity_app.command("export")
def activity_export(
    range_: str = _RANGE_OPT,
    since: Optional[int] = _SINCE_OPT,
    until: Optional[int] = _UNTIL_OPT,
    user: list[str] = _USER_OPT,
    instance: list[str] = _INST_OPT,
    scope: Optional[str] = _SCOPE_OPT,
) -> None:
    """CSV per minute, user and domain to stdout (at most 31 days)."""
    body = _query_body(range_, since, until, user, instance, scope)
    with _get_client() as c:
        with c.stream("POST", "/v1/activity/export", json=body) as resp:
            if resp.status_code >= 400:
                resp.read()
                _emit(resp)
            for chunk in resp.iter_text():
                typer.echo(chunk, nl=False)


@activity_app.command("audit")
def activity_audit(
    days: int = typer.Option(7, help="the last N days"),
    actor: Optional[str] = typer.Option(None, help="only this person"),
    limit: int = typer.Option(100),
    offset: int = typer.Option(0),
) -> None:
    """Who read activity data (newest first)."""
    now = int(time.time())
    params: dict[str, Any] = {
        "since": now - days * 86400,
        "until": now + 1,
        "limit": limit,
        "offset": offset,
    }
    if actor:
        params["actor"] = actor
    with _get_client() as c:
        _emit(c.get("/v1/activity/audit", params=params))


def main() -> None:
    app()


if __name__ == "__main__":
    main()

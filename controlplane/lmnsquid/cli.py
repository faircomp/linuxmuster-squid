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

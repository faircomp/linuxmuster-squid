# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The optional TLS listener (ADR-018): settings checks, allowlist, fingerprint, real servers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import socket
import ssl
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from lmnsquid import cli, main
from lmnsquid.config import Settings
from lmnsquid.tls import ClientAllowlist, TLSConfigError, check_tls_settings, fingerprint_sha256

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl missing")


def make_cert(directory: Path, cn: str = "proxy.example") -> tuple[Path, Path]:
    """A self-signed certificate the way the postinst makes it."""
    key, crt = directory / "api.key", directory / "api.crt"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "30", "-subj", f"/CN={cn}", "-addext", f"subjectAltName=DNS:{cn}",
         "-keyout", str(key), "-out", str(crt)],
        check=True, capture_output=True,
    )  # fmt: skip
    key.chmod(0o600)
    return crt, key


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def tls_settings(tmp_path: Path, **kw: Any) -> Settings:
    crt, key = make_cert(tmp_path)
    values: dict[str, Any] = {
        "api_token": "t",
        "tls_bind_host": "127.0.0.1",
        "tls_bind_port": 18443,
        "tls_cert_file": str(crt),
        "tls_key_file": str(key),
    }
    values.update(kw)
    return Settings(**values)


@needs_openssl
def test_fingerprint_matches_openssl(tmp_path: Path) -> None:
    crt, _ = make_cert(tmp_path)
    out = subprocess.run(
        ["openssl", "x509", "-in", str(crt), "-noout", "-fingerprint", "-sha256"],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip
    assert fingerprint_sha256(str(crt)) == out.strip().split("=", 1)[1]


def test_fingerprint_rejects_non_certificate(tmp_path: Path) -> None:
    bad = tmp_path / "x.pem"
    bad.write_text("not a certificate\n")
    with pytest.raises(ValueError):
        fingerprint_sha256(str(bad))


@needs_openssl
@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"tls_bind_host": "0.0.0.0"}, "every interface"),
        ({"tls_bind_host": "::"}, "every interface"),
        ({"tls_bind_host": "proxy.example"}, "not an IP address"),
        ({"tls_bind_port": 0}, "out of range"),
        ({"tls_bind_port": 8080}, "same as bind_host"),
        ({"tls_cert_file": "/nonexistent/api.crt"}, "missing"),
        ({"tls_key_file": "/nonexistent/api.key"}, "missing"),
        ({"tls_allowed_clients": ["10.0.0.0/33"]}, "not an address or CIDR"),
    ],
)
def test_bad_tls_settings_are_refused(
    tmp_path: Path, override: dict[str, Any], message: str
) -> None:
    with pytest.raises(TLSConfigError, match=message):
        check_tls_settings(tls_settings(tmp_path, **override))


@needs_openssl
def test_valid_tls_settings_return_the_allowlist(tmp_path: Path) -> None:
    s = tls_settings(
        tmp_path, tls_bind_host="10.0.0.5", tls_allowed_clients=["10.0.0.1", "fd00::/64"]
    )
    assert [str(n) for n in check_tls_settings(s)] == ["10.0.0.1/32", "fd00::/64"]


def test_without_tls_settings_the_old_listener_runs_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, Any]] = []
    cfg = tmp_path / "config.yml"
    cfg.write_text(f"api_token: t\ninstances_dir: {tmp_path}/i\nbind_port: 8081\n")
    cfg.chmod(0o600)
    monkeypatch.setenv("LMNSQUID_CONFIG", str(cfg))
    monkeypatch.setattr(main, "DockerService", lambda *a, **k: object())
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kw: calls.append(kw))
    main.main()
    assert calls == [{"host": "127.0.0.1", "port": 8081}]


def test_unusable_tls_settings_stop_the_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = tmp_path / "config.yml"
    cfg.write_text(f"api_token: t\ninstances_dir: {tmp_path}/i\ntls_bind_host: 0.0.0.0\n")
    cfg.chmod(0o600)
    monkeypatch.setenv("LMNSQUID_CONFIG", str(cfg))
    monkeypatch.setattr(main, "DockerService", lambda *a, **k: object())
    monkeypatch.setattr(main.uvicorn, "run", lambda *a, **k: pytest.fail("must not start"))
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 2


async def _call(app: ClientAllowlist, client: tuple[str, int] | None) -> int:
    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    async def send(msg: Any) -> None:
        sent.append(msg)

    app.app = inner
    await app({"type": "http", "client": client}, receive, send)
    return int(sent[0]["status"])


@pytest.mark.parametrize(
    ("client", "status"),
    [
        (("10.0.0.1", 5000), 200),
        (("::ffff:10.0.0.1", 5000), 200),
        (("10.0.0.2", 5000), 403),
        (("fd00::1", 5000), 403),
        (None, 403),
    ],
)
async def test_client_allowlist(client: tuple[str, int] | None, status: int) -> None:
    import ipaddress

    mw = ClientAllowlist(lambda *a: None, [ipaddress.ip_network("10.0.0.1/32")])  # type: ignore[arg-type,return-value]
    assert await _call(mw, client) == status


def _get(url: str, pin: str | None, token: str | None) -> tuple[int, Any, str | None]:
    """GET ``url``; with ``pin`` over TLS without CA trust, checking the certificate hash."""
    ctx = None
    seen = None
    if url.startswith("https"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if ctx is not None:
        host, port = url.split("/")[2].split(":")
        with socket.create_connection((host, int(port)), timeout=5) as raw:
            with ctx.wrap_socket(raw) as tls:
                der = tls.getpeercert(binary_form=True)
                assert der is not None
                seen = hashlib.sha256(der).hexdigest()
        if pin is not None:
            assert seen == pin
    try:
        with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
            return resp.status, json.loads(resp.read()), seen
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), seen


@needs_openssl
async def test_real_servers_plain_and_tls(tmp_path: Path, app: Any, token: str) -> None:
    """Both listeners serve the same app; the TLS one with the postinst-style certificate."""
    plain_port, tls_port = free_port(), free_port()
    s = tls_settings(tmp_path, api_token=token, bind_port=plain_port, tls_bind_port=tls_port)
    networks = check_tls_settings(s)
    servers = main.build_servers(s, app, networks)
    task = asyncio.create_task(main.serve_all(servers))
    for _ in range(100):
        if all(srv.started for srv in servers):
            break
        await asyncio.sleep(0.05)
    try:
        assert all(srv.started for srv in servers)
        pin = fingerprint_sha256(s.tls_cert_file).replace(":", "").lower()
        status, body, _ = await asyncio.to_thread(
            _get, f"http://127.0.0.1:{plain_port}/v1/instances", None, token
        )
        assert (status, body) == (200, [])
        status, body, seen = await asyncio.to_thread(
            _get, f"https://127.0.0.1:{tls_port}/v1/instances", pin, token
        )
        assert (status, body, seen) == (200, [], pin)
        status, _, _ = await asyncio.to_thread(
            _get, f"https://127.0.0.1:{tls_port}/v1/instances", pin, None
        )
        assert status == 401
        # Plain HTTP on the TLS port gets no answer from the app.
        with pytest.raises(Exception):
            await asyncio.to_thread(_get, f"http://127.0.0.1:{tls_port}/v1/health", None, None)
    finally:
        for srv in servers:
            srv.should_exit = True
        await asyncio.wait_for(task, 10)


@needs_openssl
async def test_tls_allowlist_on_the_real_listener(tmp_path: Path, app: Any, token: str) -> None:
    plain_port, tls_port = free_port(), free_port()
    s = tls_settings(
        tmp_path,
        api_token=token,
        bind_port=plain_port,
        tls_bind_port=tls_port,
        tls_allowed_clients=["192.0.2.1"],
    )
    servers = main.build_servers(s, app, check_tls_settings(s))
    task = asyncio.create_task(main.serve_all(servers))
    for _ in range(100):
        if all(srv.started for srv in servers):
            break
        await asyncio.sleep(0.05)
    try:
        status, body, _ = await asyncio.to_thread(
            _get, f"https://127.0.0.1:{tls_port}/v1/health", None, None
        )
        assert (status, body) == (403, {"detail": "client address not allowed"})
        # The loopback listener is not restricted by the TLS allowlist.
        status, _, _ = await asyncio.to_thread(
            _get, f"http://127.0.0.1:{plain_port}/v1/health", None, None
        )
        assert status == 200
    finally:
        for srv in servers:
            srv.should_exit = True
        await asyncio.wait_for(task, 10)


@needs_openssl
@pytest.mark.parametrize("cause", ["address not on this host", "port taken"])
async def test_tls_bind_failure_keeps_the_loopback_api(
    tmp_path: Path, app: Any, token: str, cause: str
) -> None:
    """M1: a TLS listener that cannot bind is an ERROR and a field in /v1/health; the plain
    listener (CLI, package scripts) keeps running instead of the whole service restarting."""
    plain_port, tls_port = free_port(), free_port()
    blocker = None
    host = "127.0.0.1"
    if cause == "port taken":
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", tls_port))
        blocker.listen()
    else:
        host = "192.0.2.77"  # TEST-NET-1: not an address of this machine
    s = tls_settings(
        tmp_path, api_token=token, bind_port=plain_port, tls_bind_port=tls_port,
        tls_bind_host=host,
    )  # fmt: skip
    servers = main.build_servers(s, app, check_tls_settings(s))
    task = asyncio.create_task(main.serve_all(servers, app))
    try:
        for _ in range(100):
            if servers[0].started:
                break
            await asyncio.sleep(0.05)
        assert servers[0].started and not servers[1].started
        status, body, _ = await asyncio.to_thread(
            _get, f"http://127.0.0.1:{plain_port}/v1/health", None, None
        )
        assert status == 200 and body["status"] == "ok" and body["tls"].startswith("failed: ")
        status, _, _ = await asyncio.to_thread(
            _get, f"http://127.0.0.1:{plain_port}/v1/instances", None, token
        )
        assert status == 200
        assert not task.done()
    finally:
        servers[0].should_exit = True
        await asyncio.wait_for(task, 10)
        if blocker is not None:
            blocker.close()


@needs_openssl
async def test_health_reports_a_working_tls_listener(tmp_path: Path, app: Any, token: str) -> None:
    plain_port, tls_port = free_port(), free_port()
    s = tls_settings(tmp_path, api_token=token, bind_port=plain_port, tls_bind_port=tls_port)
    servers = main.build_servers(s, app, check_tls_settings(s))
    task = asyncio.create_task(main.serve_all(servers, app))
    try:
        for _ in range(100):
            if all(srv.started for srv in servers):
                break
            await asyncio.sleep(0.05)
        status, body, _ = await asyncio.to_thread(
            _get, f"http://127.0.0.1:{plain_port}/v1/health", None, None
        )
        assert (status, body) == (200, {"status": "ok", "tls": "ok"})
    finally:
        for srv in servers:
            srv.should_exit = True
        await asyncio.wait_for(task, 10)


@needs_openssl
def test_cli_tls_fingerprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crt, _ = make_cert(tmp_path)
    cfg = tmp_path / "config.yml"
    cfg.write_text(f"api_token: t\ntls_cert_file: {crt}\n")
    cfg.chmod(0o600)
    monkeypatch.setenv("LMNSQUID_CONFIG", str(cfg))
    result = CliRunner().invoke(cli.app, ["tls", "fingerprint"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == fingerprint_sha256(str(crt))


def test_cli_tls_fingerprint_without_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.yml"
    cfg.write_text(f"api_token: t\ntls_cert_file: {tmp_path}/missing.crt\n")
    cfg.chmod(0o600)
    monkeypatch.setenv("LMNSQUID_CONFIG", str(cfg))
    result = CliRunner().invoke(cli.app, ["tls", "fingerprint"])
    assert result.exit_code == 1

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write-only secrets endpoint (ADR-020) and `lmnsquid tls enable`."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from starlette.testclient import TestClient
from typer.testing import CliRunner

from lmnsquid import cli
from lmnsquid.config import load_settings


def test_put_writes_0600_and_never_reads_back(
    client: TestClient, auth_headers: dict[str, str], settings: Any
) -> None:
    resp = client.put(
        "/v1/secrets/proxy.keytab", content=b"\x05\x02SECRETBYTES", headers=auth_headers
    )
    assert resp.status_code == 204
    path = Path(settings.secrets_dir) / "proxy.keytab"
    assert path.read_bytes() == b"\x05\x02SECRETBYTES"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    info = client.get("/v1/secrets/proxy.keytab", headers=auth_headers).json()
    assert info["exists"] is True and isinstance(info["mtime"], int)
    assert set(info) == {"name", "exists", "mtime"}  # no content, no size
    assert (
        b"SECRETBYTES" not in client.get("/v1/secrets/proxy.keytab", headers=auth_headers).content
    )
    # replaced atomically, nothing left over
    assert (
        client.put("/v1/secrets/proxy.keytab", content=b"new", headers=auth_headers).status_code
        == 204
    )
    assert path.read_bytes() == b"new"
    assert [p.name for p in path.parent.iterdir()] == ["proxy.keytab"]
    missing = client.get("/v1/secrets/other.keytab", headers=auth_headers).json()
    assert (missing["exists"], missing["mtime"]) == (False, None)


@pytest.mark.parametrize(
    ("name", "body", "status"),
    [
        ("a..b", b"x", 422),
        (".hidden", b"x", 422),
        ("a b", b"x", 422),
        ("ok.keytab", b"", 422),
        ("ok.keytab", b"x" * (64 * 1024 + 1), 413),
    ],
)
def test_put_refuses(
    client: TestClient, auth_headers: dict[str, str], name: str, body: bytes, status: int
) -> None:
    assert (
        client.put(f"/v1/secrets/{name}", content=body, headers=auth_headers).status_code == status
    )


def test_put_size_limit_while_reading(client: TestClient, auth_headers: dict[str, str]) -> None:
    """The limit is enforced on the declared length and on the streamed body (chunked, no
    Content-Length), never after buffering the whole upload."""
    declared = {**auth_headers, "Content-Length": str(10 * 1024 * 1024)}
    resp = client.put("/v1/secrets/ok.keytab", content=b"x", headers=declared)
    assert resp.status_code == 413

    # chunked upload without Content-Length, straight through ASGI: reading stops at the limit
    import asyncio

    app = client.app
    sent: list[int] = []

    async def receive() -> dict[str, Any]:
        sent.append(1)
        return {"type": "http.request", "body": b"x" * 16384, "more_body": len(sent) < 1000}

    answer: dict[str, Any] = {}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            answer["status"] = message["status"]

    token = auth_headers["Authorization"].encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT",
        "scheme": "http", "path": "/v1/secrets/ok.keytab", "raw_path": b"/v1/secrets/ok.keytab",
        "query_string": b"", "root_path": "", "client": ("127.0.0.1", 1), "server": ("t", 80),
        "headers": [(b"authorization", token), (b"transfer-encoding", b"chunked")],
    }  # fmt: skip
    asyncio.run(app(scope, receive, send))
    assert answer["status"] == 413
    assert len(sent) <= 64 * 1024 // 16384 + 1  # not the 16 MB the client offered


def test_put_needs_the_token(client: TestClient) -> None:
    assert client.put("/v1/secrets/proxy.keytab", content=b"x").status_code == 401
    assert client.get("/v1/secrets/proxy.keytab").status_code == 401


def test_put_replaces_dockers_empty_directory_but_not_a_full_one(
    client: TestClient, auth_headers: dict[str, str], settings: Any
) -> None:
    root = Path(settings.secrets_dir)
    (root / "students.keytab").mkdir(parents=True)  # left behind by a bind of a missing file
    resp = client.put("/v1/secrets/students.keytab", content=b"kt", headers=auth_headers)
    assert resp.status_code == 204
    assert (root / "students.keytab").is_file()
    (root / "full").mkdir()
    (root / "full" / "x").write_text("x")
    assert client.put("/v1/secrets/full", content=b"kt", headers=auth_headers).status_code == 409


def test_put_replaces_a_symlink_without_writing_through_it(
    client: TestClient, auth_headers: dict[str, str], settings: Any, tmp_path: Path
) -> None:
    root = Path(settings.secrets_dir)
    root.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (root / "proxy.keytab").symlink_to(victim)
    assert (
        client.put("/v1/secrets/proxy.keytab", content=b"kt", headers=auth_headers).status_code
        == 204
    )
    assert victim.read_text() == "keep"
    assert not (root / "proxy.keytab").is_symlink()


CONFIG = """api_token: "t0ken"
bind_host: 127.0.0.1
# Optional TLS listener (comment kept)
# tls_bind_host: 10.0.0.5
tls_bind_host: 10.9.9.9
tls_bind_port: 9443
"""


def test_tls_enable_edits_only_the_tls_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.yml"
    cfg.write_text(CONFIG)
    cfg.chmod(0o600)
    monkeypatch.setenv("LMNSQUID_CONFIG", str(cfg))
    result = CliRunner().invoke(
        cli.app, ["tls", "enable", "--bind-host", "10.0.0.5", "--allow", "10.0.0.1"]
    )
    assert result.exit_code == 0, result.output
    text = cfg.read_text()
    assert "# tls_bind_host: 10.0.0.5" in text and "comment kept" in text
    data = yaml.safe_load(text)
    assert (data["api_token"], data["tls_bind_host"], data["tls_bind_port"]) == (
        "t0ken",
        "10.0.0.5",
        8443,
    )
    assert data["tls_allowed_clients"] == ["10.0.0.1/32"]
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    settings = load_settings(str(cfg))
    assert settings.tls_bind_host == "10.0.0.5" and settings.tls_allowed_clients == ["10.0.0.1/32"]
    # idempotent
    CliRunner().invoke(cli.app, ["tls", "enable", "--bind-host", "10.0.0.5", "--allow", "10.0.0.1"])
    assert cfg.read_text() == text


@pytest.mark.parametrize("bad", [["--bind-host", "0.0.0.0"], ["--bind-host", "proxy.lan"]])
def test_tls_enable_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: list[str]
) -> None:
    cfg = tmp_path / "config.yml"
    cfg.write_text(CONFIG)
    monkeypatch.setenv("LMNSQUID_CONFIG", str(cfg))
    result = CliRunner().invoke(cli.app, ["tls", "enable", *bad])
    assert result.exit_code == 1
    assert cfg.read_text() == CONFIG

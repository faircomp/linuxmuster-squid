# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""A missing keytab never reaches Docker; start/restart create a missing container (lab finds)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient
from test_docker_service import _container, _inst, _registry, _service

from lmnsquid.docker_service import KeytabMissing, keytab_problem


def test_keytab_problem(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    d = tmp_path / "secrets"
    d.mkdir()
    assert "missing in" in (keytab_problem(str(d), "a.keytab") or "")
    (d / "dir.keytab").mkdir()  # what Docker leaves behind after binding a missing path
    assert "not a regular file" in (keytab_problem(str(d), "dir.keytab") or "")
    (d / "empty.keytab").write_bytes(b"")
    assert "empty" in (keytab_problem(str(d), "empty.keytab") or "")
    (tmp_path / "elsewhere").write_bytes(b"x")
    (d / "link.keytab").symlink_to(tmp_path / "elsewhere")
    assert "symlink" in (keytab_problem(str(d), "link.keytab") or "")
    ok = d / "ok.keytab"
    ok.write_bytes(b"keytab")
    ok.chmod(0o600)
    assert keytab_problem(str(d), "ok.keytab") is None
    ok.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger="lmnsquid.docker"):
        assert keytab_problem(str(d), "ok.keytab") is None
    assert "chmod 600" in caplog.text
    # the message tells the admin what to do, and never shows file content
    assert "docs/keytab-and-dns.md" in (keytab_problem(str(d), "a.keytab") or "")


def test_missing_keytab_creates_no_container(tmp_path: Path) -> None:
    ds = _service(tmp_path)
    _registry(ds, {})
    with pytest.raises(KeytabMissing, match="'missing.keytab' missing"):
        ds.ensure_running(_inst(keytab_secret="missing.keytab"))
    ds.client.containers.create.assert_not_called()
    ds.client.images.pull.assert_not_called()


def test_keytab_is_a_mount_that_fails_on_a_missing_source(tmp_path: Path) -> None:
    """A Mount (not a volume bind): Docker refuses a missing source instead of making a dir."""
    ds = _service(tmp_path)
    _registry(ds, {})
    ds.client.containers.create.return_value = _container("lmnsquid-s-teachers.new")
    ds.ensure_running(_inst())
    kwargs = ds.client.containers.create.call_args.kwargs
    keytab = str((tmp_path / "secrets" / "proxy.keytab").resolve())
    assert keytab not in kwargs["volumes"]
    [mount] = kwargs["mounts"]
    assert (mount["Type"], mount["Source"], mount["Target"], mount["ReadOnly"]) == (
        "bind",
        keytab,
        "/run/secrets/proxy.keytab",
        True,
    )
    # the spec (fingerprint of running containers) is unchanged: no forced replacement
    assert keytab in ds.spec_for(_inst())["volumes"]


@pytest.fixture
def strict(docker: Any, settings: Any) -> Path:
    docker.check_secrets = True
    secrets = Path(settings.secrets_dir)
    secrets.mkdir(parents=True, exist_ok=True)
    return secrets


def test_create_without_keytab_is_409_and_stored(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    strict: Path,
) -> None:
    name = "default-school-teachers"
    resp = client.post("/v1/instances", json=instance_data, headers=auth_headers)
    assert resp.status_code == 409
    assert "missing in" in resp.json()["detail"]
    assert "docs/keytab-and-dns.md" in resp.json()["detail"]
    # the definition is stored: provision the keytab, then start
    assert client.get(f"/v1/instances/{name}", headers=auth_headers).status_code == 200
    st = client.get(f"/v1/instances/{name}/status", headers=auth_headers).json()
    assert (st["exists"], st["problem"]) == (False, "keytab")
    [bulk] = client.get("/v1/status", headers=auth_headers).json()
    assert bulk["problem"] == "keytab" and "missing in" in bulk["problem_detail"]
    assert client.post(f"/v1/instances/{name}/start", headers=auth_headers).status_code == 409

    (strict / instance_data["keytab_secret"]).write_bytes(b"keytab")
    resp = client.post(f"/v1/instances/{name}/start", headers=auth_headers)
    assert resp.status_code == 200
    assert (resp.json()["exists"], resp.json()["running"]) == (True, True)
    st = client.get(f"/v1/instances/{name}/status", headers=auth_headers).json()
    assert (st["problem"], st["problem_detail"]) == (None, None)


def test_update_with_missing_keytab_is_409(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    strict: Path,
) -> None:
    keytab = strict / instance_data["keytab_secret"]
    keytab.write_bytes(b"keytab")
    assert client.post("/v1/instances", json=instance_data, headers=auth_headers).status_code == 201
    keytab.unlink()
    resp = client.post(
        "/v1/instances/default-school-teachers/update", json={}, headers=auth_headers
    )
    assert resp.status_code == 409


@pytest.mark.parametrize("action", ["start", "restart"])
def test_start_without_container_creates_it(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    docker: Any,
    action: str,
) -> None:
    """Before: 200 with exists false and nothing done."""
    name = "default-school-teachers"
    assert client.post("/v1/instances", json=instance_data, headers=auth_headers).status_code == 201
    docker.containers.pop(name)  # removed by hand / its creation failed
    calls = len(docker.ensure_calls)
    resp = client.post(f"/v1/instances/{name}/{action}", headers=auth_headers)
    assert resp.status_code == 200
    assert (resp.json()["exists"], resp.json()["running"]) == (True, True)
    assert len(docker.ensure_calls) == calls + 1


def test_start_of_a_stopped_container_only_starts_it(
    client: TestClient, auth_headers: dict[str, str], instance_data: dict[str, Any], docker: Any
) -> None:
    name = "default-school-teachers"
    assert client.post("/v1/instances", json=instance_data, headers=auth_headers).status_code == 201
    client.post(f"/v1/instances/{name}/stop", headers=auth_headers)
    calls = len(docker.ensure_calls)
    resp = client.post(f"/v1/instances/{name}/start", headers=auth_headers)
    assert resp.json()["running"] is True
    assert len(docker.ensure_calls) == calls  # no new container

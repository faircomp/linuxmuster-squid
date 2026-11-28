# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Switching the activity log on while the collector runs (cold recheck N2): the container
switch takes seconds before the definition says "on"; a collector run in between must not take
the definition's "off" and remove the fresh spool. And a spool Docker created as root (because
it was missing) is repaired on the next start instead of failing every update."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient
from test_activity_api import NAME, _create, _enable

from lmnsquid import activity
from lmnsquid.config import Settings
from lmnsquid.store import Store


def _collector_run(settings: Settings) -> str:
    """What one run of the timer does (lmnsquid-activity collect): take the lock or skip."""
    lock = activity.Lock(Path(settings.activity_dir) / ".collect.lock")
    if not lock.acquire():
        return "skipped"
    try:
        paths = activity.Paths(settings.activity_dir, settings.activity_spool_dir, activity_zone())
        activity.collect_all(list(Store(settings.instances_dir).list()), paths)
        return "ran"
    finally:
        lock.release()


def activity_zone() -> Any:
    from zoneinfo import ZoneInfo

    return ZoneInfo("Europe/Berlin")


def test_a_collector_run_during_switching_on_keeps_the_spool(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
    docker: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _create(client, auth_headers, instance_data)
    runs: list[str] = []
    real = docker.ensure_running

    def slow_switch(inst: Any) -> Any:
        # the container is being replaced; the timer fires now
        runs.append(_collector_run(settings))
        return real(inst)

    monkeypatch.setattr(docker, "ensure_running", slow_switch)
    r = _enable(client, auth_headers)
    assert r.status_code == 200, r.text
    assert "ran" not in runs, "no collector run while the log is switched"
    spool = activity.spool_dir(settings.activity_spool_dir, NAME)
    assert spool.is_dir() and stat.S_IMODE(spool.stat().st_mode) == activity.SPOOL_MODE
    # afterwards the collector runs again and leaves the spool of an instance that is on
    monkeypatch.setattr(docker, "ensure_running", real)
    assert _collector_run(settings) == "ran"
    assert spool.is_dir()
    view = client.get(f"/v1/instances/{NAME}/activity", headers=auth_headers).json()
    assert view["usage"]["spool_ok"] is True and view["usage"]["last_data"] is None


def test_switching_waits_for_a_running_collector(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lmnsquid import activity_api

    _create(client, auth_headers, instance_data)
    busy = activity.Lock(Path(settings.activity_dir) / ".collect.lock")
    assert busy.acquire()
    monkeypatch.setattr(activity_api, "COLLECT_LOCK_WAIT", 0.5)
    try:
        r = _enable(client, auth_headers)
    finally:
        busy.release()
    assert r.status_code == 409 and r.json()["detail"]["code"] == "busy"
    assert not Store(settings.instances_dir).get(NAME).activity_log_enabled  # type: ignore[union-attr]


def test_a_spool_that_is_not_ours_is_repaired(tmp_path: Path) -> None:
    """Docker made the missing spool root:root 0755 (cold recheck N2, B). Simulated with a
    file in its place and with a directory of another owner (needs root to chown)."""
    root = str(tmp_path / "spool")
    path = activity.spool_dir(root, NAME)
    path.parent.mkdir(parents=True)
    path.write_text("not a directory")
    assert activity.spool_ok(root, NAME) is False
    activity.ensure_spool(root, NAME)
    assert path.is_dir() and activity.spool_ok(root, NAME) is True
    if os.geteuid() == 0:
        path.rmdir()
        path.mkdir(mode=0o755)
        os.chown(path, 65534, 65534)
        (path / "x").write_text("left by someone")
        os.chown(path / "x", 65534, 65534)
        activity.ensure_spool(root, NAME)
        assert activity.spool_ok(root, NAME) is True
        assert list(path.parent.glob(f".stale-{NAME}-*"))


def test_restart_repairs_a_missing_spool(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    """What the WebUI's hint asks for (restart the instance) repairs the spool."""
    _create(client, auth_headers, instance_data)
    assert _enable(client, auth_headers).status_code == 200
    spool = activity.spool_dir(settings.activity_spool_dir, NAME)
    spool.rmdir()  # removed by a collector run of an older version, or by hand
    view = client.get(f"/v1/instances/{NAME}/activity", headers=auth_headers).json()
    assert view["usage"]["spool_ok"] is None
    r = client.post(f"/v1/instances/{NAME}/restart", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert activity.spool_ok(settings.activity_spool_dir, NAME) is True

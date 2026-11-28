# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared pytest fixtures and an in-memory fake Docker backend.

The fake fully satisfies the :class:`lmnsquid.docker_service.DockerService`
interface so that :func:`lmnsquid.api.create_app` (and the reconciler) can be
exercised without a real Docker daemon.
"""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import TestClient

from lmnsquid.api import create_app
from lmnsquid.blocklist import Blocklist, noauth_list
from lmnsquid.config import Settings
from lmnsquid.docker_service import DockerService, KeytabMissing, keytab_problem
from lmnsquid.models import Instance
from lmnsquid.reconciler import Reconciler
from lmnsquid.store import Store
from lmnsquid.updater import Updater

TEST_TOKEN = "test-secret-token"


class FakeDockerService:
    """In-memory stand-in for :class:`lmnsquid.docker_service.DockerService`.

    Containers are tracked in a dict keyed by instance ``name`` (i.e. the
    ``<school>-<role>`` short name, not the ``lmnsquid-`` prefixed container
    name). Every method mirrors the real service's signature and return shape.
    """

    def __init__(
        self,
        docker_host: str | None = None,
        secrets_dir: str = "/etc/linuxmuster-squid/secrets",
        blocklists_dir: str = "/etc/linuxmuster-squid/blocklists",
    ) -> None:
        self.docker_host = docker_host
        self.secrets_dir = secrets_dir
        self.blocklist = Blocklist(blocklists_dir)
        self.noauth = noauth_list(blocklists_dir)
        self.containers: dict[str, dict[str, Any]] = {}
        self.volumes: set[str] = set()
        # Test-observability hooks.
        self.ensure_calls: list[str] = []
        self.removed: list[str] = []
        self.reloaded: list[str] = []
        # Opt-in: refuse a missing keytab like the real ensure_running (most tests name
        # keytabs that do not exist on disk).
        self.check_secrets = False
        # image -> {"created": iso, "labels": {...}} for image_info (update-all's checks);
        # an image not listed cannot be inspected (None), as an unpullable one
        self.images: dict[str, dict[str, Any]] = {}

    def image_info(self, image: str, pull: bool = True) -> dict[str, Any] | None:
        return self.images.get(image)

    def env_for(self, inst: Instance) -> dict[str, str]:
        # The real one (it touches no Docker), so API tests see the env a container gets.
        return DockerService.env_for(self, inst)  # type: ignore[arg-type]

    def ensure_running(self, inst: Instance) -> dict[str, Any]:
        if self.check_secrets:
            problem = keytab_problem(self.secrets_dir, inst.keytab_secret)
            if problem:
                raise KeytabMissing(problem)
        self.ensure_calls.append(inst.name)
        if "unpullable" in inst.image:
            # Mirror the real service: the replacement is created first, so a failure
            # leaves the previous container exactly as it was and raises.
            raise RuntimeError("simulated pull failure")
        # Mirror the real service: both lists are created (empty) and mounted, and the
        # cache/log volumes come into existence with the container.
        self.blocklist.ensure(inst.name)
        self.noauth.ensure(inst.name)
        self.volumes.update({f"lmnsquid-cache-{inst.name}", f"lmnsquid-logs-{inst.name}"})
        self.containers[inst.name] = {
            "running": True,
            "image": inst.image,
            "health": "unhealthy" if "bad" in inst.image else "healthy",
            # An image tagged "old" stands for one from before ADR-016 (ignores noauth).
            "noauth_active": "old" not in inst.image,
            "env": self.env_for(inst),
            "logs": f"started {inst.container_name}\n",
            "access_logs": (
                "1783000000.0 0 10.0.0.1 TCP_MISS/200 - teacher1 GET http://ok.example/\n"
                "1783000001.0 0 10.0.0.2 TCP_DENIED/403 - student1 GET http://x.example/\n"
            ),
        }
        return self.status(inst.name)

    def is_current(self, inst: Instance) -> bool:
        container = self.containers.get(inst.name)
        return bool(container and container["running"] and container["env"] == self.env_for(inst))

    def start(self, name: str) -> dict[str, Any]:
        container = self.containers.get(name)
        if container is not None:
            container["running"] = True
        return self.status(name)

    def stop(self, name: str) -> dict[str, Any]:
        container = self.containers.get(name)
        if container is not None:
            container["running"] = False
        return self.status(name)

    def restart(self, name: str) -> dict[str, Any]:
        container = self.containers.get(name)
        if container is not None:
            container["running"] = True
        return self.status(name)

    def remove(self, name: str, keep_logs: bool = False) -> None:
        self.removed.append(name)
        self.containers.pop(name, None)
        self.volumes.discard(f"lmnsquid-cache-{name}")
        if not keep_logs:
            self.volumes.discard(f"lmnsquid-logs-{name}")
        self.blocklist.delete(name)

    def noauth_active(self, name: str) -> bool:
        container = self.containers.get(name)
        if container is None or not container["running"]:
            raise LookupError(f"instance {name!r} is not running")
        return bool(container["noauth_active"])

    def filter_active(self, name: str) -> bool:
        container = self.containers.get(name)
        if container is None or not container["running"]:
            raise LookupError(f"instance {name!r} is not running")
        # An image tagged "old" also stands for one from before the category filter (ADR-022).
        return bool(container["noauth_active"])

    def filter_stats(self, name: str) -> str:
        container = self.containers.get(name)
        if container is None or not container["running"]:
            raise LookupError(f"instance {name!r} is not running")
        return str(container.get("filter_stats", ""))

    def reload(self, name: str) -> dict[str, Any]:
        container = self.containers.get(name)
        if container is None or not container["running"]:
            raise LookupError(f"instance {name!r} is not running")
        self.reloaded.append(name)
        return {"name": name, "reloaded": True, "notices": []}

    def status(self, name: str) -> dict[str, Any]:
        container = self.containers.get(name)
        if container is None:
            return {
                "name": name,
                "exists": False,
                "running": False,
                "health": None,
                "image": None,
            }
        return {
            "name": name,
            "exists": True,
            "running": bool(container["running"]),
            "health": container["health"],
            "image": container["image"],
            # an image tagged "old" stands for one without the category filter (ADR-022)
            "filter_capable": "old" not in container["image"],
            "activity_capable": "old" not in container["image"],
        }

    def logs(
        self,
        name: str,
        tail: int = 100,
        since: int | None = None,
        until: int | None = None,
        grep: str | None = None,
    ) -> str:
        container = self.containers.get(name)
        if container is None:
            return ""
        lines = str(container["logs"]).splitlines()
        if grep:
            lines = [line for line in lines if grep in line]
        return "\n".join(lines[-tail:])

    def access_logs(
        self,
        name: str,
        since: int | None = None,
        until: int | None = None,
        grep: str | None = None,
        tail: int = 200,
    ) -> str:
        container = self.containers.get(name)
        if container is None:
            return ""
        lines = str(container.get("access_logs", "")).splitlines()
        if grep:
            lines = [line for line in lines if grep in line]
        return "\n".join(lines[-tail:])


@pytest.fixture
def token() -> str:
    return TEST_TOKEN


@pytest.fixture
def settings(tmp_path: Any, token: str) -> Settings:
    return Settings(
        api_token=token,
        instances_dir=str(tmp_path / "instances"),
        secrets_dir=str(tmp_path / "secrets"),
        blocklists_dir=str(tmp_path / "blocklists"),
        catalog_dir=str(tmp_path / "catalog"),
        catalog_cache_dir=str(tmp_path / "catalog-cache"),
        catalog_config=str(tmp_path / "catalog.yml"),
        catalog_custom=str(tmp_path / "catalog-custom.yml"),
        protected_file=str(tmp_path / "protected.domains"),
        filter_timezone="Europe/Berlin",
        activity_dir=str(tmp_path / "activity"),
        activity_spool_dir=str(tmp_path / "spool" / "activity"),
    )


@pytest.fixture
def store(settings: Settings) -> Store:
    return Store(settings.instances_dir)


@pytest.fixture
def docker(settings: Settings) -> FakeDockerService:
    return FakeDockerService(
        secrets_dir=settings.secrets_dir, blocklists_dir=settings.blocklists_dir
    )


@pytest.fixture
def reconciler(store: Store, docker: FakeDockerService) -> Reconciler:
    return Reconciler(store, docker)  # type: ignore[arg-type]


@pytest.fixture
def updater(store: Store, docker: FakeDockerService, reconciler: Reconciler) -> Updater:
    return Updater(store, docker, reconciler, health_timeout=1.0, poll_interval=0.0)  # type: ignore[arg-type]


@pytest.fixture
def app(
    settings: Settings,
    store: Store,
    reconciler: Reconciler,
    docker: FakeDockerService,
    updater: Updater,
) -> Any:
    return create_app(settings, store, reconciler, docker, updater)  # type: ignore[arg-type]


@pytest.fixture
def client(app: Any) -> TestClient:
    return TestClient(app)


@pytest.fixture
def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def instance_data() -> dict[str, Any]:
    """A complete, valid Instance body for POST /v1/instances."""
    return {
        "school": "default-school",
        "role": "teachers",
        "ad_group": "teachers",
        "realm": "EXAMPLE.LAN",
        "visible_hostname": "proxy.example.lan",
        "http_port": 3128,
        "school_subnets": "10.0.0.0/16",
        "keytab_secret": "default-school-teachers.keytab",
        "cache_size_mb": 1000,
        "image": "ghcr.io/example/lmnsquid:latest",
    }


@pytest.fixture
def instance(instance_data: dict[str, Any]) -> Instance:
    return Instance(**instance_data)


def make_catalog(catalog_dir: Any, entries: dict[str, list[str]], work: Any = None) -> Any:
    """Build and publish a real catalog from ``{category id: [domain, ...]}`` (one local source
    per category) into ``catalog_dir``; return the path of current.sqlite."""
    from pathlib import Path

    from lmnsquid import catalog as catalog_mod

    catalog_dir = Path(catalog_dir)
    work = Path(work or catalog_dir.parent / "catalog-work")
    work.mkdir(parents=True, exist_ok=True)
    catalog_dir.mkdir(parents=True, exist_ok=True)
    config = catalog_mod.load_config()
    inputs = []
    for cat_id, names in entries.items():
        path = work / f"{cat_id}.domains"
        with open(path, "w", encoding="utf-8") as fh:
            for n in names:
                fh.write(f"{n}\n")
        src = {
            "id": f"src-{cat_id.replace('_', '-')}",
            "name": f"Source {cat_id}",
            "license": "CC0",
            "path": str(path),
            "format": "domains",
            "category": cat_id,
        }
        inputs.append((src, str(path)))
    target = work / "catalog.sqlite"
    catalog_mod.build_file(config, inputs, target, work)
    catalog_mod.publish(catalog_dir, target)
    return catalog_dir / catalog_mod.CURRENT

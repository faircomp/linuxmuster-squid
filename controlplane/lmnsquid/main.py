# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Console entrypoint that assembles and serves the control plane API."""

from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import contextmanager
from typing import Any, Iterator

import uvicorn
from fastapi import FastAPI

from .api import create_app
from .config import Settings, load_settings
from .docker_service import DockerService
from .reconciler import Reconciler
from .store import Store
from .tls import ClientAllowlist, Network, TLSConfigError, check_tls_settings
from .updater import Updater

log = logging.getLogger("lmnsquid")


def _warn_if_insecure_bind(bind_host: str) -> None:
    """Warn if the API is bound off-loopback — the token would travel in cleartext.

    Off-host clients belong on the optional TLS listener (``tls_bind_host``, ADR-018), not on
    a plain listener off loopback (see docs/architecture.md, threat-model T5).
    """
    if bind_host not in ("127.0.0.1", "localhost", "::1"):
        logging.getLogger("lmnsquid").warning(
            "API is bound to non-loopback %s over plain HTTP: the bearer token "
            "(root-equivalent) travels in cleartext. Bind 127.0.0.1 and use the TLS "
            "listener (tls_bind_host) for off-host clients.",
            bind_host,
        )


def main() -> None:
    """Load settings, wire the components together and run the uvicorn server."""
    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    # TLS settings are checked before anything else starts (Docker, the plain listener).
    networks: list[Network] = []
    if settings.tls_bind_host:
        try:
            networks = check_tls_settings(settings)
        except TLSConfigError as exc:
            log.error("TLS listener not started, service stops: %s", exc)
            raise SystemExit(2) from None
    store = Store(settings.instances_dir)
    docker = DockerService(
        settings.docker_host,
        settings.secrets_dir,
        settings.container_bind_ip,
        settings.log_max_size,
        settings.log_max_file,
        settings.blocklists_dir,
    )
    reconciler = Reconciler(store, docker)
    updater = Updater(store, docker, reconciler)
    app = create_app(settings, store, reconciler, docker, updater)
    _warn_if_insecure_bind(settings.bind_host)
    if not settings.tls_bind_host:
        # Without TLS settings exactly the listener of every release before ADR-018.
        uvicorn.run(app, host=settings.bind_host, port=settings.bind_port)
        return
    asyncio.run(serve_all(build_servers(settings, app, networks)))


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signal handling to :func:`serve_all`.

    Each uvicorn server would install its own SIGTERM/SIGINT handler and the second would
    replace the first; one handler stops both instead.
    """

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def build_servers(
    settings: Settings, app: FastAPI, networks: list[Network]
) -> list[uvicorn.Server]:
    """The unchanged plain listener on ``bind_host`` plus the TLS listener (ADR-018)."""
    if not settings.tls_bind_host:
        raise ValueError("build_servers needs tls_bind_host (checked by check_tls_settings)")
    plain = uvicorn.Config(app, host=settings.bind_host, port=settings.bind_port)
    tls_app: Any = ClientAllowlist(app, networks) if networks else app
    tls = uvicorn.Config(
        tls_app,
        host=settings.tls_bind_host,
        port=settings.tls_bind_port,
        ssl_certfile=settings.tls_cert_file,
        ssl_keyfile=settings.tls_key_file,
        lifespan="off",  # the app's lifespan runs once, in the plain server
    )
    log.info(
        "TLS listener on %s:%s (clients: %s)",
        settings.tls_bind_host,
        settings.tls_bind_port,
        ", ".join(str(n) for n in networks) or "any",
    )
    return [_Server(plain), _Server(tls)]


async def serve_all(servers: list[uvicorn.Server]) -> None:
    """Run ``servers`` together; SIGTERM/SIGINT or one server ending stops all of them."""
    loop = asyncio.get_running_loop()

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    tasks = [asyncio.create_task(server.serve()) for server in servers]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        stop()
        await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            task.result()  # a server that failed to start (port taken) fails the service
        if not all(server.started for server in servers):
            raise SystemExit(1)
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


if __name__ == "__main__":
    main()

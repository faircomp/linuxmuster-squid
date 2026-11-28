# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runtime settings for the control plane.

Settings come from an optional YAML file, overlaid by ``LMNSQUID_*``
environment variables (environment always wins over the file).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_PREFIX = "LMNSQUID_"


class Settings(BaseSettings):
    """Control-plane configuration."""

    api_token: str
    instances_dir: str = "/etc/linuxmuster-squid/instances"
    secrets_dir: str = "/etc/linuxmuster-squid/secrets"
    blocklists_dir: str = "/etc/linuxmuster-squid/blocklists"  # <name>/blocked.domains per instance
    # Category filter (ADR-022): the catalog (mounted read-only into every container), the
    # downloads and build state (never mounted), the admin's additions.
    catalog_dir: str = "/var/lib/linuxmuster-squid/catalog"
    catalog_cache_dir: str = "/var/lib/linuxmuster-squid/catalog-cache"
    catalog_config: str = "/etc/linuxmuster-squid/catalog.yml"
    catalog_custom: str = "/etc/linuxmuster-squid/catalog-custom.yml"  # API-managed own sources
    protected_file: str = "/etc/linuxmuster-squid/protected.domains"
    catalog_url: str | None = None  # a finished catalog from an internal mirror instead
    # Time zone of the filter's schedules: school time, not the proxy host's clock zone (a VM
    # from a cloud image runs in UTC). Also the zone the WebUI shows server times in.
    filter_timezone: str = "Europe/Berlin"
    # Activity log (ADR-023): the day files per instance, the spool the containers write into
    # (outside /var/lib, which the package's configure chowns), the audit log's retention.
    activity_dir: str = "/var/lib/linuxmuster-squid/activity"
    activity_spool_dir: str = "/var/spool/linuxmuster-squid/activity"
    activity_audit_retention_days: int = 365
    # "Unterricht" of the activity view (local time of filter_timezone), HH:MM-HH:MM
    activity_lesson_hours: str = "07:45-16:00"
    docker_host: str | None = None
    bind_host: str = "127.0.0.1"
    bind_port: int = 8080
    api_url: str = "http://127.0.0.1:8080"
    container_bind_ip: str = "0.0.0.0"  # host IP the proxy port binds to; 0.0.0.0 = all
    # interfaces so LAN clients can reach it (access is gated by Kerberos + group ACL).
    # Narrow to a specific IP if the host has an untrusted interface.
    log_max_size: str = "20m"  # docker json-log cap per container (live view)
    log_max_file: int = 5
    # Optional TLS listener for off-host clients such as the WebUI plugin (ADR-018). Off while
    # tls_bind_host is unset; the plain listener on bind_host stays as it is either way.
    tls_bind_host: str | None = None
    tls_bind_port: int = 8443
    tls_cert_file: str = "/etc/linuxmuster-squid/tls/api.crt"
    tls_key_file: str = "/etc/linuxmuster-squid/tls/api.key"
    tls_allowed_clients: list[str] = []  # addresses/CIDRs; empty = any peer that reaches it

    model_config = SettingsConfigDict(env_prefix=_ENV_PREFIX)

    @field_validator("activity_lesson_hours")
    @classmethod
    def _v_lesson_hours(cls, v: str) -> str:
        import re

        m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", v.strip())
        if m is None or (m[1], m[2]) >= (m[3], m[4]):
            raise ValueError("activity_lesson_hours must be HH:MM-HH:MM, start before end")
        return v.strip()

    @field_validator("activity_audit_retention_days")
    @classmethod
    def _v_audit_retention(cls, v: int) -> int:
        if not 1 <= v <= 3650:
            raise ValueError("activity_audit_retention_days must be between 1 and 3650")
        return v


def load_settings(config_path: str | None = None) -> Settings:
    """Load :class:`Settings` from an optional YAML file plus environment.

    Values read from ``config_path`` act as defaults; any matching
    ``LMNSQUID_<FIELD>`` environment variable takes precedence.
    """
    if config_path is None:
        config_path = os.environ.get("LMNSQUID_CONFIG", "/etc/linuxmuster-squid/config.yml")
    overrides: dict[str, Any] = {}
    if config_path:
        path = Path(config_path)
        if path.is_file():
            if path.stat().st_mode & 0o077:
                logging.getLogger("lmnsquid").warning(
                    "config %s is group/world accessible (mode %o); it holds the API token — chmod 600",
                    config_path,
                    path.stat().st_mode & 0o777,
                )
            data = yaml.safe_load(path.read_text()) or {}
            if isinstance(data, dict):
                for key, value in data.items():
                    field = str(key)
                    env_name = f"{_ENV_PREFIX}{field.upper()}"
                    # Let the environment override the file.
                    if env_name in os.environ:
                        continue
                    overrides[field] = value
    return Settings(**overrides)

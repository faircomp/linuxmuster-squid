# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pydantic models describing a managed Squid instance.

All externally-supplied string fields are strictly validated: they flow into
on-disk filenames, Docker container/volume names, bind-mount source paths and,
via envsubst, into the rendered squid.conf — so a lax field is a path-traversal
or injection sink. Fail closed at the API boundary.
"""

from __future__ import annotations

import ipaddress
import re

from pydantic import BaseModel, computed_field, field_validator, model_validator

from .blocklist import normalize_domain, normalize_noauth_domain

# school/role -> name -> filename + container/volume name: no '/', '..' (case allowed).
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,30}$")
# keytab_secret -> bind-mount source basename inside secrets_dir: no path separators.
_SECRET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")
_REALM_RE = re.compile(r"^[A-Z0-9][A-Z0-9.-]{0,254}$")
_HOST_RE = re.compile(
    r"^(?=.{1,253}$)[a-zA-Z0-9]([a-zA-Z0-9-]{0,62})(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,62}))*$"
)
# image MUST carry an explicit :tag or @sha256:<digest> — never a bare repo
# (a bare repo makes docker-py pull EVERY tag = disk-exhaustion DoS).
_IMAGE_RE = re.compile(
    r"^[a-z0-9][a-z0-9._/:-]*(?::[A-Za-z0-9][A-Za-z0-9._-]{0,127}|@sha256:[a-f0-9]{64})$"
)

# Default data-plane image for new/updated instances, so callers need not pass
# --image. Pinned by digest and kept current by the maintainers; bumping it only
# affects instances created or explicitly updated afterwards (existing ones keep
# their pinned digest until `update`).
DEFAULT_IMAGE = (
    "ghcr.io/faircomp/linuxmuster-squid"
    "@sha256:acf552bf390b3c195cf970fe3804658c92d49c19688951ce6d4ae9004c68b4b7"
)

# Kerberos clock skew the proxy accepts (krb5.conf [libdefaults] clockskew, seconds; ADR-017).
# 300 is MIT's own default: an instance at it gets no KRB5_CLOCKSKEW_SECONDS in its env, so
# its container spec stays as before and an upgrade replaces no container for it.
KRB5_CLOCKSKEW_DEFAULT = 300
KRB5_CLOCKSKEW_MAX = 7200

# Activity log (ADR-023): off unless switched on with a confirmed privacy notice.
ACTIVITY_RETENTION_DEFAULT = 7
ACTIVITY_RETENTION_MAX = 365
_ACK_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")


def _normalize_cidr_list(value: str) -> str:
    """Split on commas/whitespace, validate each part as a CIDR, and return the
    parts space-joined — the form squid's ``acl ... src`` line consumes."""
    parts = [p for p in re.split(r"[,\s]+", value.strip()) if p]
    if not parts:
        raise ValueError("school_subnets must be one or more CIDRs")
    for part in parts:
        try:
            ipaddress.ip_network(part, strict=False)
        except ValueError as exc:
            raise ValueError(f"invalid CIDR {part!r}") from exc
    return " ".join(parts)


class Instance(BaseModel):
    """A single Squid deployment, identified by ``school`` x ``role``."""

    school: str
    role: str
    ad_group: str
    internet_group: str | None = None
    realm: str
    visible_hostname: str
    http_port: int = 3128
    school_subnets: str = "0.0.0.0/0"
    keytab_secret: str
    cache_size_mb: int = 1000
    image: str = DEFAULT_IMAGE
    log_retention_days: int = 30
    access_log_enabled: bool = True
    krb5_clockskew_seconds: int = KRB5_CLOCKSKEW_DEFAULT
    # Activity log (ADR-023). Changed only through PUT /v1/instances/{name}/activity (not in
    # InstancePatch), which records who confirmed the privacy notice and when.
    activity_log_enabled: bool = False
    activity_retention_days: int = ACTIVITY_RETENTION_DEFAULT
    activity_ack_by: str | None = None
    activity_ack_at: str | None = None

    @field_validator("school", "role")
    @classmethod
    def _v_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("must match ^[A-Za-z0-9][A-Za-z0-9-]{0,30}$ (no '/', '..')")
        return v

    @field_validator("keytab_secret")
    @classmethod
    def _v_secret(cls, v: str) -> str:
        if ".." in v or not _SECRET_RE.match(v):
            raise ValueError("invalid keytab_secret (no path separators or '..')")
        return v

    @field_validator("ad_group")
    @classmethod
    def _v_group(cls, v: str) -> str:
        if not _GROUP_RE.match(v):
            raise ValueError("invalid ad_group")
        return v

    @field_validator("internet_group")
    @classmethod
    def _v_internet_group(cls, v: str | None) -> str | None:
        # Optional second gate: membership in the linuxmuster "internet" group(s)
        # (Internetsperre). A colon-separated list of one group per school
        # (e.g. "internet:msg-internet"); a user passes if in ANY of them (they are
        # only ever in their own school's group) -> the lock works at any location and
        # follows visitors. None -> feature off (role group only).
        if v is None:
            return v
        groups = [g for g in v.split(":") if g]
        if not groups:
            raise ValueError("internet_group must be one or more group names")
        for g in groups:
            if not _GROUP_RE.match(g):
                raise ValueError(f"invalid internet group {g!r}")
        return ":".join(groups)

    @field_validator("realm")
    @classmethod
    def _v_realm(cls, v: str) -> str:
        if not _REALM_RE.match(v):
            raise ValueError("realm must be UPPERCASE ^[A-Z0-9][A-Z0-9.-]+$")
        return v

    @field_validator("visible_hostname")
    @classmethod
    def _v_host(cls, v: str) -> str:
        if not _HOST_RE.match(v):
            raise ValueError("visible_hostname must be a valid FQDN")
        return v

    @field_validator("school_subnets")
    @classmethod
    def _v_subnets(cls, v: str) -> str:
        return _normalize_cidr_list(v)

    @field_validator("http_port")
    @classmethod
    def _v_port(cls, v: int) -> int:
        if not 1 <= v <= 65535:
            raise ValueError("http_port out of range")
        return v

    @field_validator("image")
    @classmethod
    def _v_image(cls, v: str) -> str:
        if not _IMAGE_RE.match(v):
            raise ValueError("image must carry an explicit :tag or @sha256:<digest> (no bare repo)")
        return v

    @field_validator("log_retention_days")
    @classmethod
    def _v_retention(cls, v: int) -> int:
        if not 1 <= v <= 3650:
            raise ValueError("log_retention_days must be between 1 and 3650")
        return v

    @field_validator("krb5_clockskew_seconds")
    @classmethod
    def _v_clockskew(cls, v: int) -> int:
        if not KRB5_CLOCKSKEW_DEFAULT <= v <= KRB5_CLOCKSKEW_MAX:
            raise ValueError(
                f"krb5_clockskew_seconds must be between {KRB5_CLOCKSKEW_DEFAULT} "
                f"and {KRB5_CLOCKSKEW_MAX}"
            )
        return v

    @field_validator("activity_retention_days")
    @classmethod
    def _v_activity_retention(cls, v: int) -> int:
        if not 1 <= v <= ACTIVITY_RETENTION_MAX:
            raise ValueError(
                f"activity_retention_days must be between 1 and {ACTIVITY_RETENTION_MAX}"
            )
        return v

    @field_validator("activity_ack_by", "activity_ack_at")
    @classmethod
    def _v_ack(cls, v: str | None) -> str | None:
        if v is not None and not _ACK_RE.match(v):
            raise ValueError("must be 1-128 printable characters")
        return v

    @model_validator(mode="after")
    def _v_activity_ack(self) -> "Instance":
        if self.activity_log_enabled and not (self.activity_ack_by and self.activity_ack_at):
            raise ValueError(
                "activity_log_enabled needs a confirmed privacy notice (activity_ack_by/_at): "
                "switch it on with PUT /v1/instances/{name}/activity"
            )
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def name(self) -> str:
        """Logical instance name, e.g. ``demo-teachers``."""
        return f"{self.school}-{self.role}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def container_name(self) -> str:
        """Docker container name, e.g. ``lmnsquid-demo-teachers``."""
        return f"lmnsquid-{self.name}"


class InstancePatch(BaseModel):
    """Partial update for ``PATCH /v1/instances/{name}``.

    ``school`` and ``role`` are the instance identity and are intentionally NOT
    patchable (a rename would orphan the old container/file). Everything else may
    change; the API re-validates the merged result against :class:`Instance`.
    """

    ad_group: str | None = None
    internet_group: str | None = None
    realm: str | None = None
    visible_hostname: str | None = None
    http_port: int | None = None
    school_subnets: str | None = None
    keytab_secret: str | None = None
    cache_size_mb: int | None = None
    image: str | None = None
    log_retention_days: int | None = None
    access_log_enabled: bool | None = None
    krb5_clockskew_seconds: int | None = None


class UpdateRequest(BaseModel):
    """Body for ``POST /v1/instances/{name}/update``.

    ``image`` may be omitted to update to the maintained :data:`DEFAULT_IMAGE`.
    """

    image: str = DEFAULT_IMAGE

    @field_validator("image")
    @classmethod
    def _v_image(cls, v: str) -> str:
        if not _IMAGE_RE.match(v):
            raise ValueError("image must carry an explicit :tag or @sha256:<digest> (no bare repo)")
        return v


class BlocklistEntry(BaseModel):
    """Body for ``POST /v1/instances/{name}/blocklist``: one domain to block."""

    domain: str

    @field_validator("domain")
    @classmethod
    def _v_domain(cls, v: str) -> str:
        # Normalized here so an invalid name is a 422 at the boundary, not a 500.
        return normalize_domain(v)


class NoauthEntry(BaseModel):
    """Body for ``POST /v1/instances/{name}/noauth``: one domain below a top-level domain."""

    domain: str

    @field_validator("domain")
    @classmethod
    def _v_domain(cls, v: str) -> str:
        # No IP literals, no single labels (ADR-016): a 422 at the boundary.
        return normalize_noauth_domain(v)

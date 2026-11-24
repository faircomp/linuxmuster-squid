# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The admin's own list sources and own categories (ADR-022), managed through the API.

* Own **sources** (a URL list for an existing or an own category) and own **categories**
  (id ``own_<name>``, label, description) live in ``catalog-custom.yml`` (``Settings.
  catalog_custom``), merged into the catalog configuration by ``catalog.load_config``. A source
  is downloaded and checked like every other one at the next catalog update.
* The **domain list** of an own category (entered by hand) lives next to the catalog in
  ``custom/<id>.domains`` with the labels in ``custom/categories.json``: the helper in every
  container reads them directly, so a change applies after up to ~60 s (squid's answer cache), without a build.

Every write is atomic (temporary file + rename) and serialised by a lock file.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, field_validator

from . import catalog as catalog_mod
from .filterdecision import OWN_PREFIX, read_domains

OWN_ID_RE = re.compile(r"^own_[a-z0-9_]{1,30}$")
OWN_SOURCE_RE = re.compile(r"^own-[a-z0-9-]{1,30}$")
MAX_DOMAINS = 50_000
MAX_SOURCE_MB = 200


class CustomError(Exception):
    """A request the store refuses (``status``: the HTTP status the API answers)."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


class OwnCategory(BaseModel):
    """Body of ``POST /v1/catalog/custom/categories``."""

    id: str
    label: str
    description: str = ""

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        if not OWN_ID_RE.match(v):
            raise ValueError("id must look like own_<letters, digits, _> (at most 34 characters)")
        return v

    @field_validator("label")
    @classmethod
    def _v_label(cls, v: str) -> str:
        v = " ".join(v.split())
        if not 1 <= len(v) <= 60:
            raise ValueError("label: 1 to 60 characters")
        return v

    @field_validator("description")
    @classmethod
    def _v_description(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) > 300:
            raise ValueError("description: at most 300 characters")
        return v


class OwnSource(BaseModel):
    """Body of ``POST /v1/catalog/custom/sources``: a list on the internet for one category."""

    id: str
    name: str
    url: str
    format: Literal["domains", "hosts", "wildcard", "adblock", "rpz"] = "domains"
    category: str
    license: str
    min_entries: int = 10
    max_mb: int = 50

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        if not OWN_SOURCE_RE.match(v):
            raise ValueError("id must look like own-<letters, digits, ->")
        return v

    @field_validator("name", "license")
    @classmethod
    def _v_text(cls, v: str) -> str:
        v = " ".join(v.split())
        if not 1 <= len(v) <= 120:
            raise ValueError("1 to 120 characters")
        return v

    @field_validator("url")
    @classmethod
    def _v_url(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^https://[A-Za-z0-9.-]+(:\d{1,5})?(/[^\s]*)?$", v) or len(v) > 500:
            raise ValueError("an https:// URL (plain http is refused)")
        return v

    @field_validator("min_entries")
    @classmethod
    def _v_min(cls, v: int) -> int:
        if not 1 <= v <= 10_000_000:
            raise ValueError("min_entries: 1 to 10 000 000")
        return v

    @field_validator("max_mb")
    @classmethod
    def _v_max(cls, v: int) -> int:
        if not 1 <= v <= MAX_SOURCE_MB:
            raise ValueError(f"max_mb: 1 to {MAX_SOURCE_MB}")
        return v

    def as_source(self) -> dict[str, Any]:
        """The entry of catalog-custom.yml (hosts and wildcard are read as domains)."""
        return {
            "id": self.id,
            "name": self.name,
            "license": self.license,
            "url": self.url,
            "format": "domains" if self.format in ("hosts", "wildcard") else self.format,
            "category": self.category,
            "min_entries": self.min_entries,
            "max_bytes": self.max_mb * 1024 * 1024,
        }


def _atomic(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class CustomStore:
    """Own sources and categories (``custom_file``) and the own domain lists (``catalog_dir``)."""

    def __init__(self, custom_file: str, catalog_dir: str, admin_file: str | None = None) -> None:
        self.file = Path(custom_file)
        self.dir = Path(catalog_dir) / catalog_mod.CUSTOM_DIR
        self.admin_file = admin_file

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.file.parent / ".catalog-custom.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield

    def read(self) -> dict[str, Any]:
        try:
            data = yaml.safe_load(self.file.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            raise CustomError(f"{self.file}: not a mapping", 409)
        return {
            "sources": list(data.get("sources") or []),
            "categories": list(data.get("categories") or []),
        }

    def _write(self, data: dict[str, Any]) -> None:
        # Check before writing: the merged configuration must still load.
        fd, tmp = tempfile.mkstemp(dir=self.file.parent, prefix=".check.", suffix=".yml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)
            try:
                catalog_mod.load_config(self.admin_file, tmp)
            except catalog_mod.CatalogError as exc:
                raise CustomError(str(exc)) from None
        finally:
            os.unlink(tmp)
        header = "# Managed by linuxmuster-squid (API, CLI, WebUI): own sources and categories.\n"
        _atomic(
            self.file, header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False), 0o644
        )
        self._write_labels(data)

    def _write_labels(self, data: dict[str, Any]) -> None:
        labels = {c["id"]: c["label"] for c in data["categories"]}
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o755)
        _atomic(self.dir / "categories.json", json.dumps(labels, ensure_ascii=False), 0o644)

    # ------------------------------------------------------------------ categories
    def add_category(self, cat: OwnCategory) -> dict[str, Any]:
        with self._locked():
            data = self.read()
            entry = {
                "id": cat.id,
                "group": catalog_mod.OWN,
                "label": cat.label,
                "description": cat.description,
            }
            data["categories"] = [c for c in data["categories"] if c["id"] != cat.id] + [entry]
            self._write(data)
            if not (self.dir / f"{cat.id}.domains").exists():
                _atomic(self.dir / f"{cat.id}.domains", "", 0o644)
            return entry

    def remove_category(self, cat_id: str) -> None:
        with self._locked():
            data = self.read()
            if not any(c["id"] == cat_id for c in data["categories"]):
                raise CustomError(f"no own category {cat_id!r}", 404)
            data["categories"] = [c for c in data["categories"] if c["id"] != cat_id]
            data["sources"] = [s for s in data["sources"] if s.get("category") != cat_id]
            self._write(data)
            (self.dir / f"{cat_id}.domains").unlink(missing_ok=True)

    def domains(self, cat_id: str) -> list[str]:
        self._require_own(cat_id)
        return sorted(read_domains(str(self.dir / f"{cat_id}.domains")))

    def set_domains(self, cat_id: str, domains: list[str]) -> list[str]:
        """Replace the hand-entered list of ``cat_id`` (normalised; bad names refused)."""
        self._require_own(cat_id)
        if len(domains) > MAX_DOMAINS:
            raise CustomError(f"at most {MAX_DOMAINS} domains")
        names: set[str] = set()
        for raw in domains:
            name = catalog_mod.normalize_name(str(raw))
            if name is None:
                raise CustomError(f"not a domain: {raw!r}")
            names.add(name)
        with self._locked():
            text = "".join(f"{n}\n" for n in sorted(names))
            _atomic(self.dir / f"{cat_id}.domains", text, 0o644)
        return sorted(names)

    def _require_own(self, cat_id: str) -> None:
        if not cat_id.startswith(OWN_PREFIX) or not any(
            c["id"] == cat_id for c in self.read()["categories"]
        ):
            raise CustomError(f"no own category {cat_id!r}", 404)

    # ------------------------------------------------------------------ sources
    def add_source(self, src: OwnSource) -> dict[str, Any]:
        with self._locked():
            data = self.read()
            entry = src.as_source()
            data["sources"] = [s for s in data["sources"] if s["id"] != src.id] + [entry]
            self._write(data)
            return entry

    def remove_source(self, src_id: str) -> None:
        with self._locked():
            data = self.read()
            if not any(s["id"] == src_id for s in data["sources"]):
                raise CustomError(f"no own source {src_id!r}", 404)
            data["sources"] = [s for s in data["sources"] if s["id"] != src_id]
            self._write(data)

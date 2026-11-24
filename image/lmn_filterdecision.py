# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The filter decision for one host name: the same code in the control plane and the proxy.

Standard library only. ``image/lmn_filterdecision.py`` is a byte-identical copy that the
image's external ACL helper (``image/lmn-filter-acl``) imports; ``tests/test_filterdecision.py``
fails when the two differ, so the "why is X blocked?" answer of the control plane is the
decision squid makes.

Inputs, all files (ADR-022):

* the instance's ``filter.json`` (written by the control plane only): active categories, the
  chosen variant (sources / strictness) per category, schedules, the categories that fail
  closed and the time zone;
* the instance's ``allowed.domains`` (the admin's exceptions) and the host-wide
  ``protected.domains`` ("never block" for categories);
* the host-wide catalog ``current.sqlite``: domain -> bit mask of *feeds* (one feed = one source
  for one category), with the variants of every category;
* the admin's own categories: ``custom/<id>.domains`` next to the catalog, with their labels in
  ``custom/categories.json``.

Order: exceptions -> search engines whose SafeSearch has no address -> protected list ->
categories (in the instance's order). The own blocklist
(``blocked.domains``) is not decided here: squid matches it natively, as before.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any

FORMAT = 2
FILTER_FORMAT = 1
DAYS = ("mo", "tu", "we", "th", "fr", "sa", "su")
OWN_PREFIX = "own_"
# Decisions. BLOCKING ones block the request; the others let it pass to the rest of squid's chain.
EXCEPTION = "exception"
PROTECTED = "protected"
CATEGORY = "category"
CATALOG_UNAVAILABLE = "catalog_unavailable"
SAFESEARCH_UNAVAILABLE = "safesearch_unavailable"
NONE = "none"
BLOCKING = (CATEGORY, CATALOG_UNAVAILABLE, SAFESEARCH_UNAVAILABLE)


def host_of(value: str) -> str:
    """Lower-cased host without trailing dot or IPv6 brackets; '' for squid's '-' (none)."""
    host = value.strip().lower()
    if host in ("", "-"):
        return ""
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")


def suffixes(host: str) -> list[str]:
    """``a.b.example.org`` -> ``[a.b.example.org, b.example.org, example.org, org]``."""
    labels = host.split(".")
    return [".".join(labels[i:]) for i in range(len(labels))]


def read_domains(path: str) -> frozenset[str]:
    """The names of a ``.domains`` file (one per line, ``#`` comments, leading dot optional)."""
    names: set[str] = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                word = raw.split("#", 1)[0].strip().lower().strip(".")
                if word:
                    names.add(word.split()[0])
    except OSError:
        return frozenset()
    return frozenset(names)


def listed(
    host: str, names: frozenset[str] | set[str], parts: list[str] | None = None
) -> str | None:
    """The entry of ``names`` that covers ``host`` (itself or a parent domain), if any.

    ``parts`` = ``suffixes(host)`` when the caller has them already.
    """
    if not names:
        return None
    for suffix in parts or suffixes(host):
        if suffix in names:
            return suffix
    return None


def _minutes(value: str) -> int:
    hours, _, minutes = value.partition(":")
    return int(hours) * 60 + int(minutes)


@dataclass
class Policy:
    """The parsed ``filter.json`` of one instance plus its exception list."""

    categories: list[str] = field(default_factory=list)
    variants: dict[str, str] = field(default_factory=dict)
    schedules: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    fail_closed: frozenset[str] = frozenset()
    timezone: str = "UTC"
    allowed: frozenset[str] = frozenset()
    # host names of search engines with SafeSearch switched on but no address to send them to:
    # blocked rather than reachable unfiltered
    safesearch_block: frozenset[str] = frozenset()
    broken: str | None = None  # why filter.json could not be used (then: fail closed)

    @classmethod
    def load(cls, filter_path: str, allowed_path: str) -> Policy:
        """Read both files. A missing ``filter.json`` = no filter; an unreadable one = broken."""
        allowed = read_domains(allowed_path)
        try:
            with open(filter_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return cls(allowed=allowed)
        except (OSError, ValueError) as exc:
            return cls(allowed=allowed, broken=f"filter.json unreadable: {exc}")
        try:
            return cls.from_dict(data, allowed)
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            return cls(allowed=allowed, broken=f"filter.json invalid: {exc}")

    @classmethod
    def from_dict(cls, data: dict[str, Any], allowed: frozenset[str]) -> Policy:
        """Unknown keys are ignored (a test build wrote ``exam``; it has no meaning now)."""
        if data.get("format") != FILTER_FORMAT:
            raise ValueError(f"format {data.get('format')!r}, expected {FILTER_FORMAT}")
        return cls(
            categories=[str(c) for c in data.get("categories") or []],
            variants={str(k): str(v) for k, v in (data.get("variants") or {}).items()},
            schedules={str(k): list(v) for k, v in (data.get("schedules") or {}).items()},
            fail_closed=frozenset(str(c) for c in data.get("fail_closed") or []),
            timezone=str(data.get("timezone") or "UTC"),
            allowed=allowed,
            safesearch_block=frozenset(str(h).lower() for h in data.get("safesearch_block") or []),
        )

    def _local(self, now: float) -> datetime.datetime:
        try:
            from zoneinfo import ZoneInfo

            return datetime.datetime.fromtimestamp(now, ZoneInfo(self.timezone))
        except Exception:  # noqa: BLE001 - unknown zone or no tzdata: UTC, never an error
            return datetime.datetime.fromtimestamp(now, datetime.UTC)

    def active_categories(self, now: float) -> list[str]:
        """The categories in force at ``now``: those without a schedule always, the others
        only inside one of their windows (weekday + start <= time < end, local time)."""
        local = None
        active: list[str] = []
        for category in self.categories:
            windows = self.schedules.get(category)
            if not windows:
                active.append(category)
                continue
            if local is None:
                local = self._local(now)
            day = DAYS[local.weekday()]
            minute = local.hour * 60 + local.minute
            for window in windows:
                if day in window.get("days", ()) and (
                    _minutes(window["start"]) <= minute < _minutes(window["end"])
                ):
                    active.append(category)
                    break
        return active


class Catalog:
    """The read-only category catalog (SQLite, built by ``lmnsquid.catalog``)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        self.db.execute("PRAGMA query_only = 1")
        meta = dict(self.db.execute("SELECT k, v FROM meta"))
        if str(meta.get("format")) != str(FORMAT):
            raise ValueError(
                f"catalog format {meta.get('format')!r}, expected {FORMAT}: lmnsquid catalog update"
            )
        self.built = float(meta.get("built") or 0)
        self.labels: dict[str, str] = {}
        self.default_variant: dict[str, str] = {}
        for cat_id, label, default in self.db.execute("SELECT id, label, defvar FROM cats"):
            self.labels[str(cat_id)] = str(label)
            self.default_variant[str(cat_id)] = str(default or "")
        # feed bit -> (source, category)
        self.feeds: dict[int, tuple[str, str]] = {
            int(bit): (str(src), str(cat))
            for bit, src, cat in self.db.execute("SELECT bit, source, category FROM feeds")
        }
        self.variants: dict[str, dict[str, set[str]]] = {}
        for cat, variant, src in self.db.execute("SELECT category, variant, source FROM vars"):
            self.variants.setdefault(str(cat), {}).setdefault(str(variant), set()).add(str(src))
        self.sources: dict[str, tuple[str, str]] = {
            str(sid): (str(name), str(lic))
            for sid, name, lic in self.db.execute("SELECT id, name, license FROM srcs")
        }
        self._masks: dict[tuple[str, str], int] = {}

    def mask(self, category: str, variant: str | None = None) -> int:
        """Feed bits of ``category`` in ``variant`` (unknown/None: the default variant).

        A variant names sources; a source feeding the category that no variant names (an
        admin's own source for it) counts in every variant.
        """
        variants = self.variants.get(category) or {}
        if variant not in variants:
            variant = self.default_variant.get(category, "")
        key = (category, variant or "")
        found = self._masks.get(key)
        if found is not None:
            return found
        chosen = variants.get(variant or "", set())
        named = set().union(*variants.values()) if variants else set()
        mask = 0
        for bit, (src, cat) in self.feeds.items():
            if cat == category and (not variants or src in chosen or src not in named):
                mask |= 1 << bit
        self._masks[key] = mask
        return mask

    def lookup(self, host: str, parts: list[str] | None = None) -> tuple[int, dict[str, int]]:
        """(feed mask, {listed name: its feed mask}) of ``host``."""
        names = parts or suffixes(host)
        marks = ",".join("?" * len(names))
        fmask = 0
        hits: dict[str, int] = {}
        for name, blob in self.db.execute(f"SELECT n, f FROM d WHERE n IN ({marks})", names):
            value = int.from_bytes(blob, "little")
            fmask |= value
            hits[str(name)] = value
        return fmask, hits

    def close(self) -> None:
        self.db.close()


def read_custom(directory: str) -> tuple[dict[str, frozenset[str]], dict[str, str]]:
    """The admin's own categories next to the catalog: ({id: names}, {id: label})."""
    lists: dict[str, frozenset[str]] = {}
    labels: dict[str, str] = {}
    try:
        with open(os.path.join(directory, "categories.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        labels = {str(k): str(v) for k, v in (data or {}).items()}
    except (OSError, ValueError, AttributeError):
        labels = {}
    try:
        entries = os.listdir(directory)
    except OSError:
        return lists, labels
    for entry in entries:
        if entry.startswith(OWN_PREFIX) and entry.endswith(".domains"):
            lists[entry[: -len(".domains")]] = read_domains(os.path.join(directory, entry))
    return lists, labels


@dataclass
class Decision:
    decision: str
    category: str | None = None
    entry: str | None = None  # the list entry or catalog name that decided
    detail: str = ""

    @property
    def blocked(self) -> bool:
        return self.decision in BLOCKING


def decide(
    host: str,
    policy: Policy,
    catalog: Catalog | None,
    now: float,
    catalog_error: str = "",
    custom: dict[str, frozenset[str]] | None = None,
) -> Decision:
    """The filter's verdict for ``host``; see the module docstring for the order."""
    if not host:
        return Decision(NONE)
    if policy.broken:
        # The control plane writes filter.json atomically; a broken one was edited by hand.
        return Decision(CATALOG_UNAVAILABLE, detail=policy.broken)
    parts = suffixes(host)
    entry = listed(host, policy.allowed, parts)
    if entry:
        return Decision(EXCEPTION, entry=entry)
    if host in policy.safesearch_block:
        return Decision(SAFESEARCH_UNAVAILABLE, category="safesearch", entry=host)
    active = policy.active_categories(now)
    if not active:
        return Decision(NONE)
    protected = _protected(catalog, now)
    entry = listed(host, protected, parts)
    if entry:
        return Decision(PROTECTED, entry=entry)
    custom = custom or {}
    fmask, hits = catalog.lookup(host, parts) if catalog is not None else (0, {})
    for category in active:
        own = custom.get(category)
        if own is not None:
            entry = listed(host, own, parts)
            if entry:
                return Decision(CATEGORY, category=category, entry=entry)
        if catalog is None:
            continue
        mask = catalog.mask(category, policy.variants.get(category))
        if fmask & mask:
            entry = next((n for n, f in hits.items() if f & mask), None)
            return Decision(CATEGORY, category=category, entry=entry)
        if not mask and own is None and category in policy.fail_closed:
            # youth protection whose lists never reached the catalog (refused or not yet
            # downloaded): closed, as without a catalog
            return Decision(
                CATALOG_UNAVAILABLE,
                category=category,
                detail=f"no list of {category} in the catalog yet",
            )
    if catalog is None:
        closed = [c for c in active if c in policy.fail_closed]
        if closed:
            return Decision(CATALOG_UNAVAILABLE, category=closed[0], detail=catalog_error)
        return Decision(NONE, detail=f"catalog unavailable, not failing closed: {catalog_error}")
    return Decision(NONE)


# The protected list lives next to the catalog (written with it); read once per file change,
# its mtime looked at no more than every few seconds (a stat per lookup costs a tenth of it).
_PROTECTED: dict[str, tuple[float, float, frozenset[str]]] = {}
PROTECTED_CHECK_SECONDS = 5.0


def protected_path(catalog: Catalog | None, catalog_dir: str | None = None) -> str:
    base = catalog_dir or (os.path.dirname(catalog.path) if catalog else "")
    return os.path.join(base, "protected.domains")


def _protected(catalog: Catalog | None, now: float) -> frozenset[str]:
    path = PROTECTED_FILE or protected_path(catalog)
    cached = _PROTECTED.get(path)
    if cached is not None and 0 <= now - cached[0] < PROTECTED_CHECK_SECONDS:
        return cached[2]
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = -1.0
    if cached is None or cached[1] != mtime:
        cached = (now, mtime, read_domains(path) if mtime >= 0 else frozenset())
    else:
        cached = (now, cached[1], cached[2])
    _PROTECTED[path] = cached
    return cached[2]


# Set by callers that keep the protected list somewhere else than next to the catalog.
PROTECTED_FILE: str | None = None

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Filter settings of one instance: categories with variants, schedules, SafeSearch, exceptions.

Everything lives in the instance's list directory (``<blocklists_dir>/<name>/``, mounted
read-only at ``/etc/squid/lists``, ADR-014), so no container spec changes for it:

* ``filter.json``: what the helper reads (``lmnsquid.filterdecision``), written atomically by
  this module only. No file = the instance has no filter (the state of every instance after
  the upgrade: nothing changes until an admin sets categories).
* ``allowed.domains``: the admin's exceptions, managed like the blocklist.
* ``safesearch.hosts``: ``<address> <name>`` lines for squid's ``hosts_file``; the addresses of
  the SafeSearch services are resolved here, at every change and every container (re)creation;
  a failed lookup keeps the last known address.
"""

from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, field_validator, model_validator

from . import catalog as catalog_mod
from . import filterdecision as fd
from .blocklist import Blocklist, normalize_domain

FILTER_FILE = "filter.json"
ALLOWED_FILE = "allowed.domains"
SAFESEARCH_FILE = "safesearch.hosts"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$|^24:00$")

# The documented SafeSearch services (work/linuxmuster-squid/recherche-filterlisten.md, 3.1).
GOOGLE_VIP = "forcesafesearch.google.com"
YOUTUBE_VIP = {"strict": "restrict.youtube.com", "moderate": "restrictmoderate.youtube.com"}
YOUTUBE_HOSTS = (
    "www.youtube.com",
    "m.youtube.com",
    "youtubei.googleapis.com",
    "youtube.googleapis.com",
    "www.youtube-nocookie.com",
)
BING_VIP = "strict.bing.com"
BING_HOSTS = ("www.bing.com", "bing.com")
DDG_VIP = "safe.duckduckgo.com"
DDG_HOSTS = ("duckduckgo.com", "www.duckduckgo.com")
# Ecosia: "www.ecosia.org is a CNAME to strict-safe-search.ecosia.org" (support article 562,
# 2026-02-11); Brave: "search.brave.com IN CNAME forcesafe.search.brave.com", the main name only
# (safe.search.brave.com/help/safesearch). Certificates via both addresses verified 2026-11-24.
ECOSIA_VIP = "strict-safe-search.ecosia.org"
ECOSIA_HOSTS = ("www.ecosia.org", "ecosia.org")
BRAVE_VIP = "forcesafe.search.brave.com"
BRAVE_HOSTS = ("search.brave.com",)
# Last resort when neither a lookup nor an earlier one gave an address: the addresses the
# services document (Google's example; Ecosia's A record). Bing, DuckDuckGo and Brave document
# none: without an address their search is blocked instead (see safesearch_hosts).
FALLBACK = {
    GOOGLE_VIP: "216.239.38.120",
    "restrict.youtube.com": "216.239.38.120",
    "restrictmoderate.youtube.com": "216.239.38.119",
    ECOSIA_VIP: "77.73.113.2",
}
ADDRESSES_FILE = ".safesearch-addresses.json"  # host-wide last known addresses


def allowed_list(root: str) -> Blocklist:
    """The exceptions of the instances under ``root`` (same format as the blocklist)."""
    return Blocklist(root, ALLOWED_FILE, normalize_domain)


def google_domains() -> list[str]:
    text = (catalog_mod.DATA_DIR / "google-domains.txt").read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip() and line[0] != "#"]


DEFAULT_TIMEZONE = "Europe/Berlin"


def valid_timezone(name: str | None) -> str:
    """``name`` if the system knows the zone, else the default (with schedules in mind)."""
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(str(name))
        return str(name)
    except Exception:  # noqa: BLE001 - unknown zone, no tzdata, None
        return DEFAULT_TIMEZONE


# ------------------------------------------------------------------------------- models
class Window(BaseModel):
    """A time window of a schedule: the category blocks only inside it (local time)."""

    days: list[Literal["mo", "tu", "we", "th", "fr", "sa", "su"]]
    start: str
    end: str

    @field_validator("days")
    @classmethod
    def _v_days(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("at least one day")
        return [d for d in fd.DAYS if d in v]

    @field_validator("start", "end")
    @classmethod
    def _v_time(cls, v: str) -> str:
        if not _TIME_RE.match(v):
            raise ValueError("time as HH:MM")
        return v

    @model_validator(mode="after")
    def _v_order(self) -> "Window":
        if fd._minutes(self.start) >= fd._minutes(self.end):
            raise ValueError("start must be before end")
        return self


class SafeSearch(BaseModel):
    google: bool = False
    youtube: Literal["off", "strict", "moderate"] = "off"
    bing: bool = False
    duckduckgo: bool = False
    ecosia: bool = False
    brave: bool = False

    @property
    def on(self) -> bool:
        return (
            self.google
            or self.youtube != "off"
            or self.bing
            or self.duckduckgo
            or self.ecosia
            or self.brave
        )


class FilterSettings(BaseModel):
    """Body of ``PUT /v1/instances/{name}/filter``.

    ``variants``: the chosen variant (sources / strictness) per category; a category without an
    entry uses its default. The API checks ids against the catalog configuration.
    """

    categories: list[str] = []
    variants: dict[str, str] = {}
    schedules: dict[str, list[Window]] = {}
    safesearch: SafeSearch = SafeSearch()

    @model_validator(mode="after")
    def _v_schedules(self) -> "FilterSettings":
        self.categories = list(dict.fromkeys(self.categories))
        for category, windows in self.schedules.items():
            if category not in self.categories:
                raise ValueError(f"schedule for {category!r}, which is not an active category")
            if len(windows) > 20:
                raise ValueError("at most 20 windows per category")
        self.schedules = {k: v for k, v in self.schedules.items() if v}
        # a variant of a category that is off is kept: switching it on again restores it
        return self


# ------------------------------------------------------------------------------- store
Resolver = Callable[[str], str | None]


def resolve_ipv4(name: str) -> str | None:
    try:
        infos = socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return None
    return str(infos[0][4][0]) if infos else None


def _atomic_write(path: Path, text: str) -> None:
    fd_, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd_, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class FilterStore:
    """Read and write the filter files of the instances under ``root``."""

    def __init__(
        self,
        root: str,
        timezone: str | None = None,
        resolver: Resolver = resolve_ipv4,
    ) -> None:
        self.lists = Blocklist(root)  # for dir_for/ensure (name check, modes)
        self.allowed = allowed_list(root)
        self.timezone = valid_timezone(timezone)
        self.resolver = resolver

    def path(self, name: str) -> Path:
        return self.lists.dir_for(name) / FILTER_FILE

    def read(self, name: str) -> dict[str, Any] | None:
        try:
            data = json.loads(self.path(name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"broken": True}
        return data if isinstance(data, dict) else {"broken": True}

    def settings(self, name: str) -> FilterSettings:
        data = self.read(name) or {}
        if data.get("broken"):
            return FilterSettings()
        return FilterSettings.model_validate(
            {
                k: data.get(k)
                for k in ("categories", "variants", "schedules", "safesearch")
                if k in data
            }
        )

    def write(self, name: str, settings: FilterSettings, fail_closed: set[str]) -> dict[str, Any]:
        """Write ``filter.json`` and ``safesearch.hosts``; return what was written.

        Keys of an older test build (``exam``) are not carried over.
        """
        self.lists.ensure(name)
        previous = self.read(name) or {}
        resolved, hosts, unresolved = self.safesearch_hosts(
            settings.safesearch, previous.get("resolved")
        )
        data = {
            "format": fd.FILTER_FORMAT,
            "categories": settings.categories,
            "variants": dict(settings.variants),
            "schedules": {k: [w.model_dump() for w in v] for k, v in settings.schedules.items()},
            "safesearch": settings.safesearch.model_dump(),
            "fail_closed": sorted(fail_closed & set(settings.categories)),
            "timezone": self.timezone,
            "resolved": resolved,
            # enabled SafeSearch targets without any address: blocked, not left unfiltered
            "safesearch_unresolved": sorted(unresolved),
            "safesearch_block": sorted({h for hs in unresolved.values() for h in hs}),
            "updated": time.time(),
        }
        directory = self.lists.dir_for(name)
        _atomic_write(directory / SAFESEARCH_FILE, hosts)
        _atomic_write(directory / FILTER_FILE, json.dumps(data, indent=1) + "\n")
        return data

    def refresh_safesearch(self, name: str) -> bool:
        """Resolve the SafeSearch addresses again (container (re)creation); True if changed."""
        data = self.read(name)
        if not data or data.get("broken"):
            return False
        safesearch = SafeSearch.model_validate(data.get("safesearch") or {})
        if not safesearch.on:
            return False
        resolved, hosts, unresolved = self.safesearch_hosts(safesearch, data.get("resolved"))
        target = self.lists.dir_for(name) / SAFESEARCH_FILE
        try:
            unchanged = target.read_text(encoding="utf-8") == hosts
        except OSError:
            unchanged = False
        if unchanged and sorted(unresolved) == (data.get("safesearch_unresolved") or []):
            return False
        data["resolved"] = resolved
        data["safesearch_unresolved"] = sorted(unresolved)
        data["safesearch_block"] = sorted({h for hs in unresolved.values() for h in hs})
        _atomic_write(target, hosts)
        _atomic_write(self.path(name), json.dumps(data, indent=1) + "\n")
        return True

    def _host_addresses(self) -> dict[str, str]:
        try:
            data = json.loads((self.lists.root / ADDRESSES_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def safesearch_hosts(
        self, safesearch: SafeSearch, known: dict[str, str] | None
    ) -> tuple[dict[str, str], str, dict[str, tuple[str, ...]]]:
        """(resolved VIP addresses, content of safesearch.hosts, {engine: its host names} of the
        enabled engines without any address) for ``safesearch``.

        An address comes from a lookup now, else from the last one that worked on this host or
        for this instance (both kept), else from the address the service documents.
        """
        known = {**self._host_addresses(), **dict(known or {})}
        resolved: dict[str, str] = {}
        looked_up: dict[str, str] = {}

        def address(vip: str) -> str | None:
            now = self.resolver(vip)
            if now:
                looked_up[vip] = now
            found = now or known.get(vip) or FALLBACK.get(vip)
            if found:
                resolved[vip] = found
            return found

        lines: list[str] = []
        unresolved: dict[str, tuple[str, ...]] = {}
        if safesearch.google:
            ip = address(GOOGLE_VIP)
            if ip:
                for domain in google_domains():
                    lines += [f"{ip} {domain}", f"{ip} www.{domain}", f"{ip} images.{domain}"]
        if safesearch.youtube != "off":
            ip = address(YOUTUBE_VIP[safesearch.youtube])
            if ip:
                lines += [f"{ip} {host}" for host in YOUTUBE_HOSTS]
        for engine, on, vip, hosts in (
            ("bing", safesearch.bing, BING_VIP, BING_HOSTS),
            ("duckduckgo", safesearch.duckduckgo, DDG_VIP, DDG_HOSTS),
            ("ecosia", safesearch.ecosia, ECOSIA_VIP, ECOSIA_HOSTS),
            ("brave", safesearch.brave, BRAVE_VIP, BRAVE_HOSTS),
        ):
            if on:
                ip = address(vip)
                if ip:
                    lines += [f"{ip} {host}" for host in hosts]
                else:
                    unresolved[engine] = hosts
        if looked_up:
            merged = {**self._host_addresses(), **looked_up}
            try:
                _atomic_write(self.lists.root / ADDRESSES_FILE, json.dumps(merged, indent=1))
            except OSError:
                pass  # only the memory of the last addresses is lost
        # One address per name in squid's hosts_file: a later line would replace an earlier one.
        seen: set[str] = set()
        unique: list[str] = []
        for line in lines:
            host = line.split()[1]
            if host not in seen:
                seen.add(host)
                unique.append(line)
        return resolved, "".join(f"{line}\n" for line in unique), unresolved


# ------------------------------------------------------------------------------- views
def summary(
    data: dict[str, Any] | None, catalog_info: dict[str, Any], now: float
) -> dict[str, Any]:
    """The per-instance filter state for status lists (additive fields of /v1/status):
    active category ids, their variants, which of them run on a schedule, the problem."""
    empty = {
        "configured": False,
        "categories": 0,
        "active": [],
        "variants": {},
        "scheduled": [],
        "safesearch": {},
        "problem": None,
    }
    if data is None:
        return empty
    if data.get("broken"):
        return {**empty, "configured": True, "problem": "broken"}
    cats = [str(c) for c in data.get("categories") or []]
    problem = None
    unresolved = [str(e) for e in data.get("safesearch_unresolved") or []]
    if cats:
        if not catalog_info.get("available"):
            problem = (
                "catalog_missing_fail_closed" if data.get("fail_closed") else "catalog_missing"
            )
        elif catalog_info.get("old"):
            problem = "catalog_old"
        elif catalog_info.get("problems_old"):
            problem = "catalog_lists_old"
    if problem is None and unresolved:
        problem = "safesearch_unresolved"
    return {
        "configured": True,
        "categories": len(cats),
        "active": cats,
        "variants": {k: v for k, v in (data.get("variants") or {}).items() if k in cats},
        "scheduled": [c for c in cats if (data.get("schedules") or {}).get(c)],
        "safesearch": data.get("safesearch") or {},
        "problem": problem,
        # why the catalog is unusable (e.g. an older format), for the WebUI's message
        "problem_detail": (
            catalog_info.get("error")
            if problem and "missing" in problem
            else ", ".join(unresolved)
            if problem == "safesearch_unresolved"
            else None
        ),
    }


def explain(
    host: str,
    data: dict[str, Any] | None,
    directory: Path,
    catalog_dir: Path,
    labels: dict[str, str],
    now: float,
) -> dict[str, Any]:
    """Why ``host`` is (not) blocked for the instance whose list directory is ``directory``."""
    name = fd.host_of(host)
    blocked_own = fd.listed(name, fd.read_domains(str(directory / "blocked.domains")))
    noauth = fd.listed(name, fd.read_domains(str(directory / "noauth.domains")))
    allowed = fd.read_domains(str(directory / ALLOWED_FILE))
    if data is None:
        policy = fd.Policy(allowed=allowed)
    elif data.get("broken"):
        policy = fd.Policy(allowed=allowed, broken="filter.json unreadable")
    else:
        policy = fd.Policy.from_dict(data, allowed)
    custom, custom_labels = fd.read_custom(str(catalog_dir / catalog_mod.CUSTOM_DIR))
    labels = {**labels, **custom_labels}
    current = catalog_dir / catalog_mod.CURRENT
    cat: fd.Catalog | None = None
    error = ""
    try:
        cat = fd.Catalog(str(current))
    except Exception as exc:  # noqa: BLE001 - reported as "catalog unavailable"
        error = "no catalog" if not current.exists() else str(exc)
    fd.PROTECTED_FILE = str(catalog_dir / "protected.domains")
    listed_in: dict[str, dict[str, Any]] = {}
    sources: dict[str, dict[str, str]] = {}
    try:
        verdict = fd.decide(name, policy, cat, now, error, custom)
        if cat is not None:
            _fmask, hits = cat.lookup(name)
            for entry, fmask in hits.items():
                for bit, (src, cid) in cat.feeds.items():
                    if not fmask & (1 << bit):
                        continue
                    row = listed_in.setdefault(
                        cid,
                        {
                            "category": cid,
                            "label": labels.get(cid, cid),
                            "active": cid in policy.categories,
                            "entries": set(),
                            "sources": set(),
                            "in_variant": False,
                            "variants": set(),
                        },
                    )
                    row["entries"].add(entry)
                    row["sources"].add(src)
                    if fmask & cat.mask(cid, policy.variants.get(cid)):
                        row["in_variant"] = True
                    for variant in cat.variants.get(cid) or {}:
                        if fmask & (1 << bit) & cat.mask(cid, variant):
                            row["variants"].add(variant)
                    sname, lic = cat.sources.get(src, (src, "?"))
                    sources[src] = {"id": src, "name": sname, "license": lic}
        for cid, names in custom.items():
            own_entry = fd.listed(name, names)
            if own_entry:
                listed_in[cid] = {
                    "category": cid,
                    "label": labels.get(cid, cid),
                    "active": cid in policy.categories,
                    "entries": {own_entry},
                    "sources": {"own"},
                    "in_variant": True,
                    "variants": set(),
                }
    finally:
        if cat is not None:
            cat.close()
    blocked = bool(blocked_own and verdict.decision != fd.EXCEPTION) or verdict.blocked
    if blocked_own and verdict.decision == fd.EXCEPTION:
        rule = "exception"  # an exception beats the own blocklist (squid.conf)
    elif verdict.blocked:
        rule = verdict.decision
    elif blocked_own:
        rule = "blocklist"
    else:
        rule = verdict.decision
    return {
        "host": name,
        "blocked": blocked,
        "rule": rule,
        "category": verdict.category,
        "category_label": labels.get(verdict.category or "", verdict.category),
        "entry": verdict.entry or blocked_own,
        "detail": verdict.detail,
        "own_blocklist": blocked_own,
        "noauth": noauth,
        "listed_in": [
            {
                **row,
                "entries": sorted(row["entries"]),
                "sources": sorted(row["sources"]),
                "variants": sorted(row["variants"]),
            }
            for row in listed_in.values()
        ],
        "sources": list(sources.values()),
        "active_categories": policy.active_categories(now),
    }


def parse_stats(text: str, days: int, now: float) -> dict[str, Any]:
    """``<YYYY-MM-DD> <category> <count>`` lines -> per day and in total, newest day first."""
    first = time.strftime("%Y-%m-%d", time.localtime(now - (days - 1) * 86400))
    per_day: dict[str, dict[str, int]] = {}
    total: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or not parts[2].isdigit() or parts[0] < first:
            continue
        day, category, count = parts[0], parts[1], int(parts[2])
        per_day.setdefault(day, {})[category] = per_day.get(day, {}).get(category, 0) + count
        total[category] = total.get(category, 0) + count
    return {
        "days": [{"date": d, "categories": per_day[d]} for d in sorted(per_day, reverse=True)],
        "total": total,
    }

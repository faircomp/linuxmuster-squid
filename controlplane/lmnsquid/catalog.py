# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The host-wide category catalog: download the list sources, build one SQLite file (ADR-022).

``<catalog_dir>/current.sqlite`` (a symlink to ``catalog-<timestamp>.sqlite``) maps every listed
domain to a bit mask of *feeds*: one feed is one source for one category (UT1's archive feeds
many categories). The table ``vars`` holds each category's variants (which sources), so the
helper in the container decides from this file and the instance's ``filter.json`` alone. The
directory is mounted read-only into every container at ``/etc/squid/catalog``; the helper there
opens the file read-only and notices a new version by itself.

What is built: the default variant of every category outside the expert group, every source
that an instance on this host uses (its chosen variant, an expert category), the admin's own
sources, and UT1's archive (one download for all its categories). Other sources are not
downloaded. A setting that needs a source the catalog lacks starts an update (``api.py``).

The build streams: each source is parsed line by line into ``name<TAB>feed bit`` lines on disk,
GNU ``sort`` (external merge sort, bounded buffer) orders them, and the sorted stream is merged
and inserted in order. No list is held in memory, whatever its size.

Safety (decision 7 of the task): a source that cannot be downloaded falls back to its last
download; a source with fewer entries than its ``min_entries`` or a feed that shrinks by more
than half against the active catalog stops the build, and the active catalog stays. A new file is
checked (``PRAGMA quick_check``, opened like the helper does) before the symlink is switched
atomically; the previous version is kept for a rollback.

Runs as ``lmnsquid-catalog update`` (systemd timer, as user lmnsquid) or started by the API
(``POST /v1/catalog/update``); one build at a time (flock).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as dist_version
from pathlib import Path
from typing import IO, Any

import yaml

from . import filterdecision

log = logging.getLogger("lmnsquid.catalog")

DATA_DIR = Path(__file__).parent / "data"
CURRENT = "current.sqlite"
STATUS = "status.json"
CUSTOM_DIR = "custom"
EXPERT = "expert"
OWN = "own"
MAX_DOWNLOAD = 512 * 1024 * 1024
MAX_AGE_DAYS = 7
MAX_FEEDS = 1024
SHRINK_LIMIT = 0.5  # a feed below half of its previous size stops the build
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_NAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")
_SINGLE_RE = re.compile(rf"^{_LABEL}$")
_IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
CATEGORY_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
FORMATS = ("ut1-tar", "domains", "adblock", "rpz")


class CatalogError(Exception):
    """A build that must not replace the active catalog (the reason is reported)."""


class Busy(Exception):
    """Another build holds the lock."""


# --------------------------------------------------------------------------- configuration
@dataclass
class Config:
    groups: list[dict[str, Any]]
    categories: list[dict[str, Any]]
    sources: list[dict[str, Any]]
    profiles: dict[str, dict[str, Any]]

    def category(self, cat_id: str) -> dict[str, Any] | None:
        return next((c for c in self.categories if c["id"] == cat_id), None)

    def source(self, src_id: str) -> dict[str, Any] | None:
        return next((s for s in self.sources if s["id"] == src_id), None)

    @property
    def category_ids(self) -> list[str]:
        return [c["id"] for c in self.categories]

    @property
    def fail_closed(self) -> set[str]:
        return {c["id"] for c in self.categories if c.get("fail_closed")}

    def feeding(self, cat_id: str) -> list[str]:
        """Ids of the sources that feed ``cat_id``."""
        return [s["id"] for s in self.sources if cat_id in source_targets(s)]

    def default_variant(self, cat_id: str) -> str:
        cat = self.category(cat_id) or {}
        variants = cat.get("variants") or []
        return next((v["id"] for v in variants if v.get("default")), "")

    def sources_for(self, cat_id: str, variant: str | None = None) -> list[str]:
        """The sources ``cat_id`` uses in ``variant`` (unknown/None: the default): the
        variant's sources plus every feeding source no variant names."""
        cat = self.category(cat_id) or {}
        variants = {v["id"]: v for v in cat.get("variants") or []}
        feeding = self.feeding(cat_id)
        if not variants:
            return feeding
        chosen = variants.get(variant or "") or variants[self.default_variant(cat_id)]
        named = {s for v in variants.values() for s in v["sources"]}
        return [s for s in feeding if s in chosen["sources"] or s not in named]


def source_targets(src: dict[str, Any]) -> list[str]:
    """The school categories a source feeds."""
    return list(dict.fromkeys((src.get("map") or {}).values())) or [src.get("category")]


def _read_yaml(path: str | None) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    loaded = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise CatalogError(f"{path}: not a mapping")
    return loaded


def load_config(admin_file: str | None = None, custom_file: str | None = None) -> Config:
    """The packaged ``sources.yml``, the admin's hand-written ``catalog.yml`` and the own
    sources and categories made through the API (``catalog-custom.yml``), in this order.

    Keys of both files: ``sources`` (same id = replace, new id = add), ``disable_sources``,
    ``categories`` (new ones, or changed labels), ``profiles``.
    """
    data = yaml.safe_load((DATA_DIR / "sources.yml").read_text(encoding="utf-8"))
    categories = {c["id"]: dict(c) for c in data["categories"]}
    sources = {s["id"]: dict(s) for s in data["sources"]}
    profiles = dict(data.get("profiles", {}))
    for extra, origin in ((_read_yaml(admin_file), "admin"), (_read_yaml(custom_file), "custom")):
        for cat in extra.get("categories") or []:
            merged = {**categories.get(str(cat["id"]), {"group": OWN}), **cat}
            merged.setdefault("origin", origin)
            categories[str(cat["id"])] = merged
        for src in extra.get("sources") or []:
            sources[str(src["id"])] = {**dict(src), "origin": origin}
        for sid in extra.get("disable_sources") or []:
            sources.pop(str(sid), None)
        profiles.update(extra.get("profiles") or {})
    config = Config(
        list(data["groups"]), list(categories.values()), list(sources.values()), profiles
    )
    _validate(config)
    return config


def _validate(config: Config) -> None:
    ids = config.category_ids
    groups = {g["id"] for g in config.groups}
    for cat in config.categories:
        if not CATEGORY_ID_RE.match(str(cat.get("id", ""))) or cat.get("group") not in groups:
            raise CatalogError(f"invalid category {cat!r}")
        if not cat.get("label"):
            raise CatalogError(f"category {cat['id']}: label missing")
    for src in config.sources:
        if not SOURCE_ID_RE.match(str(src.get("id", ""))):
            raise CatalogError(f"invalid source id {src.get('id')!r}")
        for target in source_targets(src):
            if target not in ids:
                raise CatalogError(f"source {src['id']}: unknown category {target!r}")
        if src.get("format") not in FORMATS:
            raise CatalogError(f"source {src['id']}: unknown format {src.get('format')!r}")
        if bool(src.get("url")) == bool(src.get("path")):
            raise CatalogError(f"source {src['id']}: needs exactly one of url and path")
        if src.get("url") and not str(src["url"]).startswith("https://"):
            raise CatalogError(f"source {src['id']}: only https:// URLs")
    for cat in config.categories:
        variants = cat.get("variants") or []
        if not variants:
            continue
        if sum(1 for v in variants if v.get("default")) != 1:
            raise CatalogError(f"category {cat['id']}: exactly one default variant")
        # a variant may name a source an admin disabled: it then simply has fewer sources
    for pid, profile in config.profiles.items():
        for cat_id in profile.get("categories") or []:
            if cat_id not in ids:
                raise CatalogError(f"profile {pid}: unknown category {cat_id!r}")


def needed_sources(config: Config, selections: Iterable[dict[str, Any]]) -> list[str]:
    """Sources to download: the defaults of every category outside the expert and own groups,
    what ``selections`` (the instances' filter.json) use, every own source of the admin."""
    needed: set[str] = set()
    for cat in config.categories:
        if cat["group"] not in (EXPERT, OWN):
            needed.update(config.sources_for(cat["id"]))
    for selection in selections:
        variants = selection.get("variants") or {}
        for cat_id in selection.get("categories") or []:
            if config.category(cat_id):
                needed.update(config.sources_for(cat_id, variants.get(cat_id)))
    needed.update(s["id"] for s in config.sources if s.get("origin") in ("admin", "custom"))
    return [s["id"] for s in config.sources if s["id"] in needed]


def selections_of(blocklists_dir: Path | None) -> list[dict[str, Any]]:
    if blocklists_dir is None:
        return []
    return [read_json(p) for p in sorted(blocklists_dir.glob("*/filter.json"))]


# ----------------------------------------------------------------------------- parsing
def normalize_name(raw: str, allow_single_label: bool = False) -> str | None:
    """One list entry as a lower-case ASCII domain with at least two labels, or ``None``.

    IP addresses are dropped, single labels too (``com`` would put a whole top-level domain
    into a category) unless the source is a list of top-level domains on purpose.
    """
    name = raw.strip().lower().strip(".")
    if not name or len(name) > 253:
        return None
    if not name.isascii():
        try:
            name = name.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if _IPV4_RE.match(name):
        return None
    if _NAME_RE.match(name) or (allow_single_label and _SINGLE_RE.match(name)):
        return name
    return None


def parse_line(line: str, fmt: str, allow_single_label: bool = False) -> str | None:
    """The domain a line of a ``domains``/``adblock``/``rpz`` list names, else ``None``."""
    text = line.strip()
    if not text or text[0] in "#!;":
        return None
    if fmt == "adblock":
        if text.startswith("@@") or not text.startswith("||"):
            return None
        text = text[2:].split("^", 1)[0]
        if "/" in text or "*" in text:
            return None
        return normalize_name(text)
    if fmt == "rpz":
        parts = text.split()
        if len(parts) < 3 or parts[0].startswith("$") or parts[0] == "@":
            return None
        if parts[1].upper() != "CNAME" or parts[2] not in (".", "*."):
            if not (len(parts) > 3 and parts[2].upper() == "CNAME" and parts[3] in (".", "*.")):
                return None
        return normalize_name(parts[0].removeprefix("*."))
    # domains: tolerant of hosts lines, wildcards, adblock style and inline comments
    text = text.split("#", 1)[0].strip()
    parts = text.split()
    if not parts:
        return None
    if len(parts) >= 2 and (parts[0] in ("0.0.0.0", "127.0.0.1", "::", "::1")):
        text = parts[1]
    else:
        text = parts[0]
    if text.startswith("||"):
        text = text[2:].split("^", 1)[0]
    return normalize_name(text.removeprefix("*."), allow_single_label)


def iter_lines(stream: IO[bytes]) -> Iterator[str]:
    for raw in stream:
        yield raw.decode("utf-8", errors="replace")


def iter_source(src: dict[str, Any], path: str) -> Iterator[tuple[str, str]]:
    """``(domain, category id)`` of every entry of a downloaded source."""
    if src["format"] == "ut1-tar":
        mapping: dict[str, str] = src["map"]
        with tarfile.open(path, "r|gz") as tar:
            for member in tar:
                parts = member.name.split("/")
                if not member.isfile() or len(parts) != 3 or parts[2] != "domains":
                    continue
                category = mapping.get(parts[1])
                if category is None:
                    continue
                stream = tar.extractfile(member)
                if stream is None:
                    continue
                for line in iter_lines(stream):
                    name = parse_line(line, "domains")
                    if name:
                        yield name, category
        return
    single = bool(src.get("allow_single_label"))
    with open(path, "rb") as fh:
        for line in iter_lines(fh):
            name = parse_line(line, src["format"], single)
            if name:
                yield name, src["category"]


# ----------------------------------------------------------------------------- download
class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not str(newurl).startswith("https://"):
            raise urllib.error.HTTPError(newurl, code, "redirect away from https", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _user_agent() -> str:
    try:
        return f"linuxmuster-squid/{dist_version('lmnsquid')}"
    except PackageNotFoundError:
        return "linuxmuster-squid"


def fetch(src: dict[str, Any], cache_dir: Path, state: dict[str, Any]) -> tuple[str, str]:
    """Download ``src`` into the cache (conditional GET); return (path, how).

    ``how`` is ``downloaded``, ``unchanged`` (304) or ``cached: <error>`` (download failed,
    the previous one is used). Raises :class:`CatalogError` when there is nothing to use.
    """
    if src.get("path"):
        path = src["path"]
        return (path if os.path.isabs(path) else str(DATA_DIR / path)), "local"
    target = cache_dir / f"{src['id']}.download"
    limit = int(src.get("max_bytes") or MAX_DOWNLOAD)
    known = state.get(src["id"]) or {}
    request = urllib.request.Request(src["url"], headers={"User-Agent": _user_agent()})
    if target.is_file() and known.get("url") == src["url"]:
        if known.get("etag"):
            request.add_header("If-None-Match", known["etag"])
        if known.get("last_modified"):
            request.add_header("If-Modified-Since", known["last_modified"])
    opener = urllib.request.build_opener(_HttpsOnly())
    try:
        with opener.open(request, timeout=120) as resp:
            fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=f".{src['id']}.", suffix=".tmp")
            size = 0
            try:
                with os.fdopen(fd, "wb") as out:
                    while chunk := resp.read(1 << 20):
                        size += len(chunk)
                        if size > limit:
                            raise CatalogError(f"{src['id']}: larger than {limit} bytes")
                        out.write(chunk)
                os.replace(tmp, target)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
            state[src["id"]] = {
                "url": src["url"],
                "etag": resp.headers.get("ETag"),
                "last_modified": resp.headers.get("Last-Modified"),
                "fetched": time.time(),
            }
            return str(target), "downloaded"
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and target.is_file():
            known["checked"] = time.time()
            return str(target), "unchanged"
        error = f"HTTP {exc.code}"
    except (OSError, urllib.error.URLError) as exc:
        error = str(getattr(exc, "reason", exc))
    if target.is_file() and known.get("url") == src["url"]:
        return str(target), f"cached: {error}"
    raise CatalogError(f"{src['id']}: download failed ({error}) and no earlier download")


# ----------------------------------------------------------------------------- building
def _previous_counts(catalog_dir: Path) -> dict[str, int]:
    """Entries per feed (``source/category``) of the active catalog."""
    current = catalog_dir / CURRENT
    if not current.exists():
        return {}
    try:
        db = sqlite3.connect(f"file:{current}?mode=ro", uri=True)
        try:
            return {
                f"{s}/{c}": int(n)
                for s, c, n in db.execute("SELECT source, category, count FROM feeds")
            }
        finally:
            db.close()
    except sqlite3.Error:
        return {}


def _merge(sorted_file: str, bits: dict[tuple[str, str], int]) -> Iterator[tuple[str, int]]:
    name: str | None = None
    feeds = 0
    with open(sorted_file, encoding="ascii") as fh:
        for line in fh:
            n, src, cat = line.rstrip("\n").split("\t")
            if n != name:
                if name is not None:
                    yield name, feeds
                name, feeds = n, 0
            feeds |= 1 << bits[(src, cat)]
    if name is not None:
        yield name, feeds


def _bits(value: int) -> Iterator[int]:
    while value:
        low = value & -value
        yield low.bit_length() - 1
        value ^= low


Fallback = Callable[[dict[str, Any], str], "str | None"]


def _parse_source(src: dict[str, Any], path: str, index: int, out_file: Path) -> dict[str, int]:
    """Parse one source into ``name<TAB>index<TAB>category`` lines; entries per category."""
    counts: dict[str, int] = {}
    with open(out_file, "w", encoding="ascii") as out:
        for name, category in iter_source(src, path):
            out.write(f"{name}\t{index}\t{category}\n")
            counts[category] = counts.get(category, 0) + 1
    return counts


def check_source(src: dict[str, Any], counts: dict[str, int], previous: dict[str, int]) -> None:
    """Refuse a parse with fewer than ``min_entries`` or a feed shrinking by more than half
    against the active catalog (``previous``: entries per ``source/category``)."""
    total = sum(counts.values())
    if total < int(src.get("min_entries", 1)):
        raise CatalogError(f"{total} entries, fewer than min_entries {src.get('min_entries')}")
    prefix = f"{src['id']}/"
    for key, before in previous.items():
        if not key.startswith(prefix):
            continue
        after = counts.get(key[len(prefix) :], 0)
        if before >= 100 and after < before * SHRINK_LIMIT:
            raise CatalogError(
                f"{key} would shrink from {before} to {after} entries "
                f"(more than {int((1 - SHRINK_LIMIT) * 100)} %): download suspicious"
            )


def build_file(
    config: Config,
    inputs: Iterable[tuple[dict[str, Any], str]],
    target: Path,
    work: Path,
    fetched: dict[str, dict[str, Any]] | None = None,
    previous: dict[str, int] | None = None,
    fallback: Fallback | None = None,
) -> dict[str, Any]:
    """Write the catalog of ``inputs`` (source, downloaded path) to ``target``; return counts.

    Every source is parsed and checked on its own (:func:`check_source`). One that fails --
    unreadable, too few entries, shrinking by more than half -- does not stop the build:
    ``fallback(src, reason)`` may name its last good data, which is parsed and checked the same
    way; without one the source is left out. ``problems`` in the result names each such source.
    """
    fetched = fetched or {}
    previous = previous or {}
    inputs = list(inputs)
    fingerprint = inputs_fingerprint(config, inputs)
    feed_bits: dict[tuple[str, str], int] = {}
    feed_rows: list[tuple[int, str, str]] = []
    source_rows: list[tuple[Any, ...]] = []
    problems: dict[str, dict[str, Any]] = {}
    parsed: list[Path] = []
    for index, (src, path) in enumerate(inputs):
        out_file = work / f"source-{index}.tsv"
        candidates: list[str] = [path]
        error = ""
        used: str | None = None
        counts: dict[str, int] = {}
        while candidates:
            candidate = candidates.pop(0)
            try:
                counts = _parse_source(src, candidate, index, out_file)
                check_source(src, counts, previous)
                used = candidate
                break
            except Exception as exc:  # noqa: BLE001 - any broken source: isolate it
                out_file.unlink(missing_ok=True)
                if not error:
                    error = str(exc)
                    log.warning("source %s refused: %s", src["id"], error)
                    alternative = fallback(src, error) if fallback else None
                    if alternative and alternative != candidate:
                        candidates.append(alternative)
        if error:
            problems[src["id"]] = {"error": error, "stale": used is not None}
        if used is None:
            continue
        parsed.append(out_file)
        for category in counts:
            key = (str(index), category)
            if len(feed_bits) >= MAX_FEEDS:
                raise CatalogError(f"more than {MAX_FEEDS} feeds")
            feed_bits[key] = len(feed_bits)
            feed_rows.append((feed_bits[key], src["id"], category))
        info = fetched.get(src["id"]) or {}
        source_rows.append(
            (
                src["id"],
                src["name"],
                src["license"],
                src.get("url") or "",
                src.get("homepage") or "",
                sum(counts.values()),
                info.get("fetched"),
                info.get("last_modified"),
            )
        )
    if not parsed:
        raise CatalogError(
            "no source could be used: "
            + "; ".join(f"{k}: {v['error']}" for k, v in problems.items())
        )
    sorted_file = work / "entries.sorted"
    subprocess.run(
        [
            "sort",
            "-S",
            "64M",
            "-T",
            str(work),
            "-t",
            "\t",
            "-k1,1",
            "-o",
            str(sorted_file),
            *[str(f) for f in parsed],
        ],
        check=True,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
    )
    for f in parsed:
        f.unlink()
    nbytes = max(1, (len(feed_bits) + 7) // 8)
    feed_cat = {bit: cat for (_idx, cat), bit in feed_bits.items()}
    feed_src = {bit: src for bit, src, _cat in feed_rows}
    # every (category, variant) as a feed mask, for the counts
    var_masks: dict[str, list[tuple[str, int]]] = {}
    var_rows: list[tuple[str, str, str]] = []
    for cat in config.categories:
        variants = cat.get("variants") or [{"id": "", "sources": config.feeding(cat["id"])}]
        for variant in variants:
            srcs = set(config.sources_for(cat["id"], variant["id"] or None))
            mask = 0
            for (_idx, category), bit in feed_bits.items():
                if category == cat["id"] and feed_src[bit] in srcs:
                    mask |= 1 << bit
            var_masks.setdefault(cat["id"], []).append((variant["id"], mask))
            if variant["id"]:
                var_rows += [(cat["id"], variant["id"], s) for s in variant["sources"]]
    feed_counts = dict.fromkeys(feed_bits.values(), 0)
    var_counts: dict[tuple[str, str], int] = {
        (c, v): 0 for c, vs in var_masks.items() for v, _m in vs
    }
    db = sqlite3.connect(target)
    try:
        db.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-16000;"
            "CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);"
            "CREATE TABLE cats(id TEXT PRIMARY KEY, label TEXT, grp TEXT, fail_closed INTEGER,"
            " defvar TEXT);"
            "CREATE TABLE feeds(bit INTEGER PRIMARY KEY, source TEXT, category TEXT,"
            " count INTEGER);"
            "CREATE TABLE vars(category TEXT, variant TEXT, source TEXT);"
            "CREATE TABLE varcounts(category TEXT, variant TEXT, count INTEGER);"
            "CREATE TABLE srcs(id TEXT PRIMARY KEY, name TEXT, license TEXT, url TEXT,"
            " homepage TEXT, count INTEGER, fetched REAL, last_modified TEXT);"
            "CREATE TABLE d(n TEXT PRIMARY KEY, f BLOB) WITHOUT ROWID;"
        )

        def rows() -> Iterator[tuple[str, bytes]]:
            for name, feeds in _merge(str(sorted_file), feed_bits):
                cats = set()
                for bit in _bits(feeds):
                    feed_counts[bit] += 1
                    cats.add(feed_cat[bit])
                for cat_id in cats:
                    for variant, mask in var_masks.get(cat_id, ()):
                        if feeds & mask:
                            var_counts[(cat_id, variant)] += 1
                yield name, feeds.to_bytes(nbytes, "little")

        db.executemany("INSERT INTO d VALUES (?, ?)", rows())
        total = db.execute("SELECT count(*) FROM d").fetchone()[0]
        db.executemany(
            "INSERT INTO cats VALUES (?, ?, ?, ?, ?)",
            [
                (
                    c["id"],
                    c["label"],
                    c["group"],
                    int(bool(c.get("fail_closed"))),
                    config.default_variant(c["id"]),
                )
                for c in config.categories
            ],
        )
        db.executemany(
            "INSERT INTO feeds VALUES (?, ?, ?, ?)",
            [(bit, s, c, feed_counts[bit]) for bit, s, c in feed_rows],
        )
        db.executemany("INSERT INTO vars VALUES (?, ?, ?)", var_rows)
        db.executemany(
            "INSERT INTO varcounts VALUES (?, ?, ?)",
            [(c, v, n) for (c, v), n in var_counts.items()],
        )
        db.executemany("INSERT INTO srcs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", source_rows)
        db.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("format", str(filterdecision.FORMAT)),
                ("built", str(time.time())),
                ("domains", str(total)),
                ("builder", _user_agent()),
                ("inputs", fingerprint),
            ],
        )
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise CatalogError("the new catalog failed the SQLite quick_check")
    finally:
        db.close()
        sorted_file.unlink(missing_ok=True)
    default_counts = {c: var_counts.get((c, config.default_variant(c)), 0) for c in var_masks}
    return {
        "domains": total,
        "feeds": len(feed_bits),
        "categories": default_counts,
        "feed_counts": {f"{s}/{c}": feed_counts[b] for b, s, c in feed_rows},
        "problems": problems,
    }


def inputs_fingerprint(config: Config, inputs: Iterable[tuple[dict[str, Any], str]]) -> str:
    """What a catalog is built from: the configuration (categories, variants, sources) and,
    per used source, the hash of its file's content (a download that brings the same bytes
    again, e.g. a broken source refused every night, changes nothing)."""
    digest = hashlib.sha256()
    digest.update(str(filterdecision.FORMAT).encode())
    digest.update(
        json.dumps(
            [config.groups, config.categories, config.sources], sort_keys=True, default=str
        ).encode()
    )
    for src, path in inputs:
        file_hash = hashlib.sha256()
        try:
            with open(path, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    file_hash.update(chunk)
            ident = file_hash.hexdigest()
        except OSError:
            ident = "missing"
        digest.update(f"\n{src['id']}={ident}".encode())
    return digest.hexdigest()


def _current_inputs(catalog_dir: Path) -> str | None:
    current = catalog_dir / CURRENT
    if not current.exists():
        return None
    try:
        db = sqlite3.connect(f"file:{current}?mode=ro", uri=True)
        try:
            row = db.execute("SELECT v FROM meta WHERE k='inputs'").fetchone()
            fmt = db.execute("SELECT v FROM meta WHERE k='format'").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    if not row or not fmt or str(fmt[0]) != str(filterdecision.FORMAT):
        return None
    return str(row[0])


def check_shrink(new: dict[str, int], old: dict[str, int]) -> None:
    """Feeds present before and now: none may lose more than half of its entries."""
    for key, before in old.items():
        if key not in new:
            continue  # no longer built (nobody uses it): not a shrink
        after = new[key]
        if before >= 100 and after < before * SHRINK_LIMIT:
            raise CatalogError(
                f"{key} would shrink from {before} to {after} entries "
                f"(more than {int((1 - SHRINK_LIMIT) * 100)} %): download suspicious, "
                "the active catalog stays"
            )


def publish(catalog_dir: Path, built: Path) -> Path:
    """Move ``built`` into place and switch ``current.sqlite`` atomically; keep one previous."""
    stamp = time.strftime("%Y%m%d%H%M%S")
    final = catalog_dir / f"catalog-{stamp}.sqlite"
    os.chmod(built, 0o644)
    os.replace(built, final)
    link_tmp = catalog_dir / f".{CURRENT}.tmp"
    link_tmp.unlink(missing_ok=True)
    os.symlink(final.name, link_tmp)
    os.replace(link_tmp, catalog_dir / CURRENT)
    versions = sorted(catalog_dir.glob("catalog-*.sqlite"))
    for old in versions[:-2]:
        old.unlink(missing_ok=True)
    return final


def write_protected(catalog_dir: Path, admin_file: str | None) -> list[str]:
    """Merge the packaged and the admin's protected list into the catalog directory."""
    names: set[str] = set()
    for path in [str(DATA_DIR / "protected.domains"), admin_file]:
        if path:
            names |= {
                n for n in (normalize_name(x) for x in filterdecision.read_domains(path)) if n
            }
    content = "".join(f"{n}\n" for n in sorted(names))
    target = catalog_dir / "protected.domains"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    if target.is_file() and target.read_text(encoding="utf-8") == content:
        return sorted(names)
    fd, tmp = tempfile.mkstemp(dir=catalog_dir, prefix=".protected.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    return sorted(names)


# ----------------------------------------------------------------------------- the run
@dataclass
class Paths:
    catalog_dir: Path
    cache_dir: Path
    admin_config: str | None = None
    protected_file: str | None = None
    catalog_url: str | None = None
    custom_file: str | None = None
    blocklists_dir: Path | None = None

    def config(self) -> Config:
        return load_config(self.admin_config, self.custom_file)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


@contextlib.contextmanager
def build_lock(cache_dir: Path) -> Iterator[None]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    with open(cache_dir / "build.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("a catalog build is already running") from None
        yield


def is_building(cache_dir: Path) -> bool:
    if not cache_dir.is_dir():
        return False
    try:
        with build_lock(cache_dir):
            return False
    except Busy:
        return True


def update(paths: Paths) -> dict[str, Any]:
    """One complete update; the result is also written to ``<cache_dir>/status.json``."""
    started = time.time()
    with build_lock(paths.cache_dir):
        status_file = paths.cache_dir / STATUS
        previous = read_json(status_file)
        _write_json(status_file, {**previous, "state": "running", "started": started})
        result: dict[str, Any] = {"started": started}
        try:
            paths.catalog_dir.mkdir(parents=True, exist_ok=True)
            write_protected(paths.catalog_dir, paths.protected_file)
            if paths.catalog_url:
                result.update(_update_from_mirror(paths))
            else:
                result.update(_update_from_sources(paths))
            result["state"] = "ok"
            result["last_success"] = time.time()
        except Exception as exc:  # noqa: BLE001 - every failure keeps the active catalog
            log.error("catalog update failed: %s", exc)
            result["state"] = "failed"
            result["error"] = str(exc)
            result["last_success"] = previous.get("last_success")
        result["finished"] = time.time()
        result["duration"] = round(result["finished"] - started, 1)
        result["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result["peak_rss_children_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        _write_json(status_file, result)
        return result


def _good(cache_dir: Path, src_id: str) -> Path:
    """The last download of ``src_id`` that passed its checks (kept beside the current one)."""
    return cache_dir / f"{src_id}.good"


def _same_file(path: str, other: Path) -> bool:
    try:
        if os.path.realpath(path) == os.path.realpath(other):
            return False  # the fallback itself, not a fresh download
        with open(path, "rb") as a, open(other, "rb") as b:
            while True:
                x, y = a.read(1 << 20), b.read(1 << 20)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def _keep_good(path: str, good: Path) -> None:
    if os.path.realpath(path) == os.path.realpath(good):
        return
    # a copy, not a hard link: whatever writes the next download must not reach the good one
    tmp = good.with_name(f".{good.name}.tmp")
    shutil.copyfile(path, tmp)
    os.replace(tmp, good)


def _prune_cache(cache_dir: Path, wanted: set[str], state: dict[str, Any]) -> None:
    """Downloads of sources no instance uses any more go (the cache stays bounded)."""
    for path in cache_dir.iterdir():
        stem, dot, ext = path.name.partition(".")
        if dot and ext in ("download", "good") and stem not in wanted:
            path.unlink(missing_ok=True)
    for src_id in [k for k in state if k not in wanted]:
        del state[src_id]


def _update_from_sources(paths: Paths) -> dict[str, Any]:
    config = paths.config()
    cache = paths.cache_dir
    state_file = cache / "sources-state.json"
    state = read_json(state_file)
    health = read_json(cache / "feeds-state.json")  # per source: failing since, last error
    wanted = set(needed_sources(config, selections_of(paths.blocklists_dir)))
    inputs: list[tuple[dict[str, Any], str]] = []
    fetched: dict[str, str] = {}
    failed_download: dict[str, str] = {}
    for src in config.sources:
        if src["id"] not in wanted:
            continue
        try:
            path, how = fetch(src, cache, state)
        except CatalogError as exc:
            # nothing downloaded now: the last good data, if any, is all there is
            good = _good(cache, src["id"])
            failed_download[src["id"]] = str(exc)
            fetched[src["id"]] = "failed"
            if good.is_file():
                inputs.append((src, str(good)))
            continue
        inputs.append((src, path))
        fetched[src["id"]] = how
        if how.startswith("cached:"):
            failed_download[src["id"]] = how[len("cached: ") :]
    _prune_cache(cache, wanted, state)
    _write_json(state_file, state)

    def fallback(src: dict[str, Any], reason: str) -> str | None:
        # A refused download must not be served again by a 304: forget it, the next run
        # downloads in full; the last good data stands in meanwhile.
        if not src.get("path"):
            (cache / f"{src['id']}.download").unlink(missing_ok=True)
            state.pop(src["id"], None)
            _write_json(state_file, state)
        good = _good(cache, src["id"])
        return str(good) if good.is_file() else None

    # Every source unchanged (304, same local file), the same set of sources and the same
    # configuration: the active catalog is exactly what a build would produce.
    if inputs_fingerprint(config, inputs) == _current_inputs(paths.catalog_dir):
        # the same inputs as the active catalog: its sources' problems stand as they were,
        # unless the source now delivered exactly its last good data again (fixed)
        current = dict((src["id"], path) for src, path in inputs)
        problems = {
            k: {"error": v.get("error", ""), "stale": bool(v.get("stale"))}
            for k, v in health.items()
            if k in wanted
            and isinstance(v, dict)
            and not (k in current and _same_file(current[k], _good(cache, k)))
        }
        for k, v in failed_download.items():
            problems.setdefault(k, {"error": v, "stale": True})
        return {
            "unchanged": True,
            "sources": fetched,
            "problems": _record_health(cache, health, problems, wanted, config),
        }
    with tempfile.TemporaryDirectory(dir=cache, prefix="build.") as work:
        target = Path(work) / "catalog.sqlite"
        built = build_file(
            config,
            inputs,
            target,
            Path(work),
            state,
            previous=_previous_counts(paths.catalog_dir),
            fallback=fallback,
        )
        filterdecision.Catalog(str(target)).close()  # opens like the helper does
        final = publish(paths.catalog_dir, target)
    # what passed becomes the last good data of its source
    for src, path in inputs:
        if src["id"] not in built["problems"] and not src.get("path"):
            _keep_good(path, _good(cache, src["id"]))
    problems = dict(built["problems"])
    for src_id, reason in failed_download.items():
        problems.setdefault(
            src_id,
            {"error": f"download failed: {reason}", "stale": (_good(cache, src_id)).is_file()},
        )
    return {
        **{k: v for k, v in built.items() if k != "problems"},
        "file": final.name,
        "size": final.stat().st_size,
        "sources": fetched,
        "problems": _record_health(cache, health, problems, wanted, config),
    }


def _record_health(
    cache: Path,
    health: dict[str, Any],
    problems: dict[str, dict[str, Any]],
    wanted: set[str],
    config: Config,
) -> list[dict[str, Any]]:
    """Keep "failing since" per source across runs; return the current problems with ages."""
    now = time.time()
    current: dict[str, Any] = {}
    for src_id, problem in problems.items():
        since = float((health.get(src_id) or {}).get("since") or now)
        current[src_id] = {"since": since, "error": problem["error"], "stale": problem["stale"]}
    _write_json(cache / "feeds-state.json", current)
    out = []
    for src_id, item in sorted(current.items()):
        src = config.source(src_id) or {"name": src_id}
        age = (now - item["since"]) / 86400
        out.append(
            {
                "source": src_id,
                "name": src.get("name", src_id),
                "state": "stale" if item["stale"] else "missing",
                "error": item["error"],
                "since": item["since"],
                "age_days": round(age, 2),
                "old": age > MAX_AGE_DAYS,
                "categories": source_targets(src) if src.get("id") else [],
            }
        )
    return out


def _update_from_mirror(paths: Paths) -> dict[str, Any]:
    assert paths.catalog_url
    src = {"id": "mirror", "url": paths.catalog_url}
    state = read_json(paths.cache_dir / "sources-state.json")
    path, how = fetch(src, paths.cache_dir, state)
    _write_json(paths.cache_dir / "sources-state.json", state)
    with tempfile.TemporaryDirectory(dir=paths.cache_dir, prefix="build.") as work:
        target = Path(work) / "catalog.sqlite"
        with open(path, "rb") as src_fh, open(target, "wb") as dst:
            while chunk := src_fh.read(1 << 20):
                dst.write(chunk)
        try:
            filterdecision.Catalog(str(target)).close()
            db = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            counts = {
                f"{s}/{c}": int(n)
                for s, c, n in db.execute("SELECT source, category, count FROM feeds")
            }
            ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            db.close()
        except (sqlite3.Error, ValueError) as exc:
            raise CatalogError(f"catalog from {paths.catalog_url} unusable: {exc}") from None
        if not ok:
            raise CatalogError(f"catalog from {paths.catalog_url} failed the quick_check")
        check_shrink(counts, _previous_counts(paths.catalog_dir))
        final = publish(paths.catalog_dir, target)
    return {
        "feed_counts": counts,
        "file": final.name,
        "size": final.stat().st_size,
        "sources": {"mirror": how},
    }


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _catalog_facts(current: Path) -> dict[str, Any]:
    """What the active catalog holds, for status(); raises when it is unusable."""
    cat = filterdecision.Catalog(str(current))
    try:
        db = cat.db
        feeds = [
            (s, c, int(n)) for s, c, n in db.execute("SELECT source, category, count FROM feeds")
        ]
        varcounts = {
            (str(c), str(v)): int(n)
            for c, v, n in db.execute("SELECT category, variant, count FROM varcounts")
        }
        srcs = {
            str(r[0]): {
                "id": r[0],
                "name": r[1],
                "license": r[2],
                "url": r[3],
                "homepage": r[4],
                "count": r[5],
                "fetched": r[6],
                "last_modified": r[7],
            }
            for r in db.execute(
                "SELECT id, name, license, url, homepage, count, fetched, last_modified FROM srcs"
            )
        }
        domains = db.execute("SELECT v FROM meta WHERE k='domains'").fetchone()
        return {
            "built": cat.built,
            "feeds": feeds,
            "varcounts": varcounts,
            "srcs": srcs,
            "domains": int(domains[0]) if domains else None,
        }
    finally:
        cat.close()


def status(paths: Paths, config: Config | None = None) -> dict[str, Any]:
    """Everything a client shows about the catalog: age, size, every category with its
    description, examples, variants (sources, licences, entries, last download) and the
    profiles; and the last update run."""
    run = read_json(paths.cache_dir / STATUS)
    building = is_building(paths.cache_dir)
    if run.get("state") == "running" and not building:
        run["state"] = "failed"
        run["error"] = "the build ended without a result (killed?)"
    info: dict[str, Any] = {
        "available": False,
        "building": building,
        "last_run": run,
        "categories": [],
        "sources": [],
        "groups": [],
        "profiles": {},
    }
    facts: dict[str, Any] = {"feeds": [], "varcounts": {}, "srcs": {}}
    current = paths.catalog_dir / CURRENT
    try:
        facts = _catalog_facts(current)
        # a run that found every source unchanged confirms the catalog as current
        checked = max(facts["built"], float(run.get("last_success") or 0))
        age = (time.time() - checked) / 86400
        info.update(
            available=True,
            built=facts["built"],
            checked=checked,
            age_days=round(age, 2),
            old=age > MAX_AGE_DAYS,
            domains=facts["domains"],
            file=os.path.basename(os.path.realpath(current)),
            size=current.stat().st_size,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        info["error"] = "no catalog yet" if not current.exists() else f"catalog unusable: {exc}"
    problems = []
    for item in run.get("problems") or []:
        age = (time.time() - float(item.get("since") or time.time())) / 86400
        problems.append({**item, "age_days": round(age, 2), "old": age > MAX_AGE_DAYS})
    info["problems"] = problems
    info["problems_old"] = any(p["old"] for p in problems)
    if config is None:
        info["sources"] = list(facts["srcs"].values())
        return info
    custom_lists, _labels = filterdecision.read_custom(str(paths.catalog_dir / CUSTOM_DIR))
    feed_count = {(s, c): n for s, c, n in facts["feeds"]}
    info["groups"] = config.groups
    info["profiles"] = config.profiles

    def source_view(src_id: str, cat_id: str) -> dict[str, Any]:
        src = config.source(src_id) or {"id": src_id, "name": src_id, "license": "?"}
        built = facts["srcs"].get(src_id) or {}
        return {
            "id": src_id,
            "name": src["name"],
            "license": src["license"],
            "homepage": src.get("homepage") or "",
            "own": src.get("origin") == "custom",
            "in_catalog": (src_id, cat_id) in feed_count,
            "count": feed_count.get((src_id, cat_id)),
            "fetched": built.get("fetched"),
            "last_modified": built.get("last_modified"),
        }

    for cat in config.categories:
        cat_id = cat["id"]
        variants = cat.get("variants") or [{"id": "", "label": "", "default": True}]
        variant_views = []
        for variant in variants:
            srcs = config.sources_for(cat_id, variant["id"] or None)
            views = [source_view(s, cat_id) for s in srcs]
            variant_views.append(
                {
                    "id": variant["id"],
                    "label": variant.get("label") or "",
                    "default": bool(variant.get("default")),
                    "warning": variant.get("warning") or "",
                    "sources": views,
                    "count": facts["varcounts"].get((cat_id, variant["id"])),
                    "missing": [v["id"] for v in views if not v["in_catalog"]],
                }
            )
        default = next(v for v in variant_views if v["default"])
        info["categories"].append(
            {
                "id": cat_id,
                "group": cat["group"],
                "label": cat["label"],
                "description": " ".join(str(cat.get("description") or "").split()),
                "examples": cat.get("examples") or [],
                "warning": " ".join(str(cat.get("warning") or "").split()),
                "fail_closed": bool(cat.get("fail_closed")),
                "expert": cat["group"] == EXPERT,
                "own": cat["group"] == OWN,
                "variants": variant_views,
                "count": default["count"],
                "own_entries": len(custom_lists.get(cat_id, ()))
                if cat_id in custom_lists
                else None,
            }
        )
    info["sources"] = [
        {
            **source_view(s["id"], (source_targets(s) or [""])[0]),
            "url": s.get("url") or "",
            "categories": source_targets(s),
            "count": (facts["srcs"].get(s["id"]) or {}).get("count"),
        }
        for s in config.sources
    ]
    return info


def missing_for(paths: Paths, config: Config, selection: dict[str, Any]) -> list[str]:
    """Downloaded sources ``selection`` (a filter.json) uses that the active catalog lacks."""
    try:
        have = {s for s, _c, _n in _catalog_facts(paths.catalog_dir / CURRENT)["feeds"]}
    except (OSError, sqlite3.Error, ValueError):
        have = set()
    variants = selection.get("variants") or {}
    # a source the last run refused is known: it is fetched again by the next run anyway,
    # a rebuild now would refuse it again (lab: 80-100 s per filter change)
    failing = {
        str(p.get("source")) for p in read_json(paths.cache_dir / STATUS).get("problems") or []
    }
    used = {
        src
        for cat_id in selection.get("categories") or []
        if config.category(cat_id)
        for src in config.sources_for(cat_id, variants.get(cat_id))
    }
    return sorted(s for s in used if s not in have and s not in failing)


def forget_source(paths: Paths, src_id: str) -> None:
    """A source the admin removed: out of the reported problems and the cache at once."""
    for name in (STATUS, "feeds-state.json"):
        path = paths.cache_dir / name
        data = read_json(path)
        if not data:
            continue
        if name == STATUS:
            problems = [p for p in data.get("problems") or [] if p.get("source") != src_id]
            sources = data.get("sources")
            listed = isinstance(sources, dict) and src_id in sources
            if problems == (data.get("problems") or []) and not listed:
                continue
            data["problems"] = problems
            if isinstance(sources, dict) and listed:
                del sources[src_id]
        elif src_id in data:
            del data[src_id]
        else:
            continue
        _write_json(path, data)
    for suffix in ("download", "good"):
        (paths.cache_dir / f"{src_id}.{suffix}").unlink(missing_ok=True)


def catalog_needed(blocklists_dir: Path, catalog_dir: Path) -> bool:
    """Whether the timer should build: a catalog exists, or an instance has categories."""
    if (catalog_dir / CURRENT).exists():
        return True
    for path in blocklists_dir.glob("*/filter.json"):
        data = read_json(path)
        if data.get("categories"):
            return True
    return False


def paths_from_settings(settings: Any) -> Paths:
    return Paths(
        catalog_dir=Path(settings.catalog_dir),
        cache_dir=Path(settings.catalog_cache_dir),
        admin_config=settings.catalog_config,
        protected_file=settings.protected_file,
        catalog_url=settings.catalog_url,
        custom_file=settings.catalog_custom,
        blocklists_dir=Path(settings.blocklists_dir),
    )


def main(argv: list[str] | None = None) -> int:
    """``lmnsquid-catalog update [--if-needed]``: the timer's and the API's entry point."""
    from .config import load_settings

    parser = argparse.ArgumentParser(prog="lmnsquid-catalog")
    parser.add_argument("command", choices=["update", "status"])
    parser.add_argument(
        "--if-needed",
        action="store_true",
        help="do nothing while no instance uses categories and no catalog exists",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = load_settings()
    paths = paths_from_settings(settings)
    if args.command == "status":
        print(json.dumps(status(paths), indent=1))
        return 0
    if args.if_needed and not catalog_needed(Path(settings.blocklists_dir), paths.catalog_dir):
        log.info("no instance uses filter categories and there is no catalog: nothing to do")
        return 0
    try:
        result = update(paths)
    except Busy as exc:
        log.error("%s", exc)
        return 75
    result.pop("feed_counts", None)
    print(json.dumps(result, indent=1))
    return 0 if result["state"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

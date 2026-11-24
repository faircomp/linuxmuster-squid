# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The host-wide category catalog: download the list sources, build one SQLite file (ADR-022).

``<catalog_dir>/current.sqlite`` (a symlink to ``catalog-<timestamp>.sqlite``) maps every listed
domain to a bit mask of school categories and a bit mask of the sources that list it. The
directory is mounted read-only into every instance container at ``/etc/squid/catalog``; the
external ACL helper there opens the file read-only and notices a new version by itself.

The build streams: each source is parsed line by line into ``name<TAB>category bit<TAB>source
bit`` lines on disk, GNU ``sort`` (external merge sort, bounded buffer) orders them, and the
sorted stream is merged and inserted in order. No list is held in memory, whatever its size.

Safety (decision 7 of the task): a source that cannot be downloaded falls back to its last
download; a source with fewer entries than its ``min_entries`` or a category that shrinks by more
than half against the active catalog stops the build, and the active catalog stays. A new file is
checked (``PRAGMA quick_check``, a lookup) before the symlink is switched atomically; the previous
version is kept for a rollback.

Runs as ``lmnsquid-catalog update`` (systemd timer, as user lmnsquid) or started by the API
(``POST /v1/catalog/update``); one build at a time (flock).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
import resource
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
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
MAX_DOWNLOAD = 512 * 1024 * 1024
MAX_AGE_DAYS = 7
SHRINK_LIMIT = 0.5  # a category below half of its previous size stops the build
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_NAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")
_IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_CATEGORY_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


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

    @property
    def category_ids(self) -> list[str]:
        return [c["id"] for c in self.categories]

    @property
    def fail_closed(self) -> set[str]:
        return {c["id"] for c in self.categories if c.get("fail_closed")}


def load_config(admin_file: str | None = None) -> Config:
    """The packaged ``sources.yml`` with the admin's ``catalog.yml`` laid over it.

    Admin keys: ``sources`` (an entry with a known id replaces it, a new id is added),
    ``disable_sources`` (ids), ``categories`` (new ones or new labels), ``profiles``.
    """
    data = yaml.safe_load((DATA_DIR / "sources.yml").read_text(encoding="utf-8"))
    extra: dict[str, Any] = {}
    if admin_file and os.path.isfile(admin_file):
        loaded = yaml.safe_load(Path(admin_file).read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise CatalogError(f"{admin_file}: not a mapping")
        extra = loaded
    categories = {c["id"]: dict(c) for c in data["categories"]}
    for cat in extra.get("categories") or []:
        categories[str(cat["id"])] = {**categories.get(str(cat["id"]), {}), **cat}
    sources = {s["id"]: dict(s) for s in data["sources"]}
    for src in extra.get("sources") or []:
        sources[str(src["id"])] = dict(src)
    for sid in extra.get("disable_sources") or []:
        sources.pop(str(sid), None)
    profiles = {**data.get("profiles", {}), **(extra.get("profiles") or {})}
    config = Config(
        list(data["groups"]), list(categories.values()), list(sources.values()), profiles
    )
    _validate(config)
    return config


def source_targets(src: dict[str, Any]) -> list[str]:
    """The school categories a source feeds."""
    return list((src.get("map") or {}).values()) or [src.get("category")]


def _validate(config: Config) -> None:
    ids = config.category_ids
    if len(ids) > 62:
        raise CatalogError("at most 62 categories")
    groups = {g["id"] for g in config.groups}
    for cat in config.categories:
        if not _CATEGORY_ID_RE.match(str(cat.get("id", ""))) or cat.get("group") not in groups:
            raise CatalogError(f"invalid category {cat!r}")
    if len(config.sources) > 62:
        raise CatalogError("at most 62 sources")
    for src in config.sources:
        if not _SOURCE_ID_RE.match(str(src.get("id", ""))):
            raise CatalogError(f"invalid source id {src.get('id')!r}")
        for target in source_targets(src):
            if target not in ids:
                raise CatalogError(f"source {src['id']}: unknown category {target!r}")
        if src.get("format") not in ("ut1-tar", "domains", "adblock", "rpz"):
            raise CatalogError(f"source {src['id']}: unknown format {src.get('format')!r}")
        if bool(src.get("url")) == bool(src.get("path")):
            raise CatalogError(f"source {src['id']}: needs exactly one of url and path")
        if src.get("url") and not str(src["url"]).startswith("https://"):
            raise CatalogError(f"source {src['id']}: only https:// URLs")


# ----------------------------------------------------------------------------- parsing
def normalize_name(raw: str) -> str | None:
    """One list entry as a lower-case ASCII domain with at least two labels, or ``None``.

    IP addresses and single labels are dropped: a single label (``com``) would put a whole
    top-level domain into a category.
    """
    name = raw.strip().lower().strip(".")
    if not name or len(name) > 253:
        return None
    if not name.isascii():
        try:
            name = name.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if _IPV4_RE.match(name) or not _NAME_RE.match(name):
        return None
    return name


def parse_line(line: str, fmt: str) -> str | None:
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
    return normalize_name(text.removeprefix("*."))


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
    with open(path, "rb") as fh:
        for line in iter_lines(fh):
            name = parse_line(line, src["format"])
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
                        if size > MAX_DOWNLOAD:
                            raise CatalogError(f"{src['id']}: larger than {MAX_DOWNLOAD} bytes")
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
    current = catalog_dir / CURRENT
    if not current.exists():
        return {}
    try:
        db = sqlite3.connect(f"file:{current}?mode=ro", uri=True)
        try:
            return {str(i): int(n) for i, n in db.execute("SELECT id, count FROM cats")}
        finally:
            db.close()
    except sqlite3.Error:
        return {}


def _merge(sorted_file: str) -> Iterator[tuple[str, int, int]]:
    name: str | None = None
    cats = srcs = 0
    with open(sorted_file, encoding="ascii") as fh:
        for line in fh:
            n, c, s = line.rstrip("\n").split("\t")
            if n != name:
                if name is not None:
                    yield name, cats, srcs
                name, cats, srcs = n, 0, 0
            cats |= 1 << int(c)
            srcs |= 1 << int(s)
    if name is not None:
        yield name, cats, srcs


def build_file(
    config: Config, inputs: Iterable[tuple[dict[str, Any], str]], target: Path, work: Path
) -> dict[str, Any]:
    """Write the catalog of ``inputs`` (source, downloaded path) to ``target``; return counts."""
    bits = {cat_id: i for i, cat_id in enumerate(config.category_ids)}
    unsorted = work / "entries.tsv"
    source_rows: list[tuple[str, int, str, str, str, int]] = []
    with open(unsorted, "w", encoding="ascii") as out:
        for sbit, (src, path) in enumerate(inputs):
            n = 0
            for name, category in iter_source(src, path):
                out.write(f"{name}\t{bits[category]}\t{sbit}\n")
                n += 1
            if n < int(src.get("min_entries", 1)):
                raise CatalogError(
                    f"{src['id']}: {n} entries, fewer than min_entries {src.get('min_entries')}"
                )
            source_rows.append(
                (src["id"], sbit, src["name"], src["license"], src.get("url") or "", n)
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
            str(unsorted),
        ],
        check=True,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
    )
    unsorted.unlink()
    counts = dict.fromkeys(bits, 0)
    db = sqlite3.connect(target)
    try:
        db.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-16000;"
            "CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);"
            "CREATE TABLE cats(id TEXT PRIMARY KEY, bit INTEGER, label TEXT, grp TEXT,"
            " fail_closed INTEGER, count INTEGER);"
            "CREATE TABLE srcs(id TEXT PRIMARY KEY, bit INTEGER, name TEXT, license TEXT,"
            " url TEXT, count INTEGER);"
            "CREATE TABLE d(n TEXT PRIMARY KEY, c INTEGER, s INTEGER) WITHOUT ROWID;"
        )

        def rows() -> Iterator[tuple[str, int, int]]:
            for name, cats, srcs in _merge(str(sorted_file)):
                for cat_id, bit in bits.items():
                    if cats & (1 << bit):
                        counts[cat_id] += 1
                yield name, cats, srcs

        db.executemany("INSERT INTO d VALUES (?, ?, ?)", rows())
        total = db.execute("SELECT count(*) FROM d").fetchone()[0]
        db.executemany(
            "INSERT INTO cats VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    c["id"],
                    bits[c["id"]],
                    c["label"],
                    c["group"],
                    int(bool(c.get("fail_closed"))),
                    counts[c["id"]],
                )
                for c in config.categories
            ],
        )
        db.executemany("INSERT INTO srcs VALUES (?, ?, ?, ?, ?, ?)", source_rows)
        db.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("format", str(filterdecision.FORMAT)),
                ("built", str(time.time())),
                ("domains", str(total)),
                ("builder", _user_agent()),
            ],
        )
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise CatalogError("the new catalog failed the SQLite quick_check")
    finally:
        db.close()
        sorted_file.unlink(missing_ok=True)
    return {"domains": total, "categories": counts}


def check_shrink(new: dict[str, int], old: dict[str, int]) -> None:
    for cat_id, before in old.items():
        after = new.get(cat_id, 0)
        if before >= 100 and after < before * SHRINK_LIMIT:
            raise CatalogError(
                f"category {cat_id} would shrink from {before} to {after} entries "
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


def _update_from_sources(paths: Paths) -> dict[str, Any]:
    config = load_config(paths.admin_config)
    state_file = paths.cache_dir / "sources-state.json"
    state = read_json(state_file)
    inputs: list[tuple[dict[str, Any], str]] = []
    fetched: dict[str, str] = {}
    for src in config.sources:
        path, how = fetch(src, paths.cache_dir, state)
        inputs.append((src, path))
        fetched[src["id"]] = how
    _write_json(state_file, state)
    with tempfile.TemporaryDirectory(dir=paths.cache_dir, prefix="build.") as work:
        target = Path(work) / "catalog.sqlite"
        built = build_file(config, inputs, target, Path(work))
        check_shrink(built["categories"], _previous_counts(paths.catalog_dir))
        filterdecision.Catalog(str(target)).close()  # opens like the helper does
        final = publish(paths.catalog_dir, target)
    return {**built, "file": final.name, "size": final.stat().st_size, "sources": fetched}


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
            cat = filterdecision.Catalog(str(target))
            cat.close()
            db = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            counts = {str(i): int(n) for i, n in db.execute("SELECT id, count FROM cats")}
            ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            db.close()
        except (sqlite3.Error, ValueError) as exc:
            raise CatalogError(f"catalog from {paths.catalog_url} unusable: {exc}") from None
        if not ok:
            raise CatalogError(f"catalog from {paths.catalog_url} failed the quick_check")
        check_shrink(counts, _previous_counts(paths.catalog_dir))
        final = publish(paths.catalog_dir, target)
    return {
        "categories": counts,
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


def status(paths: Paths, config: Config | None = None) -> dict[str, Any]:
    """Everything a client shows about the catalog: age, sizes, sources, licences, last run."""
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
    if config is not None:
        info["groups"] = config.groups
        info["profiles"] = config.profiles
    counts: dict[str, int] = {}
    current = paths.catalog_dir / CURRENT
    try:
        cat = filterdecision.Catalog(str(current))
        try:
            counts = {str(i): int(n) for i, n in cat.db.execute("SELECT id, count FROM cats")}
            src_rows = list(cat.db.execute("SELECT id, name, license, url, count FROM srcs"))
            domains = cat.db.execute("SELECT v FROM meta WHERE k='domains'").fetchone()
        finally:
            cat.close()
        age = (time.time() - cat.built) / 86400
        info.update(
            available=True,
            built=cat.built,
            age_days=round(age, 2),
            old=age > MAX_AGE_DAYS,
            domains=int(domains[0]) if domains else None,
            file=os.path.basename(os.path.realpath(current)),
            size=current.stat().st_size,
            sources=[
                {"id": s, "name": n, "license": lic, "url": u, "count": c}
                for s, n, lic, u, c in src_rows
            ],
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        info["error"] = "no catalog yet" if not current.exists() else f"catalog unusable: {exc}"
    if config is not None:
        info["categories"] = [
            {
                **c,
                "count": counts.get(c["id"]),
                "sources": [
                    {"id": s["id"], "name": s["name"], "license": s["license"]}
                    for s in config.sources
                    if c["id"] in source_targets(s)
                ],
            }
            for c in config.categories
        ]
    if not info["sources"] and config is not None:
        info["sources"] = [
            {
                "id": s["id"],
                "name": s["name"],
                "license": s["license"],
                "url": s.get("url") or "",
                "count": None,
            }
            for s in config.sources
        ]
    return info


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
    print(json.dumps(result, indent=1))
    return 0 if result["state"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

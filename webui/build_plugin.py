#!/usr/bin/python3
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Assemble the WebUI plugin ``lmn_squid`` into a package tree (debian/rules).

linuxmuster-webui7 serves each plugin's ``resources/build/all.{js,css,vendor.js,vendor.css}``
and ``locale/<lang>/LC_MESSAGES/app.js``; upstream makes them with
``ajenti-dev-multitool --build`` (babel over the ``.es`` files listed in ``plugin.yml``,
concatenated in that order; ``.less``/``.css`` into ``all.css``) and ``--msgfmt`` (``.po`` ->
JSON), and commits the results. Plain ``.css`` resources are concatenated here (no LESS). This
script does the same at package build time with the standard library and PyYAML only: the
``.es`` sources are written in ES5, so babel's es2015 preset would only add ``'use strict';``,
which is what is added here. Sources using ES2015 syntax are refused instead of shipped
untranspiled. Nothing generated is committed.

Usage: build_plugin.py <plugin source dir> <destination dir>
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

PY_FILES = (
    "__init__.py",
    "main.py",
    "views.py",
    "manage_core.py",
    "client.py",
    "connections.py",
    "sitefacts.py",
    "precheck.py",
    "keytab.py",
    "jobs.py",
    "runtime.py",
    "sshsetup.py",
    "setup_runner.py",
    "activity_scope.py",
    "activity_views.py",
    "activity_core.py",
    "bridge.py",
)
META_FILES = ("plugin.yml", "permissions.yml")
SKIP_LOCALES = ("en",)  # English is the source language (msgid), as upstream

# ES2015+ syntax that would need babel: arrow functions, template strings, let/const, class,
# spread/rest. Checked on the source with comments and string literals removed.
_ES2015 = re.compile(r"=>|`|\blet\s|\bconst\s|\bclass\s|\.\.\.")
# One pass over strings and comments, so a quote in a comment or "//" in a string cannot
# throw the other off.
_NOISE = re.compile(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|//[^\n]*|/\*.*?\*/", re.DOTALL)


class _Loader(yaml.SafeLoader):
    """SafeLoader that reads ajenti's ``!PluginDependency`` tag as a plain mapping."""


_Loader.add_constructor(
    "!PluginDependency",
    lambda loader, node: loader.construct_mapping(node),  # type: ignore[arg-type]
)


def read_plugin_yml(path: Path) -> dict[str, Any]:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506 (SafeLoader)
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: not a mapping")
    return data


def es2015_problems(source: str) -> list[str]:
    """Lines of ``source`` that use syntax an ES5 browser parser would not take."""
    stripped = _NOISE.sub(lambda m: "''" if m.group(0)[0] in "'\"" else "", source)
    return [m.group(0) for m in _ES2015.finditer(stripped)]


def build_js(plugin: Path, resources: list[Any]) -> str:
    out = ""
    for res in resources:
        path = res if isinstance(res, str) else res.get("path", "")
        if not path.endswith(".es"):
            continue
        source = (plugin / path).read_text(encoding="utf-8")
        problems = es2015_problems(source)
        if problems:
            raise SystemExit(f"{path}: ES2015 syntax {sorted(set(problems))} (no babel here)")
        # babel's es2015 preset output for an ES5 file: the file with 'use strict' in front.
        out += "'use strict';\n\n" + source.rstrip("\n") + "\n\n\n"
    return out


def build_css(plugin: Path, resources: list[Any]) -> str:
    """The plugin's ``.css`` resources in plugin.yml order, concatenated (no preprocessor)."""
    out = ""
    for res in resources:
        path = res if isinstance(res, str) else res.get("path", "")
        if path.endswith((".less", ".scss")):
            raise SystemExit(f"{path}: LESS/SCSS needs a preprocessor, write plain CSS")
        if path.endswith(".css"):
            out += (plugin / path).read_text(encoding="utf-8").rstrip("\n") + "\n\n"
    return out


def _unquote(text: str) -> str:
    body = text.strip()
    if len(body) < 2 or body[0] != '"' or body[-1] != '"':
        raise ValueError(f"not a PO string: {text!r}")
    escapes = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}
    return re.sub(r"\\(.)", lambda m: escapes.get(m.group(1), m.group(1)), body[1:-1])


def parse_po(text: str) -> dict[str, str]:
    """msgid -> msgstr of a PO file (no plurals, no contexts: the plugin uses neither)."""
    entries: dict[str, str] = {}
    key: str | None = None
    current: dict[str, str] = {}

    def flush() -> None:
        if "msgid" in current and "msgstr" in current:
            entries[current["msgid"]] = current["msgstr"]

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("msgid "):
            flush()
            current = {"msgid": _unquote(line[6:])}
            key = "msgid"
        elif line.startswith("msgstr "):
            current["msgstr"] = _unquote(line[7:])
            key = "msgstr"
        elif line.startswith('"') and key:
            current[key] += _unquote(line)
        else:
            raise ValueError(f"unsupported PO line: {raw!r}")
    flush()
    return entries


def locale_js(po_text: str) -> str:
    """The JSON ``app.js`` the WebUI's locale.js endpoint merges (msgfmt of the multitool)."""
    entries = {k: v for k, v in parse_po(po_text).items() if k and v}
    return json.dumps(entries, ensure_ascii=True, sort_keys=True)


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    dst.chmod(0o644)


def _write(dst: Path, text: str) -> None:
    dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8")
    dst.chmod(0o644)


def build(plugin: Path, dest: Path) -> None:
    info = read_plugin_yml(plugin / "plugin.yml")
    resources = info.get("resources") or []
    for name in PY_FILES + META_FILES:
        _copy(plugin / name, dest / name)
    for res in resources:
        path = res if isinstance(res, str) else res.get("path", "")
        if path.startswith("ng:"):
            continue
        _copy(plugin / path, dest / path)
    _write(dest / "resources/build/all.js", build_js(plugin, resources))
    _write(dest / "resources/build/all.css", build_css(plugin, resources))
    for empty in ("all.vendor.js", "all.vendor.css"):
        _write(dest / "resources/build" / empty, "")
    for po in sorted((plugin / "locale").glob("*/LC_MESSAGES/app.po")):
        lang = po.parent.parent.name
        rel = po.relative_to(plugin)
        _copy(po, dest / rel)
        if lang not in SKIP_LOCALES:
            _write(dest / rel.with_suffix(".js"), locale_js(po.read_text(encoding="utf-8")))


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    build(Path(argv[1]), Path(argv[2]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The plugin build (webui/build_plugin.py): bundle, locale, ES5 guard, translations."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import WEBUI

sys.path.insert(0, str(WEBUI))
import build_plugin  # noqa: E402

PLUGIN = WEBUI / "lmn_squid"


def test_build_produces_what_the_webui_serves(tmp_path: Path) -> None:
    dest = tmp_path / "lmn_squid"
    build_plugin.build(PLUGIN, dest)
    files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    assert files == [
        "__init__.py",
        "client.py",
        "connections.py",
        "jobs.py",
        "keytab.py",
        "locale/de/LC_MESSAGES/app.js",
        "locale/de/LC_MESSAGES/app.po",
        "main.py",
        "permissions.yml",
        "plugin.yml",
        "precheck.py",
        "resources/build/all.css",
        "resources/build/all.js",
        "resources/build/all.vendor.css",
        "resources/build/all.vendor.js",
        "resources/js/controllers/index.controller.es",
        "resources/js/module.es",
        "resources/js/routing.es",
        "resources/partial/index.html",
        "runtime.py",
        "setup_runner.py",
        "sitefacts.py",
        "sshsetup.py",
        "views.py",
    ]
    bundle = (dest / "resources/build/all.js").read_text()
    # plugin.yml order: the module is declared before anything registers on it
    assert (
        bundle.index("angular.module('lmn.squid', [")
        < bundle.index(".config(")
        < bundle.index(".controller('LMNSquidIndexController'")
    )
    locale = json.loads((dest / "locale/de/LC_MESSAGES/app.js").read_text())
    assert locale["Squid proxy"] == "Squid-Proxy"
    assert all(p.stat().st_mode & 0o777 == 0o644 for p in dest.rglob("*") if p.is_file())


@pytest.mark.skipif(shutil.which("node") is None, reason="node missing (optional parse check)")
def test_bundle_parses_as_javascript(tmp_path: Path) -> None:
    dest = tmp_path / "lmn_squid"
    build_plugin.build(PLUGIN, dest)
    subprocess.run(["node", "--check", str(dest / "resources/build/all.js")], check=True)


def test_es2015_syntax_is_refused() -> None:
    assert build_plugin.es2015_problems("var f = function () { return 1; };") == []
    assert build_plugin.es2015_problems("var u = 'https://x/=>'; // don't => `x`") == []
    for bad in ("x.then((r) => r)", "var s = `a`;", "let a = 1;", "const a = 1;", "f(...a)"):
        assert build_plugin.es2015_problems(bad), bad


def test_po_parser() -> None:
    po = 'msgid ""\nmsgstr ""\n"Language: de\\n"\n\nmsgid "A \\"q\\""\nmsgstr ""\n"B "\n"C"\n'
    assert build_plugin.parse_po(po) == {"": "Language: de\n", 'A "q"': "B C"}


def msgids() -> set[str]:
    html = (PLUGIN / "resources/partial/index.html").read_text()
    ids = {
        " ".join(m.group(2).split())
        for m in re.finditer(r"<(\w+)[^>]*\stranslate(?:\s[^>]*)?>(.*?)</\1>", html, re.S)
    }
    # expressions: title="{{'Edit instance' | translate}}"
    ids |= {
        m.group(1).replace("\\'", "'")
        for m in re.finditer(r"'((?:\\.|[^'\\])*)'\s*\|\s*translate", html)
    }
    for es in (PLUGIN / "resources/js").rglob("*.es"):
        ids |= {
            m.group(1).replace("\\'", "'")
            for m in re.finditer(r"gettext\('((?:\\.|[^'\\])*)'\)", es.read_text())
        }
    return ids


def test_every_text_has_a_german_translation() -> None:
    de = build_plugin.parse_po((PLUGIN / "locale/de/LC_MESSAGES/app.po").read_text())
    missing = sorted(i for i in msgids() if not de.get(i))
    assert not missing
    assert len(msgids()) > 50


@pytest.mark.skipif(shutil.which("node") is None, reason="node missing (controller checks)")
def test_controller_logic_in_node(tmp_path: Path) -> None:
    """Views, school grouping, defaults on server choice: webui/tests/js/controller_check.js."""
    dest = tmp_path / "lmn_squid"
    build_plugin.build(PLUGIN, dest)
    check = WEBUI / "tests" / "js" / "controller_check.js"
    out = subprocess.run(
        ["node", str(check), str(dest / "resources/build/all.js")],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr + out.stdout


def test_no_assignment_in_template_event_handlers() -> None:
    """`ng:click="detail = null"` inside a <dialog> sets a property of the dialog's own scope,
    and the dialog never closed (webui7 7.3.44). Handlers call controller functions instead."""
    html = (PLUGIN / "resources/partial/index.html").read_text()
    handlers = re.findall(r'ng[:-](?:click|submit|change|dblclick)="([^"]*)"', html)
    assert handlers
    bad = [h for h in handlers if re.search(r"(?<![=!<>])=(?!=)", h)]
    assert not bad, bad

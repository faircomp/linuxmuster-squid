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
        "activity_core.py",
        "activity_scope.py",
        "activity_views.py",
        "bridge.py",
        "client.py",
        "connections.py",
        "jobs.py",
        "keytab.py",
        "locale/de/LC_MESSAGES/app.js",
        "locale/de/LC_MESSAGES/app.po",
        "main.py",
        "manage_core.py",
        "permissions.yml",
        "plugin.yml",
        "precheck.py",
        "resources/build/all.css",
        "resources/build/all.js",
        "resources/build/all.vendor.css",
        "resources/build/all.vendor.js",
        "resources/css/dialogs.css",
        "resources/js/controllers/activity.controller.es",
        "resources/js/controllers/index.controller.es",
        "resources/js/filters.es",
        "resources/js/module.es",
        "resources/js/routing.es",
        "resources/partial/activity.html",
        "resources/partial/index.html",
        "resources/partial/instance-row.html",
        "resources/partial/server-menu.html",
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
    html = "".join(p.read_text() for p in sorted((PLUGIN / "resources/partial").glob("*.html")))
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
    html = "".join(p.read_text() for p in sorted((PLUGIN / "resources/partial").glob("*.html")))
    handlers = re.findall(r'ng[:-](?:click|submit|change|dblclick)="([^"]*)"', html)
    assert handlers
    bad = [h for h in handlers if re.search(r"(?<![=!<>])=(?!=)", h)]
    assert not bad, bad


def _dialogs(html: str) -> list[tuple[dict[str, str], list[str]]]:
    """Every <dialog> of the partial: its attributes and the classes of its direct children."""
    from html.parser import HTMLParser

    found: list[tuple[dict[str, str], list[str]]] = []
    stack: list[str] = []
    void = {"br", "input", "img", "hr", "meta", "link", "col", "area", "base", "source", "wbr"}

    class Parser(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "dialog":
                found.append(({k: v or "" for k, v in attrs}, []))
            elif found and stack and stack[-1] == "dialog":
                found[-1][1].append(dict(attrs).get("class") or tag)
            if tag not in void:
                stack.append(tag)

        def handle_endtag(self, tag: str) -> None:
            if tag in void:  # <input .../> ends here too: nothing was pushed for it
                return
            while stack:
                if stack.pop() == tag:
                    break

    Parser().feed(html)
    return found


def test_every_dialog_scrolls_inside_the_window(tmp_path: Path) -> None:
    """A dialog longer than the window could not be scrolled (Ajenti's <dialog> renders a
    Bootstrap .modal with overflow hidden). Every dialog uses the plugin's scrollable layout:
    class lmn-squid-dialog and exactly header, body, footer as children (every page)."""
    html = "".join(p.read_text() for p in sorted((PLUGIN / "resources/partial").glob("*.html")))
    dialogs = _dialogs(html)
    assert len(dialogs) == html.count("<dialog") >= 8
    for attrs, children in dialogs:
        assert "lmn-squid-dialog" in attrs.get("class", "").split(), attrs
        assert children == ["modal-header", "modal-body", "modal-footer"], (attrs, children)
    css = (PLUGIN / "resources/css/dialogs.css").read_text()
    for rule in ("max-height: calc(100vh", "overflow-y: auto", "flex-direction: column"):
        assert rule in css
    dest = tmp_path / "lmn_squid"
    build_plugin.build(PLUGIN, dest)
    assert "dialog.lmn-squid-dialog .modal-body" in (dest / "resources/build/all.css").read_text()


def test_less_resources_are_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="plain CSS"):
        build_plugin.build_css(tmp_path, ["resources/x.less"])


def test_templates_repeat_over_stable_collections() -> None:
    """ng:repeat over a function that builds new objects on every call never lets the digest
    settle: angular gives up and leaves expressions as raw ``{{ }}`` (cold check 2026-11-24,
    overview "Filter je Schule"). Allowed calls return stored objects or plain strings."""
    stable = {"schools", "variantOf"}  # strings / an object of the loaded catalog
    for page in (WEBUI / "lmn_squid" / "resources" / "partial").glob("*.html"):
        text = page.read_text(encoding="utf-8")
        for expr in re.findall(r'ng[:-]repeat="([^"]+)"', text):
            source = expr.split(" in ", 1)[1]
            for call in re.findall(r"([A-Za-z_$][\w$]*)\(", source):
                assert call in stable, f"{page.name}: ng:repeat over {call}(): {expr}"
        # interpolation is well formed: no stray braces a parse error would leave on screen
        for match in re.finditer(r"\{\{(.*?)\}\}", text, re.S):
            assert "{" not in match.group(1) or ":" in match.group(1), match.group(0)
        assert "{{{" not in text and "}}}" not in text
        # lintian takes HTML with a line over 512 characters for generated code and reports
        # source-is-missing for the source package (cold check 2026-11-24)
        longest = max(len(line) for line in text.splitlines())
        assert longest <= 512, f"{page.name}: line of {longest} characters"


def test_own_category_shows_one_counter() -> None:
    """An own category showed "02": the list count (0) and its own entries (2) side by side."""
    text = (WEBUI / "lmn_squid" / "resources" / "partial" / "index.html").read_text(
        encoding="utf-8"
    )
    assert 'ng:show="!c.own && variantOf(c).count' in text
    assert 'ng:show="c.own">{{c.own_entries || 0 | number}}' in text


def test_long_lists_in_dialogs_scroll_on_their_own() -> None:
    """The category list of the filter tab and the instance list of the bulk dialog have their
    own scroll area, so SafeSearch, save and apply stay within reach."""
    html = (PLUGIN / "resources/partial/index.html").read_text()
    css = (PLUGIN / "resources/css/dialogs.css").read_text()
    assert "dialog.lmn-squid-dialog .lmn-squid-scroll {" in css
    # sized by the window, never a fixed height that can exceed the visible dialog body
    assert "max-height: max(140px, calc(100vh - 400px))" in css
    assert "max-height: max(140px, calc(100vh - 330px))" in css
    assert 'class="lmn-squid-scroll-log"' in html
    assert not re.search(r'style="[^"]*max-height: *[3-9][0-9]{2}px', html), "fixed tall area"
    scroll = '<div class="lmn-squid-scroll">'
    first = html.index(scroll)
    assert 'ng:repeat="g in detail.filter.catalog.grouped"' in html[first : first + 400]
    second = html.index(scroll, first + 1)
    assert 'ng:repeat="r in bulk.rows"' in html[second : second + 600]


@pytest.mark.skipif(shutil.which("node") is None, reason="node missing (controller checks)")
def test_activity_controller_logic_in_node(tmp_path: Path) -> None:
    """The activity view (ADR-023): ranges, class members, heat map: tests/js/activity_check.js."""
    dest = tmp_path / "lmn_squid"
    build_plugin.build(PLUGIN, dest)
    check = WEBUI / "tests" / "js" / "activity_check.js"
    out = subprocess.run(
        ["node", str(check), str(dest / "resources/build/all.js")],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr + out.stdout

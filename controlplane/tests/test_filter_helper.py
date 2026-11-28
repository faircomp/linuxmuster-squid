# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The image's external ACL helper ``image/lmn-filter-acl`` run as squid runs it: the protocol
with channel ids (concurrency), files changing under it, fail-closed, the message text."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import make_catalog

HELPER = Path(__file__).resolve().parents[2] / "image" / "lmn-filter-acl"


class Helper:
    def __init__(self, lists: Path, catalog: Path) -> None:
        env = {
            "LMN_FILTER_LISTS": str(lists),
            "LMN_FILTER_CATALOG": str(catalog),
            "LMN_FILTER_CHECK_SECONDS": "0",
            "PATH": os.environ.get("PATH", ""),
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(HELPER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="latin-1",  # what squid reads (see quote() in the helper)
            env=env,
        )

    def ask(self, *lines: str) -> list[str]:
        assert self.proc.stdin and self.proc.stdout
        for line in lines:
            self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return [self.proc.stdout.readline().rstrip("\n") for _ in lines]

    def close(self) -> str:
        assert self.proc.stdin and self.proc.stderr
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        return self.proc.stderr.read()


def _filter(lists: Path, **data: Any) -> None:
    body = {"format": 1, "categories": ["porn", "ai"], "fail_closed": ["porn"], "timezone": "UTC"}
    body.update(data)
    tmp = lists / ".filter.json.tmp"
    tmp.write_text(json.dumps(body))
    os.replace(tmp, lists / "filter.json")


@pytest.fixture
def env(tmp_path: Path) -> Any:
    lists, catalog = tmp_path / "lists", tmp_path / "catalog"
    lists.mkdir()
    make_catalog(catalog, {"porn": ["adult.example"], "ai": ["chat.example"]})
    (catalog / "protected.domains").write_text("adult-but-protected.example\n")
    helper = Helper(lists, catalog)
    yield lists, catalog, helper
    helper.close()


def test_without_filter_json_everything_passes(env: Any) -> None:
    _lists, _catalog, helper = env
    assert helper.ask("0 adult.example", "1 example.org") == ["0 ERR", "1 ERR"]


def test_protocol_with_channel_ids_and_message(env: Any) -> None:
    lists, _catalog, helper = env
    _filter(lists)
    answers = helper.ask("7 www.adult.example", "3 example.org", "12 chat.example", "4 -")
    assert answers[0] == '7 OK tag=lmnfilter category=porn message="Pornografie"'
    assert answers[1] == "3 ERR"
    assert answers[2] == '12 OK tag=lmnfilter category=ai message="KI-Dienste"'
    assert answers[3] == "4 ERR"  # no SNI


def test_umlauts_reach_squid_as_latin1(env: Any) -> None:
    """squid writes each byte of %o as &#NNN;: Latin-1 bytes give the right umlauts."""
    lists, catalog, helper = env
    (catalog / "custom").mkdir()
    (catalog / "custom" / "own_x.domains").write_text("stoer.example\n")
    (catalog / "custom" / "categories.json").write_text('{"own_x": "Störer für Prüfungen"}')
    _filter(lists, categories=["own_x"])
    (answer,) = helper.ask("0 www.stoer.example")
    assert answer == '0 OK tag=lmnfilter category=own_x message="Störer für Prüfungen"'


def test_own_category_list_changes_apply_at_once(env: Any) -> None:
    lists, catalog, helper = env
    custom = catalog / "custom"
    custom.mkdir()
    (custom / "own_x.domains").write_text("")
    _filter(lists, categories=["own_x"])
    assert helper.ask("0 new.example") == ["0 ERR"]
    tmp = custom / ".tmp"
    tmp.write_text("new.example\n")
    os.replace(tmp, custom / "own_x.domains")
    assert helper.ask("1 new.example")[0].startswith("1 OK tag=lmnfilter category=own_x")


def test_changes_are_picked_up_without_restart(env: Any) -> None:
    lists, catalog, helper = env
    assert helper.ask("0 chat.example") == ["0 ERR"]
    _filter(lists)
    assert helper.ask("0 chat.example")[0].startswith("0 OK")
    (lists / "allowed.domains").write_text(".chat.example\n")
    assert helper.ask("1 chat.example") == ["1 ERR"]
    # a new catalog version behind the symlink is used at once
    make_catalog(catalog, {"porn": ["adult.example", "new.example"], "ai": ["chat.example"]})
    assert helper.ask("2 new.example")[0].startswith("2 OK tag=lmnfilter category=porn")


def test_missing_and_broken_catalog_fail_closed(env: Any) -> None:
    lists, catalog, helper = env
    _filter(lists)
    for f in catalog.glob("catalog-*.sqlite"):
        f.unlink()
    (catalog / "current.sqlite").unlink()
    assert helper.ask("0 example.org")[0].startswith("0 OK tag=lmnfilter category=porn")
    (catalog / "current.sqlite").write_text("garbage")
    (answer,) = helper.ask("1 example.org")
    assert "Filterkatalog nicht verfügbar" in answer
    # the protected list and the exceptions are no lookups: they still pass
    assert helper.ask("2 adult-but-protected.example") == ["2 ERR"]
    # only non-fail-closed categories: open
    _filter(lists, categories=["ai"])
    assert helper.ask("3 example.org") == ["3 ERR"]
    assert "unusable" in helper.close()


def test_hand_broken_filter_json_fails_closed(env: Any) -> None:
    lists, _catalog, helper = env
    (lists / "filter.json").write_text("{")
    assert helper.ask("0 example.org")[0].startswith("0 OK")


def test_lookup_rate(env: Any) -> None:
    lists, _catalog, helper = env
    _filter(lists)
    n = 5000
    start = time.perf_counter()
    answers = helper.ask(*(f"{i} host{i}.sub.example.org" for i in range(n)))
    rate = n / (time.perf_counter() - start)
    assert all(a.endswith(" ERR") for a in answers)
    assert rate > 2000, rate  # measured ~10 000/s with LMN_FILTER_CHECK_SECONDS=0

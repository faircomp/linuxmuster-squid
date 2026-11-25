# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""What runs inside the WebUI's workers (lab 2026-11-25, A5/A6). The real check is
``scripts/tests/webui_ajenti_it.sh`` (aj 2.2.16, real lmn_common, forked gevent workers);
these are the fast guards of the same mistakes."""

from __future__ import annotations

import ast
import sys
from typing import Any

import pytest
from conftest import WEBUI

from lmn_squid import main

WORKER_MODULES = ["activity_views.py", "views.py", "main.py", "__init__.py"]


@pytest.mark.parametrize("name", WORKER_MODULES)
def test_no_thread_pools_in_the_worker(name: str) -> None:
    """A6: a ThreadPoolExecutor of the worker broke after aj forked it ("operation on destroyed
    loop"). The worker does not run threads for the activity view; the bridge does."""
    tree = ast.parse((WEBUI / "lmn_squid" / name).read_text())
    imported = {
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in (n.names if isinstance(n, ast.Import) else [n])
    }
    assert not {"concurrent.futures", "threading", "multiprocessing"} & {
        str(m) for m in imported
    }, f"{name} imports thread machinery"


def _with_load_order(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    aj = sys.modules["aj"]
    plugins = sys.modules["aj.plugins"]

    class PM:
        @staticmethod
        def get(_ctx: Any) -> Any:
            return PM()

        def get_loaded_plugins_list(self) -> Any:
            return iter(order)

    monkeypatch.setattr(plugins, "PluginManager", PM, raising=False)
    monkeypatch.setattr(aj, "context", object(), raising=False)


@pytest.mark.parametrize(
    ("order", "attach"),
    [
        (["core", "lmn_common", "lmn_squid"], "category:class"),
        # lmn_squid before lmn_common: the core would not find category:class yet (lab A5)
        (["core", "lmn_squid", "lmn_common"], "category:software"),
        # lmn_common failed at import
        (["core", "lmn_squid"], "category:software"),
    ],
)
def test_the_entry_attaches_only_where_the_core_finds_it(
    monkeypatch: pytest.MonkeyPatch, order: list[str], attach: str
) -> None:
    _with_load_order(monkeypatch, order)
    items = {i["url"]: i["attach"] for i in main.ItemProvider(None).provide()}
    assert items == {main.URL: "category:software", main.ACTIVITY_URL: attach}


def test_no_core_means_software(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys.modules["aj.plugins"], "PluginManager", raising=False)
    assert main._classroom_available() is False


def test_the_plugin_depends_on_lmn_common_like_upstream() -> None:
    """aj 2.2.16 orders an OptionalPluginDependency unreliably; upstream lmn_* plugins use a
    hard one."""
    text = (WEBUI / "lmn_squid" / "plugin.yml").read_text()
    assert "!PluginDependency {\n        plugin_name: lmn_common" in text
    assert "- !OptionalPluginDependency" not in text

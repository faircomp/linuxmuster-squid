# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a small real category catalog for the E2E (ADR-022): usage make_test_catalog.py <dir>.

The same builder as production (lmnsquid.catalog), local sources only:
porn = origin, secure (and their subdomains); ai = chat.example.internal.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from lmnsquid import catalog

ENTRIES = {
    "porn": ["origin.example.internal", "secure.example.internal"],
    "ai": ["chat.example.internal"],
}


def main() -> None:
    target_dir = Path(sys.argv[1])
    target_dir.mkdir(parents=True, exist_ok=True)
    config = catalog.load_config()
    with tempfile.TemporaryDirectory() as work:
        inputs = []
        for cat_id, names in ENTRIES.items():
            path = Path(work) / f"{cat_id}.domains"
            path.write_text("".join(f"{n}\n" for n in names), encoding="utf-8")
            src = {
                "id": f"e2e-{cat_id}",
                "name": f"E2E {cat_id}",
                "license": "CC0",
                "path": str(path),
                "format": "domains",
                "category": cat_id,
            }
            inputs.append((src, str(path)))
        built = Path(work) / "catalog.sqlite"
        catalog.build_file(config, inputs, built, Path(work))
        catalog.publish(target_dir, built)
    catalog.write_protected(target_dir, None)
    target_dir.chmod(0o755)


if __name__ == "__main__":
    main()

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a small real category catalog for the E2E (ADR-022): usage make_test_catalog.py <dir>.

The same builder as production (lmnsquid.catalog), local files only. porn = origin, secure (and
their subdomains); ai = chat; ads in two variants under the real source ids: light (default,
`light.example.internal`) and pro (`pro.example.internal`); an own category `own_e2e` with
`own.example.internal` as the admin would make it.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from lmnsquid import catalog

# (source id, category, names)
ENTRIES = [
    ("e2e-porn", "porn", ["origin.example.internal", "secure.example.internal"]),
    ("e2e-ai", "ai", ["chat.example.internal"]),
    ("hagezi-light", "ads", ["light.example.internal"]),
    ("hagezi-pro", "ads", ["pro.example.internal"]),
]


def main() -> None:
    target_dir = Path(sys.argv[1])
    target_dir.mkdir(parents=True, exist_ok=True)
    config = catalog.load_config()
    with tempfile.TemporaryDirectory() as work:
        inputs = []
        for src_id, cat_id, names in ENTRIES:
            path = Path(work) / f"{src_id}.domains"
            path.write_text("".join(f"{n}\n" for n in names), encoding="utf-8")
            src = {
                "id": src_id,
                "name": f"E2E {src_id}",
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
    custom = target_dir / catalog.CUSTOM_DIR
    custom.mkdir(exist_ok=True)
    (custom / "own_e2e.domains").write_text("own.example.internal\n", encoding="utf-8")
    (custom / "categories.json").write_text(
        '{"own_e2e": "Eigene Liste"}', encoding="utf-8"
    )
    for path in [custom, *custom.iterdir()]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    target_dir.chmod(0o755)


if __name__ == "__main__":
    main()

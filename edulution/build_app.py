#!/usr/bin/python3
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Assemble the edulution plugin's application directory from this repository.

    build_app.py <repository root> <destination>

<destination>/app/lmn_squid/   the shared modules of the WebUI plugin (SHARED), unchanged, with
                               an __init__.py of its own (the WebUI's imports the aj core)
<destination>/app/lmnsquid_edu/ the edulution backend
<destination>/share/provision-keytab.sh  (copied to the DC for a keytab, dc_agent)
<destination>/static/          the built pages (edulution/frontend/dist)

The container image (edulution/Dockerfile) and the tests (edulution/tests/conftest.py) both
use this, so the tests run exactly the module set the image ships.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

SHARED = (
    "activity_core",
    "activity_scope",
    "client",
    "connections",
    "jobs",
    "keytab",
    "manage_core",
    "precheck",
    "runtime",
    "sitefacts",
    "sshsetup",
)
# REUSE-IgnoreStart (the header of the generated file, not of this one)
INIT = (
    "# SPDX-FileCopyrightText: Kevin Stenzel\n"
    "# SPDX-License-Identifier: GPL-3.0-or-later\n"
    '"""The modules of the WebUI plugin lmn_squid the edulution plugin shares (ADR-024)."""\n'
)
# REUSE-IgnoreEnd


def build(repo: Path, dest: Path) -> None:
    app = dest / "app"
    shared = app / "lmn_squid"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "__init__.py").write_text(INIT, encoding="utf-8")
    for name in SHARED:
        shutil.copy2(repo / "webui" / "lmn_squid" / f"{name}.py", shared / f"{name}.py")
    edu = app / "lmnsquid_edu"
    edu.mkdir(exist_ok=True)
    for src in sorted((repo / "edulution" / "lmnsquid_edu").glob("*.py")):
        shutil.copy2(src, edu / src.name)
    (dest / "share").mkdir(exist_ok=True)
    shutil.copy2(repo / "scripts" / "provision-keytab.sh", dest / "share" / "provision-keytab.sh")
    static = repo / "edulution" / "frontend" / "dist"  # npm run build (image stage 1)
    if static.is_dir():
        shutil.copytree(static, dest / "static", dirs_exist_ok=True)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    build(Path(sys.argv[1]), Path(sys.argv[2]))

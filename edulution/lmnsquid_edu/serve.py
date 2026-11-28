# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Container entry point: ``python3 -I serve.py`` (isolated mode puts no script dir on the path)."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lmnsquid_edu.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())

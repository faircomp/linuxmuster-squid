# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Private runtime directories of the plugin (/run/lmn_squid and below), used as root.

Every directory the jobs and the keytab export use is created 0700 by an explicit chmod
(the WebUI worker may run with umask 0, and ``mkdir(parents=True)`` gives missing parents the
default mode: /run/lmn_squid was 0777 in the lab). Before use each one is checked with lstat:
a real directory, not a symlink, owned by the current user. One that is ours but open to
others may already hold planted entries: it is removed (``shutil.rmtree`` does not follow
symlinks) and created again. A symlink or a directory of another owner is refused.
The package also ships a tmpfiles.d entry for /run/lmn_squid (0700 root).
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

RUN_DIR = "/run/lmn_squid"


class RuntimeDirError(Exception):
    pass


def _check(path: Path) -> bool:
    """True if ``path`` is a private directory of ours; False if absent; raise if unsafe.

    A directory of ours with group/other bits is removed so that it is created again empty.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeDirError(f"{path} is not a directory (symlink?): refused, remove it")
    if st.st_uid != os.geteuid():
        raise RuntimeDirError(f"{path} belongs to uid {st.st_uid}: refused, remove it")
    if st.st_mode & 0o077:
        shutil.rmtree(path)
        return False
    return True


def secure_dir(path: str, base: str | None = None) -> Path:
    """Create or check ``path`` and every directory from ``base`` down to it, all 0700.

    ``base`` defaults to /run/lmn_squid for paths below it, else to ``path`` itself (tests).
    """
    target = Path(path)
    if base is None:
        run = Path(RUN_DIR)
        base = RUN_DIR if target == run or run in target.parents else path
    base_path = Path(base)
    if target != base_path and base_path not in target.parents:
        raise RuntimeDirError(f"{path} is not below {base}")
    chain = (
        [base_path]
        + [p for p in reversed(target.parents) if base_path in p.parents]
        + ([target] if target != base_path else [])
    )
    for directory in chain:
        if not _check(directory):
            os.mkdir(directory, 0o700)
            os.chmod(directory, 0o700)
            if not _check(directory):
                raise RuntimeDirError(f"{directory} could not be created privately")
    return target


def open_private(path: Path, flags: int) -> int:
    """os.open with O_NOFOLLOW and 0600: a planted symlink is refused, never followed."""
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise RuntimeDirError(f"{path}: {exc.strerror}") from None

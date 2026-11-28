# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write-only secrets (keytabs) in secrets_dir, for ``PUT /v1/secrets/{name}`` (ADR-020).

A secret is written, replaced or reported as present; it is never read back through the API.
Files are created ``0600`` by the service user (lmnsquid), atomically (temporary file in the
same directory, fsync, rename), so a container never mounts a half-written keytab.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

# Same rule as Instance.keytab_secret: a file name inside secrets_dir, nothing else.
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
MAX_BYTES = 64 * 1024  # a keytab of one account with a few enctypes is about 1 KiB


class SecretError(Exception):
    """The secret cannot be written; ``status`` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def check_name(name: str) -> None:
    if ".." in name or not NAME_RE.match(name):
        raise SecretError(422, "invalid secret name (a file name: letters, digits, . _ -)")


def write_secret(secrets_dir: str, name: str, data: bytes) -> None:
    check_name(name)
    if not data:
        raise SecretError(422, "empty secret")
    if len(data) > MAX_BYTES:
        raise SecretError(413, f"secret larger than {MAX_BYTES} bytes")
    root = Path(secrets_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = root / name
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    if st is not None and stat.S_ISDIR(st.st_mode):
        # What Docker left behind when it bound a missing keytab (up to 7.3.9): an empty
        # directory. Removed so the file can take its place; anything else is the admin's.
        try:
            os.rmdir(target)
        except OSError:
            raise SecretError(409, f"{target} is a directory that is not empty") from None
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".secret-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        # os.replace renames over a symlink (replaces the link, never writes through it).
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def describe_secret(secrets_dir: str, name: str) -> dict[str, Any]:
    """Whether the secret is there and when it was written; never its content or size."""
    check_name(name)
    try:
        st = os.lstat(Path(secrets_dir) / name)
    except FileNotFoundError:
        return {"name": name, "exists": False, "mtime": None}
    regular = stat.S_ISREG(st.st_mode) and st.st_size > 0
    return {"name": name, "exists": regular, "mtime": int(st.st_mtime) if regular else None}

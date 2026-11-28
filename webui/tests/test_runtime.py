# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Private runtime directories: 0700 whatever the umask, planted entries never followed."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from lmn_squid import jobs, runtime


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_created_0700_even_with_umask_0(tmp_path: Path) -> None:
    old = os.umask(0)
    try:
        d = runtime.secure_dir(str(tmp_path / "run" / "jobs"), base=str(tmp_path / "run"))
    finally:
        os.umask(old)
    assert mode(tmp_path / "run") == 0o700 and mode(d) == 0o700


def test_world_writable_dir_is_recreated_empty(tmp_path: Path) -> None:
    base = tmp_path / "run"
    base.mkdir()
    base.chmod(0o777)  # as the lab had it
    (base / "planted").write_text("x")
    runtime.secure_dir(str(base / "jobs"), base=str(base))
    assert mode(base) == 0o700
    assert sorted(p.name for p in base.iterdir()) == ["jobs"]


def test_symlink_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (tmp_path / "run").symlink_to(elsewhere)
    with pytest.raises(runtime.RuntimeDirError, match="symlink"):
        runtime.secure_dir(str(tmp_path / "run" / "jobs"), base=str(tmp_path / "run"))
    assert list(elsewhere.iterdir()) == []


def test_foreign_owner_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setattr(runtime.os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(runtime.RuntimeDirError, match="belongs to uid"):
        runtime.secure_dir(str(tmp_path / "run"))


def test_outside_the_base_is_refused(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeDirError):
        runtime.secure_dir(str(tmp_path / "a"), base=str(tmp_path / "b"))


def test_planted_lock_symlink_is_not_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(mode=0o700)
    (jobs_dir / "10.0.0.5.lock").symlink_to(victim)
    with pytest.raises(jobs.JobError):
        jobs.target_busy("10.0.0.5", str(jobs_dir))
    assert victim.read_text() == "keep"

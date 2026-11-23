# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Background jobs of the plugin (proxy host setup, keytab), detached from the WebUI worker.

A job is a separate process (``setup_runner.py`` under the WebUI's own Python) that gets its
input, passwords included, on stdin only: never as an argument, in the environment or in a
file. It writes its progress to ``/run/lmn_squid/jobs/<id>.json`` (tmpfs, 0600): the step list
with status and output, never a password, token or keytab (``Reporter.scrub``). The WebUI only
reads that file, so a long apt run never blocks a worker, and a closed browser tab does not
stop the job. One job per target at a time (flock on ``<target>.lock``).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

from .runtime import RuntimeDirError, open_private, secure_dir

JOB_DIR = "/run/lmn_squid/jobs"
RUNNER = str(Path(__file__).resolve().parent / "setup_runner.py")
ID_RE = re.compile(r"^[0-9a-f]{16}$")
TARGET_RE = re.compile(r"^[A-Za-z0-9.:-]{1,253}$")
MAX_DETAIL = 4000
KEEP_SECONDS = 24 * 3600


class JobError(Exception):
    pass


def _dir(job_dir: str) -> Path:
    try:
        return secure_dir(job_dir)
    except RuntimeDirError as exc:
        raise JobError(str(exc)) from None


def _write(path: Path, state: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".job-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _lock_path(job_dir: str, target: str) -> Path:
    if not TARGET_RE.match(target):
        raise JobError("invalid target")
    return _dir(job_dir) / f"{target}.lock"


def target_busy(target: str, job_dir: str = JOB_DIR) -> bool:
    """Whether a job for ``target`` runs right now (its process holds the lock)."""
    try:
        fd = open_private(_lock_path(job_dir, target), os.O_RDWR | os.O_CREAT)
    except RuntimeDirError as exc:
        raise JobError(str(exc)) from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


@contextlib.contextmanager
def hold_target(target: str, job_dir: str = JOB_DIR) -> Iterator[None]:
    """Held by the runner for its whole lifetime; a second job for the target is refused."""
    try:
        fd = open_private(_lock_path(job_dir, target), os.O_RDWR | os.O_CREAT)
    except RuntimeDirError as exc:
        raise JobError(str(exc)) from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobError("Für dieses Ziel läuft schon ein Auftrag.") from None
        yield
    finally:
        os.close(fd)


def create(kind: str, target: str, steps: list[tuple[str, str]], job_dir: str = JOB_DIR) -> str:
    job_id = secrets.token_hex(8)
    state = {
        "id": job_id,
        "kind": kind,
        "target": target,
        "status": "running",
        "started": int(time.time()),
        "finished": None,
        "steps": [
            {"id": sid, "label": label, "status": "pending", "detail": ""} for sid, label in steps
        ],
        "result": {},
        "error": None,
    }
    _write(_dir(job_dir) / f"{job_id}.json", state)
    return job_id


def load(job_id: str, job_dir: str = JOB_DIR) -> dict[str, Any] | None:
    if not ID_RE.match(job_id or ""):
        return None
    try:
        data: dict[str, Any] = json.loads((Path(job_dir) / f"{job_id}.json").read_text())
        return data
    except (OSError, ValueError):
        return None


def prune(job_dir: str = JOB_DIR, now: float | None = None) -> None:
    """Drop finished jobs older than a day (the directory is tmpfs anyway)."""
    now = now or time.time()
    with contextlib.suppress(OSError):
        for path in Path(job_dir).glob("*.json"):
            if now - path.stat().st_mtime > KEEP_SECONDS:
                path.unlink()


def spawn(
    kind: str,
    target: str,
    steps: list[tuple[str, str]],
    payload: dict[str, Any],
    job_dir: str = JOB_DIR,
    python: str = sys.executable,
    runner: str = RUNNER,
) -> str:
    """Start the runner for ``kind`` on ``target``; ``payload`` (secrets incl.) goes to stdin."""
    if target_busy(target, job_dir):
        raise JobError("Für dieses Ziel läuft schon ein Auftrag.")
    prune(job_dir)
    job_id = create(kind, target, steps, job_dir)
    # runner tracebacks, no secrets in them; a new file in the private directory
    log = os.fdopen(
        open_private(_dir(job_dir) / f"{job_id}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL), "ab"
    )
    try:
        os.fchmod(log.fileno(), 0o600)
        proc = subprocess.Popen(
            [python, "-I", runner, job_dir, job_id],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log,
            close_fds=True,
            start_new_session=True,  # outlives the WebUI worker and the browser tab
        )
    finally:
        log.close()
    assert proc.stdin is not None
    proc.stdin.write(json.dumps({"kind": kind, "target": target, **payload}).encode("utf-8"))
    proc.stdin.close()
    return job_id


def scan_host_key(ip: str, python: str = sys.executable, runner: str = RUNNER) -> dict[str, str]:
    """Step 1 of the setup in a separate process (see setup_runner.py); raises on failure."""
    proc = subprocess.run(
        [python, "-I", runner, "--scan", ip],
        capture_output=True,
        text=True,
        timeout=40,
    )
    if proc.returncode != 0:
        last = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        raise JobError(last[-300:])
    data: dict[str, str] = json.loads(proc.stdout)
    return data


class Reporter:
    """Progress of one job, written to its state file after every change.

    ``scrub`` holds every secret of the job (passwords, token); they are cut out of every
    text before it is written, as a second line of defence behind not printing them.
    """

    def __init__(self, job_id: str, job_dir: str = JOB_DIR) -> None:
        self.path = Path(job_dir) / f"{job_id}.json"
        loaded = load(job_id, job_dir)
        if loaded is None:
            raise JobError(f"job {job_id} unknown")
        self.state: dict[str, Any] = loaded
        self.scrub: list[str] = []

    def clean(self, text: str) -> str:
        text = str(text or "")
        for secret in self.scrub:
            if secret:
                text = text.replace(secret, "********")
        return text[-MAX_DETAIL:]

    def _step(self, sid: str) -> dict[str, Any]:
        step: dict[str, Any]
        for step in self.state["steps"]:
            if step["id"] == sid:
                return step
        raise JobError(f"unknown step {sid}")

    def set(self, sid: str, status: str, detail: str = "") -> None:
        step = self._step(sid)
        step["status"] = status
        if detail:
            step["detail"] = self.clean(detail)
        _write(self.path, self.state)

    def result(self, **values: Any) -> None:
        self.state["result"].update(values)
        _write(self.path, self.state)

    def finish(self, error: str | None = None) -> None:
        self.state["status"] = "failed" if error else "ok"
        self.state["error"] = self.clean(error) if error else None
        self.state["finished"] = int(time.time())
        for step in self.state["steps"]:
            if step["status"] in ("pending", "running"):
                step["status"] = "skipped" if error is None else "not_run"
        _write(self.path, self.state)

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Background jobs of the plugin (proxy host setup, keytab), detached from the WebUI worker.

A job is a separate process (``setup_runner.py`` under the WebUI's own Python) that gets its
input, passwords included, on stdin only: never as an argument, in the environment or in a
file. It writes its progress to ``/run/lmn_squid/jobs/<id>.json`` (tmpfs, 0600): the step list
with status and output, never a password, token or keytab (``Reporter.scrub``). The WebUI only
reads that file, so a long apt run never blocks a worker, and a closed browser tab does not
stop the job.

Where systemd runs (the school server), the runner is started with ``systemd-run`` as a
transient unit ``lmn-squid-job-<id>`` outside the WebUI's cgroup: restarting or upgrading the
WebUI (``KillMode=control-group``) no longer kills a setup halfway; ``--pipe`` hands the
WebUI's pipe to the unit, so the payload still goes in on stdin only. Without systemd-run it
falls back to a child process in its own session, as before.

Locks: one flock per host key (``<key>.lock``: the proxy's address and FQDN), held by the
runner for its whole life and shared by setup and keytab jobs, so two jobs never work on one
host at the same time. The lock file names the job holding it, so a refused start answers with
that job's id and the page can show its progress again. A job whose state still says
``running`` while none of its locks is held any more lost its process (killed, OOM, reboot):
:func:`status` reports it as failed ("abgebrochen") instead of running forever. The runner turns
SIGTERM and its overall time limit into the same clean end (:class:`JobAborted`).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

from .runtime import RuntimeDirError, open_private, secure_dir

JOB_DIR = "/run/lmn_squid/jobs"
RUNNER = str(Path(__file__).resolve().parent / "setup_runner.py")
ID_RE = re.compile(r"^[0-9a-f]{16}$")
TARGET_RE = re.compile(r"^[A-Za-z0-9.:-]{1,253}$")
MAX_DETAIL = 4000
KEEP_SECONDS = 24 * 3600
# Overall limit of one job (the runner aborts itself; systemd stops the unit a bit later).
JOB_TIMEOUT = 90 * 60
# A job not yet holding its locks this long after its start has lost its runner.
START_GRACE = 120
ABORTED = (
    "Auftrag abgebrochen: sein Prozess lebt nicht mehr (beendet, z. B. mit systemctl kill, "
    "Speichermangel oder Neustart des Schulservers). Erneut starten: alle Schritte sind "
    "wiederholbar."
)
BUSY = "Für dieses Ziel läuft schon ein Auftrag."


class JobError(Exception):
    pass


class JobBusy(JobError):
    """Another job holds a lock of this host; ``job`` is its id ("" if unknown)."""

    def __init__(self, job: str = "") -> None:
        super().__init__(BUSY)
        self.job = job


class JobAborted(BaseException):
    """Raised in the runner by SIGTERM or the overall time limit.

    A BaseException, so the steps' ``except Exception`` handlers do not swallow it while
    their ``finally`` blocks (closing SSH, removing temp files) still run.
    """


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
    return _dir(job_dir) / f"{target.lower()}.lock"


def lock_keys(values: Iterable[str]) -> list[str]:
    """The lock keys of a job: each host key once, lower case, sorted (one locking order)."""
    keys = {str(v).strip().lower() for v in values if str(v or "").strip()}
    for key in keys:
        if not TARGET_RE.match(key):
            raise JobError(f"invalid target {key!r}")
    return sorted(keys)


def _holder(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    found = os.read(fd, 64).decode("ascii", "replace").strip()
    return found if ID_RE.match(found) else ""


def busy_job(locks: Iterable[str], job_dir: str = JOB_DIR) -> str | None:
    """None if no job holds any of ``locks``; else the holder's job id ("" if unknown)."""
    for key in lock_keys(locks):
        try:
            fd = open_private(_lock_path(job_dir, key), os.O_RDWR | os.O_CREAT)
        except RuntimeDirError as exc:
            raise JobError(str(exc)) from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return _holder(fd)
        finally:
            os.close(fd)
    return None


def target_busy(target: str, job_dir: str = JOB_DIR) -> bool:
    """Whether a job for ``target`` runs right now (its process holds the lock)."""
    return busy_job([target], job_dir) is not None


@contextlib.contextmanager
def hold_targets(locks: Iterable[str], job_dir: str = JOB_DIR, job_id: str = "") -> Iterator[None]:
    """Held by the runner for its whole lifetime; a second job on one of the keys is refused."""
    fds: list[int] = []
    try:
        for key in lock_keys(locks):
            try:
                fd = open_private(_lock_path(job_dir, key), os.O_RDWR | os.O_CREAT)
            except RuntimeDirError as exc:
                raise JobError(str(exc)) from None
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise JobBusy(_holder(fd)) from None
            if job_id:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, job_id.encode("ascii"))
        yield
    finally:
        for fd in fds:
            os.close(fd)


def hold_target(target: str, job_dir: str = JOB_DIR) -> contextlib.AbstractContextManager[None]:
    return hold_targets([target], job_dir)


def create(
    kind: str,
    target: str,
    steps: list[tuple[str, str]],
    job_dir: str = JOB_DIR,
    locks: Iterable[str] | None = None,
) -> str:
    job_id = secrets.token_hex(8)
    state = {
        "id": job_id,
        "kind": kind,
        "target": target,
        "locks": lock_keys(locks if locks is not None else [target]),
        "attached": False,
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


def status(job_id: str, job_dir: str = JOB_DIR, now: float | None = None) -> dict[str, Any] | None:
    """The job state for the WebUI; a ``running`` job whose process is gone becomes failed.

    Gone = none of its locks is held, and the runner had taken them (``attached``) or the job
    is older than :data:`START_GRACE`. The flock dies with the process, so this is reliable.
    """
    state = load(job_id, job_dir)
    if state is None or state.get("status") != "running":
        return state
    now = now or time.time()
    if not state.get("attached") and now - int(state.get("started") or 0) < START_GRACE:
        return state
    if busy_job(state.get("locks") or [state.get("target", "")], job_dir) is not None:
        return state
    _mark_failed(state, ABORTED, now)
    with contextlib.suppress(OSError, JobError):
        _write(_dir(job_dir) / f"{job_id}.json", state)
    return state


def _mark_failed(state: dict[str, Any], error: str, now: float | None = None) -> None:
    state["status"] = "failed"
    state["error"] = error
    state["finished"] = int(now or time.time())
    for step in state.get("steps") or []:
        if step.get("status") == "running":
            step["status"] = "failed"
            step["detail"] = (
                (step.get("detail") or "") + ("\n" if step.get("detail") else "") + error
            )
        elif step.get("status") == "pending":
            step["status"] = "not_run"


def list_jobs(job_dir: str = JOB_DIR) -> list[dict[str, Any]]:
    """Summaries of the jobs still on file (a day), running first, newest first."""
    found = []
    with contextlib.suppress(OSError):
        for path in Path(job_dir).glob("*.json"):
            state = status(path.stem, job_dir)
            if state is None:
                continue
            found.append(
                {k: state.get(k) for k in ("id", "kind", "target", "status", "started", "error")}
            )
    found.sort(key=lambda j: (j["status"] != "running", -(j["started"] or 0)))
    return found


def prune(job_dir: str = JOB_DIR, now: float | None = None) -> None:
    """Drop job files older than a day, their logs, and locks nobody holds (tmpfs anyway)."""
    now = now or time.time()
    with contextlib.suppress(OSError):
        for path in Path(job_dir).iterdir():
            if path.suffix not in (".json", ".log", ".lock"):
                continue
            with contextlib.suppress(OSError, JobError):
                if now - path.lstat().st_mtime <= KEEP_SECONDS:
                    continue
                if path.suffix == ".lock" and busy_job([path.stem], job_dir) is not None:
                    continue
                path.unlink()


def systemd_run_path() -> str | None:
    """systemd-run if this host runs systemd and we may start system units (root)."""
    if os.geteuid() != 0 or not os.path.isdir("/run/systemd/system"):
        return None
    return shutil.which("systemd-run")


def _fail_start(job_dir: str, job_id: str, why: str) -> None:
    state = load(job_id, job_dir)
    if state is not None and state.get("status") == "running":
        _mark_failed(state, f"Auftrag konnte nicht gestartet werden: {why}")
        with contextlib.suppress(OSError, JobError):
            _write(_dir(job_dir) / f"{job_id}.json", state)


def _log_tail(job_dir: str, job_id: str) -> str:
    try:
        text = (Path(job_dir) / f"{job_id}.log").read_text(errors="replace").strip()
    except OSError:
        return ""
    return text.splitlines()[-1][-300:] if text else ""


def spawn(
    kind: str,
    target: str,
    steps: list[tuple[str, str]],
    payload: dict[str, Any],
    job_dir: str = JOB_DIR,
    python: str = sys.executable,
    runner: str = RUNNER,
    locks: Iterable[str] | None = None,
    systemd_run: str | None | bool = True,
    settle: float = 1.0,
) -> str:
    """Start the runner for ``kind`` on ``target``; ``payload`` (secrets incl.) goes to stdin.

    ``systemd_run``: True = use it if available, None/False = never, a path = that binary.
    Raises :class:`JobBusy` (with the running job's id) or :class:`JobError`; a runner that
    cannot be started leaves a failed job behind, never a "running" one.
    """
    keys = lock_keys(locks if locks is not None else [target])
    holder = busy_job(keys, job_dir)
    if holder is not None:
        raise JobBusy(holder)
    prune(job_dir)
    job_id = create(kind, target, steps, job_dir, locks=keys)
    argv = [python, "-I", runner, job_dir, job_id]
    unit_tool = systemd_run_path() if systemd_run is True else (systemd_run or None)
    if unit_tool:
        argv = [
            str(unit_tool),
            f"--unit=lmn-squid-job-{job_id}",
            f"--description=linuxmuster-squid WebUI job {kind} {target}",
            "--collect",
            "--quiet",
            "--pipe",
            f"--property=RuntimeMaxSec={JOB_TIMEOUT + 300}",
            "--",
            *argv,
        ]
    data = json.dumps({"kind": kind, "target": target, "locks": keys, **payload}).encode("utf-8")
    # runner tracebacks, no secrets in them; a new file in the private directory
    log = os.fdopen(
        open_private(_dir(job_dir) / f"{job_id}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL), "ab"
    )
    try:
        os.fchmod(log.fileno(), 0o600)
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log,
                close_fds=True,
                start_new_session=True,  # outlives the WebUI worker and the browser tab
            )
        except OSError as exc:
            _fail_start(job_dir, job_id, f"{argv[0]}: {exc.strerror or exc}")
            raise JobError(f"Auftrag konnte nicht gestartet werden: {exc}") from None
    finally:
        log.close()
    try:
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.close()
    except OSError as exc:  # BrokenPipe: the runner died before reading its input
        proc.kill()
        _fail_start(job_dir, job_id, f"Eingabe nicht übergeben ({exc})")
        raise JobError("Auftrag konnte nicht gestartet werden") from None
    finally:
        del data
    deadline = time.monotonic() + settle
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            if code != 0:
                why = _log_tail(job_dir, job_id) or f"Exit {code}"
                _fail_start(job_dir, job_id, why)
                raise JobError(f"Auftrag konnte nicht gestartet werden: {why}")
            break
        time.sleep(0.05)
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

    def attach(self) -> None:
        """The runner holds the job's locks from now on (see :func:`status`)."""
        self.state["attached"] = True
        self.state["pid"] = os.getpid()
        _write(self.path, self.state)

    def abort(self, error: str) -> None:
        """End after SIGTERM or the time limit: the running step failed, the rest did not run."""
        _mark_failed(self.state, self.clean(error))
        _write(self.path, self.state)

    def finish(self, error: str | None = None) -> None:
        self.state["status"] = "failed" if error else "ok"
        self.state["error"] = self.clean(error) if error else None
        self.state["finished"] = int(time.time())
        for step in self.state["steps"]:
            if step["status"] in ("pending", "running"):
                step["status"] = "skipped" if error is None else "not_run"
        _write(self.path, self.state)

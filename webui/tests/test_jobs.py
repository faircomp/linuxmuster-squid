# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Background jobs: a dead runner never stays "running", SIGTERM and the time limit end a job
cleanly, start failures leave a failed job, one lock per host shared by setup and keytab,
a refused start names the running job, clean-up of the job directory."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import WEBUI, WebUI

from lmn_squid import jobs, precheck, views

RUNNER = WEBUI / "lmn_squid" / "setup_runner.py"
PASSWORD = "S3cret-ssh-pass!"


def wait_for(pred: Any, timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not reached")


def slow_runner(tmp_path: Path, job_timeout: int = 0) -> str:
    """The real setup_runner.py with a setup step that just waits (no SSH)."""
    wrapper = tmp_path / "slow_runner.py"
    wrapper.write_text(
        "import importlib, importlib.util, sys, time, types\n"
        f"spec = importlib.util.spec_from_file_location('setup_runner', {str(RUNNER)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "pkg = m._package()\n"
        "fake = types.ModuleType(pkg + '.sshsetup')\n"
        "def run_setup(payload, rep):\n"
        "    rep.set('a', 'running')\n"
        "    time.sleep(60)\n"
        "fake.run_setup = run_setup\n"
        "sys.modules[pkg + '.sshsetup'] = fake\n"
        + (
            f"importlib.import_module(pkg + '.jobs').JOB_TIMEOUT = {job_timeout}\n"
            if job_timeout
            else ""
        )
        + "sys.exit(m.main(sys.argv))\n"
    )
    return str(wrapper)


def start_slow(tmp_path: Path, job_timeout: int = 0) -> tuple[str, str, dict[str, Any]]:
    d = str(tmp_path / "jobs")
    job = jobs.spawn(
        "setup",
        "10.0.0.5",
        [("a", "A"), ("b", "B")],
        {"password": PASSWORD},
        job_dir=d,
        runner=slow_runner(tmp_path, job_timeout),
        locks=["10.0.0.5", "proxy.lmn.lan"],
        systemd_run=None,
        settle=0.0,
    )
    state = wait_for(lambda: (s := jobs.load(job, d)) and s.get("attached") and s)
    return d, job, state


# ------------------------------------------------------------------ H1: a dead runner
def test_killed_runner_is_reported_as_aborted(tmp_path: Path) -> None:
    d, job, state = start_slow(tmp_path)
    assert jobs.status(job, d)["status"] == "running"  # alive: lock held
    os.kill(state["pid"], signal.SIGKILL)  # OOM killer, cgroup kill: no handler runs
    final = wait_for(lambda: (s := jobs.status(job, d)) and s["status"] != "running" and s)
    assert final["status"] == "failed" and final["error"] == jobs.ABORTED
    steps = {s["id"]: s["status"] for s in final["steps"]}
    assert steps == {"a": "failed", "b": "not_run"}
    assert jobs.load(job, d)["status"] == "failed"  # written back, not only reported


@pytest.mark.parametrize("how", ["sigterm", "time limit"])
def test_sigterm_and_time_limit_end_the_job_cleanly(tmp_path: Path, how: str) -> None:
    d, job, state = start_slow(tmp_path, job_timeout=1 if how == "time limit" else 0)
    if how == "sigterm":
        os.kill(state["pid"], signal.SIGTERM)
    final = wait_for(lambda: (s := jobs.load(job, d)) and s["status"] != "running" and s)
    assert final["status"] == "failed"
    assert ("SIGTERM" if how == "sigterm" else "Zeitlimit") in final["error"]
    assert final["steps"][0]["status"] == "failed" and final["steps"][1]["status"] == "not_run"
    assert PASSWORD not in json.dumps(final)
    wait_for(lambda: jobs.busy_job(["10.0.0.5"], d) is None)  # the locks are free again


def test_a_job_that_did_not_attach_yet_is_not_aborted(tmp_path: Path) -> None:
    d = str(tmp_path)
    job = jobs.create("setup", "10.0.0.5", [("a", "A")], d)
    assert jobs.status(job, d)["status"] == "running"  # within the start grace
    later = time.time() + jobs.START_GRACE + 1
    assert jobs.status(job, d, now=later)["status"] == "failed"


# ------------------------------------------------------------------ L5: start failures
def test_runner_that_cannot_start_leaves_a_failed_job(tmp_path: Path) -> None:
    d = str(tmp_path / "jobs")
    with pytest.raises(jobs.JobError, match="nicht gestartet"):
        jobs.spawn("setup", "10.0.0.5", [("a", "A")], {}, job_dir=d, python="/nonexistent/py",
                   systemd_run=None)  # fmt: skip
    crash = tmp_path / "crash.py"
    crash.write_text("import sys\nsys.stderr.write('ImportError: no module foo\\n')\nsys.exit(1)\n")
    with pytest.raises(jobs.JobError, match="ImportError"):
        jobs.spawn("setup", "10.0.0.6", [("a", "A")], {}, job_dir=d, runner=str(crash),
                   systemd_run=None, settle=5.0)  # fmt: skip
    found = jobs.list_jobs(d)
    assert len(found) == 2 and all(j["status"] == "failed" for j in found)
    assert any("ImportError" in (j["error"] or "") for j in found)


def test_spawn_through_systemd_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, argv: list[str], **kw: Any) -> None:
            seen["argv"], seen["kw"] = argv, kw
            self.stdin = self

        def write(self, data: bytes) -> None:
            seen["stdin"] = data

        def close(self) -> None:
            pass

        def poll(self) -> None:
            return None

    monkeypatch.setattr(jobs.subprocess, "Popen", FakePopen)
    job = jobs.spawn("keytab", "proxy", [("a", "A")], {"password": PASSWORD},
                     job_dir=str(tmp_path), systemd_run="/usr/bin/systemd-run", settle=0.0)  # fmt: skip
    argv = seen["argv"]
    assert argv[:2] == ["/usr/bin/systemd-run", f"--unit=lmn-squid-job-{job}"]
    assert "--pipe" in argv and "--collect" in argv
    assert any(a.startswith("--property=RuntimeMaxSec=") for a in argv)
    assert argv[argv.index("--") + 1 :][1:] == ["-I", jobs.RUNNER, str(tmp_path), job]
    assert PASSWORD not in " ".join(argv) and json.loads(seen["stdin"])["password"] == PASSWORD


# ----------------------------------------- M8/M10: one lock per host, the holder is named
def test_setup_and_keytab_share_the_host_lock(tmp_path: Path) -> None:
    d = str(tmp_path)
    with jobs.hold_targets(["10.0.0.5", "proxy.lmn.lan"], d, "0123456789abcdef"):
        # a keytab job for a connection on the same host (same FQDN, other URL host)
        with pytest.raises(jobs.JobBusy) as busy:
            jobs.spawn("keytab", "proxy", [("a", "A")], {}, job_dir=d,
                       locks=["proxy.example", "PROXY.lmn.lan"], systemd_run=None)  # fmt: skip
        assert busy.value.job == "0123456789abcdef"
        with pytest.raises(jobs.JobBusy):
            with jobs.hold_targets(["10.0.0.5"], d):
                pass
    assert jobs.busy_job(["10.0.0.5", "proxy.lmn.lan"], d) is None


def test_busy_answer_carries_the_running_job(webui: WebUI, monkeypatch: pytest.MonkeyPatch) -> None:
    webui.call("POST", "/api/lmn/squid/connections", {
        "name": "proxy", "url": "https://10.0.0.5:8443", "token": "t" * 20,
        "fqdn": "proxy.lmn.lan"})  # fmt: skip

    def busy(*a: Any, **k: Any) -> str:
        assert k["locks"] == ["10.0.0.5", "proxy.lmn.lan"]
        raise jobs.JobBusy("0123456789abcdef")

    monkeypatch.setattr(views.jobs, "spawn", busy)
    monkeypatch.setattr(views.precheck, "keytab_target", lambda *a: precheck.Result())
    status, body = webui.call("POST", "/api/lmn/squid/proxy/keytab", {})
    assert (status, body["error"], body["job"]) == (409, "busy", "0123456789abcdef")


def test_jobs_list_for_a_reloaded_page(webui: WebUI, tmp_path: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    d = str(tmp_path / "jobs")
    old = jobs.create("setup", "10.0.0.6", [("a", "A")], d)
    rep = jobs.Reporter(old, d)
    rep.finish("kaputt")
    running = jobs.create("setup", "10.0.0.5", [("a", "A")], d)
    original = jobs.list_jobs
    monkeypatch.setattr(views.jobs, "list_jobs", lambda: original(d))
    status, body = webui.call("GET", "/api/lmn/squid/jobs")
    assert status == 200 and [j["id"] for j in body] == [running, old]
    assert body[0]["status"] == "running" and body[1]["error"] == "kaputt"


# ------------------------------------------------------------------ L4: clean-up
def test_prune_drops_old_json_log_and_free_locks(tmp_path: Path) -> None:
    d = str(tmp_path)
    job = jobs.create("setup", "10.0.0.5", [("a", "A")], d)
    (tmp_path / f"{job}.log").write_text("trace")
    assert not jobs.target_busy("10.0.0.5", d)  # creates 10.0.0.5.lock
    old = time.time() - jobs.KEEP_SECONDS - 10
    for path in tmp_path.iterdir():
        os.utime(path, (old, old))
    with jobs.hold_targets(["10.0.0.9"], d):
        os.utime(tmp_path / "10.0.0.9.lock", (old, old))
        jobs.prune(d)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["10.0.0.9.lock"]  # still held


def test_runner_holds_all_locks_and_writes_its_id(tmp_path: Path) -> None:
    d, job, _ = start_slow(tmp_path)
    try:
        assert jobs.busy_job(["proxy.lmn.lan"], d) == job
        assert jobs.busy_job(["10.0.0.5"], d) == job
    finally:
        os.kill(jobs.load(job, d)["pid"], signal.SIGTERM)
        wait_for(lambda: jobs.load(job, d)["status"] != "running")


def test_runner_rejects_a_busy_host(tmp_path: Path) -> None:
    """Two starts racing past the WebUI check: the second runner ends at once, failed."""
    import subprocess

    d = str(tmp_path)
    job = jobs.create("setup", "10.0.0.5", [("a", "A")], d)
    with jobs.hold_targets(["10.0.0.5"], d, "0123456789abcdef"):
        proc = subprocess.run(
            [sys.executable, "-I", str(RUNNER), d, job],
            input=json.dumps({"kind": "setup", "target": "10.0.0.5", "locks": ["10.0.0.5"]}),
            capture_output=True, text=True, timeout=60,
        )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    state = jobs.load(job, d)
    assert state["status"] == "failed" and state["error"] == jobs.BUSY

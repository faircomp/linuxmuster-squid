# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""The job runner of a keytab run (cold check ui-kit m4): it logs in to the DC first, in the
one session the whole action uses, records the result the route waits for (early 409
dc_auth), and stops before anything else when the login is refused."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from lmn_squid import jobs, sshsetup
from lmnsquid_edu import dc, runner

LOGIN = {"host": "10.0.0.1", "user": "admin", "password": "dc-pw", "sudo_password": "dc-pw",
         "keytype": "ssh-ed25519", "key": "AAAA"}  # fmt: skip


def start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refuse: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    job_dir = str(tmp_path / "jobs")
    job = jobs.create("keytab", "lab", sshsetup.KEYTAB_STEPS, job_dir, locks=["10.0.0.5"])
    seen: dict[str, Any] = {"sessions": 0, "logins": 0, "closed": 0, "keytab": None}

    class Session:
        def __init__(self, login: dc.DcLogin, *a: Any) -> None:
            seen["sessions"] += 1
            assert login.password == "dc-pw"

        def login_check(self) -> None:
            seen["logins"] += 1
            if refuse:
                raise dc.DcError("dc_auth", "SSH-Anmeldung am Schulserver: Authentication failed.")

        def agent(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
            raise AssertionError("no agent call in this test")

        def close(self) -> None:
            seen["closed"] += 1

    def run_keytab(payload: dict[str, Any], rep: jobs.Reporter, **kw: Any) -> None:
        # the check and the key are made with the same session object
        seen["keytab"] = (kw["check"], kw["make_keytab"])
        rep.set("keytab", "ok", "fake")
        rep.finish()

    monkeypatch.setattr(dc, "DcSession", Session)
    monkeypatch.setattr(sshsetup, "run_keytab", run_keytab)
    payload = {"kind": "keytab", "target": "lab", "locks": ["10.0.0.5"], "connection": "lab",
               "fqdn": "p.dev.lmschule.de", "dc": dict(LOGIN)}  # fmt: skip
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert runner.main(["runner.py", job_dir, job]) == 0
    state = jobs.load(job, job_dir)
    assert state is not None
    return state, seen


def test_a_refused_dc_login_ends_the_job_before_anything_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, seen = start(tmp_path, monkeypatch, refuse=True)
    assert state["result"]["dc_login"] == "failed"
    assert "Authentication failed" in state["result"]["dc_message"]
    assert state["status"] == "failed" and seen["keytab"] is None
    assert seen == {"sessions": 1, "logins": 1, "closed": 1, "keytab": None}
    assert "dc-pw" not in json.dumps(state)


def test_the_login_is_checked_first_and_the_session_serves_the_whole_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, seen = start(tmp_path, monkeypatch, refuse=False)
    assert state["result"]["dc_login"] == "ok" and state["status"] == "ok"
    assert seen["sessions"] == 1 and seen["logins"] == 1 and seen["closed"] == 1
    assert seen["keytab"] is not None

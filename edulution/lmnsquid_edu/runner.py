# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Entry point of a background job of the edulution plugin: ``python3 -I runner.py <dir> <id>``.

The counterpart of the WebUI's ``setup_runner.py`` (same jobs module, same steps of
``sshsetup``), with what differs on this host: the connections live in the plugin's volume,
the keytab is made on the DC over SSH with the administrator's login of this job (``dc``
in the payload, from stdin only), and the bundled linuxmuster-squid package is the image's.
"""

from __future__ import annotations

import json
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lmn_squid import jobs, sshsetup  # noqa: E402
from lmn_squid.connections import ConnectionStore  # noqa: E402

from lmnsquid_edu import dc  # noqa: E402
from lmnsquid_edu.settings import DATA_DIR  # noqa: E402

PACKAGE_DIR = os.environ.get("LMNSQUID_EDU_PACKAGES", "/opt/lmn-squid-edu/packages")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: runner.py <job dir> <job id>", file=sys.stderr)
        return 2
    job_dir, job_id = argv[1], argv[2]
    payload = json.loads(sys.stdin.read())
    sys.stdin.close()
    rep = jobs.Reporter(job_id, job_dir)
    login = dc.DcLogin.from_payload(payload.pop("dc"))
    rep.scrub += [login.password, login.sudo_password]
    store = ConnectionStore(os.path.join(DATA_DIR, "connections.yml"))
    session: dc.DcSession | None = None

    def stop(signum: int, _frame: object) -> None:
        if signum == signal.SIGALRM:
            minutes = jobs.JOB_TIMEOUT // 60
            raise jobs.JobAborted(f"Zeitlimit von {minutes} Minuten überschritten, abgebrochen")
        raise jobs.JobAborted("Auftrag beendet (SIGTERM), abgebrochen")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(jobs.JOB_TIMEOUT)
    try:
        locks = payload.get("locks") or [str(payload.get("target"))]
        with jobs.hold_targets(locks, job_dir, job_id):
            rep.attach()
            # one SSH session to the DC for the whole job (target check and key, G5)
            session = dc.DcSession(login)
            maker = dc.keytab_maker(session)
            if payload.get("kind") == "setup":
                sshsetup.run_setup(
                    payload, rep, store=store, package_dir=PACKAGE_DIR, make_keytab=maker
                )
            elif payload.get("kind") == "keytab":
                # the login first, in the session the job then uses: the route waits for
                # this result and answers a wrong DC password at once (recheck finding 3)
                try:
                    session.login_check()
                except dc.DcError as exc:
                    rep.result(dc_login="failed", dc_message=exc.message)
                    rep.set("keytab", "failed", exc.message + " Im AD wurde nichts geändert.")
                    rep.finish("Anmeldung am Schulserver fehlgeschlagen")
                    return 0
                rep.result(dc_login="ok")
                sshsetup.run_keytab(
                    payload, rep, store=store, check=dc.keytab_check(session), make_keytab=maker
                )
            else:
                rep.finish("unbekannter Auftrag")
    except jobs.JobError as exc:
        rep.finish(str(exc))
    except jobs.JobAborted as exc:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        rep.abort(str(exc))
        return 1
    finally:
        signal.alarm(0)
        if session is not None:
            session.close()
        payload.clear()
        login.password = login.sudo_password = ""
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Entry point of a background job (jobs.spawn): ``python3 -I setup_runner.py <job dir> <id>``.

Reads the job's input from stdin (the only way secrets reach it), holds the target's lock for
its lifetime and runs the fixed steps of sshsetup. The plugin's modules are loaded as a
package without its ``__init__`` (which needs the running WebUI).
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path


def _package() -> str:
    name = "lmn_squid_job"
    if name not in sys.modules:
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(Path(__file__).resolve().parent)]
        sys.modules[name] = pkg
    return name


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: setup_runner.py <job dir> <job id>", file=sys.stderr)
        return 2
    job_dir, job_id = argv[1], argv[2]
    payload = json.loads(sys.stdin.read())
    sys.stdin.close()
    pkg = _package()
    jobs = importlib.import_module(f"{pkg}.jobs")
    sshsetup = importlib.import_module(f"{pkg}.sshsetup")
    rep = jobs.Reporter(job_id, job_dir)
    try:
        with jobs.hold_target(str(payload.get("target")), job_dir):
            if payload.get("kind") == "setup":
                sshsetup.run_setup(payload, rep)
            elif payload.get("kind") == "keytab":
                sshsetup.run_keytab(payload, rep)
            else:
                rep.finish("unbekannter Auftrag")
    except jobs.JobError as exc:
        rep.finish(str(exc))
    finally:
        payload.clear()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

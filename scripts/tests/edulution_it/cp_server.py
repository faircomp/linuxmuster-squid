# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""A real control plane (fake Docker) with activity data on its TLS listener 0.0.0.0:18443;
writes its certificate's SHA-256 to /shared/cp.fp."""

import hashlib
import importlib.util
import os
import ssl
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import uvicorn

sys.path.insert(0, "/src/controlplane")
from lmnsquid import activity
from lmnsquid.api import create_app
from lmnsquid.config import Settings
from lmnsquid.models import Instance
from lmnsquid.reconciler import Reconciler
from lmnsquid.store import Store
from lmnsquid.updater import Updater

spec = importlib.util.spec_from_file_location(
    "cpt", "/src/controlplane/tests/conftest.py"
)
cpt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cpt)

base = "/var/tmp/cp"
os.makedirs(base, exist_ok=True)
subprocess.run(
    ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
     "-nodes", "-days", "2", "-subj", "/CN=cp", "-keyout", f"{base}/api.key",
     "-out", f"{base}/api.crt"],
    check=True, capture_output=True,
)  # fmt: skip
der = ssl.PEM_cert_to_DER_cert(Path(f"{base}/api.crt").read_text())
Path("/shared/cp.fp").write_text(hashlib.sha256(der).hexdigest())
settings = Settings(
    api_token="it-token-0123456789abcdef0123456789",
    instances_dir=f"{base}/instances",
    secrets_dir=f"{base}/secrets",
    blocklists_dir=f"{base}/blocklists",
    catalog_dir=f"{base}/catalog",
    activity_dir=f"{base}/activity",
    activity_spool_dir=f"{base}/spool",
)
store = Store(settings.instances_dir)
docker = cpt.FakeDockerService(
    secrets_dir=settings.secrets_dir, blocklists_dir=settings.blocklists_dir
)
inst = Instance(
    school="default-school", role="students", ad_group="students", realm="DEV.LMSCHULE.DE",
    visible_hostname="proxy.dev.lmschule.de", keytab_secret="proxy.keytab", image="x/y:1",
    activity_log_enabled=True, activity_ack_by="it", activity_ack_at="now",
)  # fmt: skip
store.put(inst)
docker.ensure_running(inst)
now = int(time.time())
spool = activity.ensure_spool(settings.activity_spool_dir, inst.name)
lines = "".join(
    f"{now - 120} {u}@DEV.LMSCHULE.DE site-{u}.example 200 TCP_TUNNEL 100 -\n"
    for u in ("dstest01", "s5a2", "dsextra01", "s7c1", "dslehr01")
)
lines += (
    f"{now - 60} dstest01@DEV.LMSCHULE.DE lotto.example 403 TCP_DENIED 10 gambling\n"
)
(spool / f"act-{now:010d}-it000000-000001.log").write_text(lines)
activity.collect_instance(
    inst, settings.activity_dir, settings.activity_spool_dir, ZoneInfo("Europe/Berlin")
)
app = create_app(
    settings,
    store,
    Reconciler(store, docker),
    docker,
    Updater(store, docker, Reconciler(store, docker)),
)
uvicorn.run(
    app,
    host="0.0.0.0",
    port=18443,
    log_level="warning",
    ssl_certfile=f"{base}/api.crt",
    ssl_keyfile=f"{base}/api.key",
)

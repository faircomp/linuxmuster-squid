# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""A real control plane (fake Docker) with activity data, on 127.0.0.1:18080, for the test."""

import importlib.util
import os
import sys
import time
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
    school="default-school",
    role="students",
    ad_group="students",
    realm="EX.LAN",
    visible_hostname="proxy.ex.lan",
    keytab_secret="proxy.keytab",
    image="x/y:1",
    activity_log_enabled=True,
    activity_ack_by="it",
    activity_ack_at="now",
)
store.put(inst)
docker.ensure_running(inst)
now = int(time.time())
spool = activity.ensure_spool(settings.activity_spool_dir, inst.name)
lines = "".join(
    f"{now - 120} {u}@EX.LAN site-{u}.example 200 TCP_TUNNEL 100 -\n"
    for u in ("s5a1", "s5a2", "s6b1", "dslehr01", "dsextra01")
)
lines += f"{now - 60} s5a1@EX.LAN lotto.example 403 TCP_DENIED 10 gambling\n"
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
uvicorn.run(app, host="127.0.0.1", port=18080, log_level="warning")

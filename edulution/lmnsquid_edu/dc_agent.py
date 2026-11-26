#!/usr/bin/python3
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs ON the school server (DC), as root, for one action of the edulution plugin (ADR-024).

The plugin copies this file, the unchanged modules of the WebUI plugin it needs (``keytab``,
``precheck``, ``sitefacts``, ``runtime``, ``client``, ``connections``) and
``provision-keytab.sh`` over SSH into a root-only directory and starts it once with
``sudo python3 -I``; the directory is removed afterwards. So the DC runs exactly the checked
steps the WebUI runs there (devices.csv and AD checks, account, rotation, export), nothing the
browser sends is executed, and nothing stays on the DC.

Usage: ``dc_agent.py <action> <base64 JSON arguments>``; the answer is one line
``LMNSQUID-DC <JSON>`` on stdout (a keytab as base64 in it, never written to a file the
agent does not delete).
"""

from __future__ import annotations

import base64
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MARK = "LMNSQUID-DC "


def site() -> dict:
    from lmn_squid import sitefacts

    s = sitefacts.read_site()
    return {
        "realm": s.realm,
        "domain": s.domain,
        "serverip": s.serverip,
        "server_fqdn": s.server_fqdn,
        "schools": sitefacts.schools(),
        "timezone": sitefacts.local_timezone(),
    }


def main(argv: list[str]) -> dict:
    sys.path.insert(0, HERE)
    from lmn_squid import keytab, precheck

    keytab.PROVISION_SCRIPT = os.path.join(HERE, "provision-keytab.sh")
    action = argv[1]
    args = json.loads(base64.b64decode(argv[2]).decode("utf-8")) if len(argv) > 2 else {}
    if action == "site":
        return {"site": site()}
    if action == "precheck":
        same = args.get("same_name")
        result = precheck.run(
            str(args.get("school") or ""),
            str(args.get("fqdn") or ""),
            str(args.get("ip") or ""),
            keytab.account_name(str(args.get("fqdn") or "x")),
            known_hosts=[str(h) for h in args.get("known_hosts") or []],
            same_name=tuple(same) if same else None,
        )
        try:
            facts = site()
        except Exception:  # noqa: BLE001 - the precheck names the missing site facts itself
            facts = {}
        return {"precheck": result.as_dict(), "site": facts}
    if action == "keytab_target":
        fqdn = str(args["fqdn"])
        result = precheck.keytab_target(
            fqdn,
            str(args["conn_host"]),
            str(args.get("conn_fqdn") or ""),
            keytab.account_name(fqdn),
        )
        return {"precheck": result.as_dict()}
    if action == "keytab":
        fqdn, account = str(args["fqdn"]), str(args["account"])
        if account != keytab.account_name(fqdn):
            return {"error": "Kontoname passt nicht zum FQDN"}
        try:
            was_disabled = keytab.is_disabled(keytab.account_attrs(account))
            state = keytab.ensure_account(account)
            rotate = "" if state == "angelegt" else ("drop" if args.get("drop_old") else "keep")
            data, _log = keytab.export(fqdn, account, rotate=rotate)
        except keytab.KeytabError as exc:
            return {"error": str(exc)}
        return {
            "keytab": base64.b64encode(data).decode("ascii"),
            "state": state,
            "rotate": rotate,
            "was_disabled": was_disabled,
        }
    if action == "disable":
        account = str(args["account"])
        if not account.startswith("squid-"):
            return {"ok": False, "message": "kein Dienstkonto dieses Plugins"}
        try:
            return {"ok": True, "message": keytab.disable_account(account)}
        except keytab.KeytabError as exc:
            return {"ok": False, "message": str(exc)}
    return {"error": f"unknown action {action!r}"}


if __name__ == "__main__":
    if os.geteuid() != 0:
        print(MARK + json.dumps({"error": "nicht als root gestartet"}))
        sys.exit(1)
    try:
        answer = main(sys.argv)
    except Exception as exc:  # noqa: BLE001 - one line for the plugin, never a traceback
        answer = {"error": f"{type(exc).__name__}: {exc}"}
    print(MARK + json.dumps(answer))

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Actions on the school server (DC) over SSH, with the administrator's login for one action.

The WebUI plugin runs as root on the DC; the edulution plugin does not, and must not get a
permanent way in (task decision 7). So every action that needs the DC (precheck of a new
proxy host, keytab, disabling a service account) asks the global administrator for an SSH
login of the DC and confirms the DC's host key first, exactly like the proxy setup does for a
new VM (ADR-021): ``RejectPolicy`` with the confirmed key as the only known host key, password
authentication only, no agent, no key files, the password only in memory and through ``sudo
-S`` on the channel's stdin. The work on the DC is :mod:`dc_agent` with the WebUI plugin's own
modules (see there); nothing is stored on either side.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from lmn_squid import keytab as keytab_mod
from lmn_squid import precheck, sshsetup

APP_DIR = Path(os.environ.get("LMNSQUID_EDU_APP", str(Path(__file__).resolve().parent.parent)))
PROVISION_SCRIPT = os.environ.get(
    "LMNSQUID_EDU_PROVISION", "/opt/lmn-squid-edu/share/provision-keytab.sh"
)
AGENT_MODULES = ("keytab", "precheck", "sitefacts", "runtime", "client", "connections")
REMOTE_DIR = "/run/lmn-squid-dc"
MARK = "LMNSQUID-DC "
HOSTKEY_TTL = 900.0
AGENT_TIMEOUT = 300.0

# Host keys of the DC fetched for a confirmation, per address, in this process only: the
# browser confirms a fingerprint, the key itself never comes back from the browser.
_HOSTKEYS: dict[str, tuple[float, dict[str, str]]] = {}


class DcError(Exception):
    """An action on the DC failed; ``code`` for the page: hostkey, login, agent."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class DcLogin:
    host: str
    user: str
    password: str
    sudo_password: str
    keytype: str
    key: str

    def payload(self) -> dict[str, str]:
        """For a job's stdin (never a file, an argument or the environment)."""
        return dict(self.__dict__)

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> "DcLogin":
        return cls(**{k: str(data[k]) for k in cls.__dataclass_fields__})


def scan(host: str) -> dict[str, str]:
    scanned = sshsetup.scan_host_key(host)
    _HOSTKEYS[host] = (time.monotonic(), scanned)
    return {
        "host": host,
        "keytype": scanned["keytype"],
        "fingerprint": scanned["fingerprint"],
    }


def login_from_body(host: str, data: Any, consume: bool) -> DcLogin:
    """The DC login of one action from the request body, against the confirmed host key.

    ``consume``: the confirmation is used up (an action that changes something); a precheck
    (read-only) may be followed by the setup within the same 15 minutes.
    """
    data = data if isinstance(data, dict) else {}
    scanned_at, scanned = _HOSTKEYS.get(host, (0.0, {}))
    if (
        not scanned
        or time.monotonic() - scanned_at > HOSTKEY_TTL
        or str(data.get("fingerprint") or "") != scanned["fingerprint"]
    ):
        raise DcError(
            "dc_hostkey",
            "Host-Key des Schulservers nicht (mehr) bestätigt: erneut holen und bestätigen.",
        )
    user = str(data.get("user") or "")
    password = str(data.get("password") or "")
    if not sshsetup.USER_RE.match(user) or not password:
        raise DcError("dc_auth", "SSH-Benutzer und Passwort des Schulservers nötig")
    if consume:
        _HOSTKEYS.pop(host, None)
    return DcLogin(
        host=host,
        user=user,
        password=password,
        sudo_password=str(data.get("sudo_password") or "") or password,
        keytype=scanned["keytype"],
        key=scanned["key"],
    )


def _bundle() -> list[tuple[Path, str]]:
    """(local file, name in the remote directory) of everything the agent needs."""
    pkg = APP_DIR / "lmn_squid"
    files = [(pkg / f"{m}.py", f"lmn_squid/{m}.py") for m in AGENT_MODULES]
    files.append((Path(__file__).resolve().parent / "dc_agent.py", "dc_agent.py"))
    files.append((Path(PROVISION_SCRIPT), "provision-keytab.sh"))
    return files


Connector = Callable[..., Any]


class DcSession:
    """One SSH session to the DC for one action of the administrator (cold check G5): it is
    opened at the first agent call, the agent's files are uploaded once, and every further
    call of the same action (a keytab job: the target check, then the key) uses it again.
    :meth:`close` removes the upload, drops the sudo credential and closes the session."""

    def __init__(self, login: DcLogin, connect_fn: Connector = sshsetup.connect) -> None:
        self.login = login
        self.connect_fn = connect_fn
        self.client: Any = None
        self.remote: Any = None
        self.made: list[str] = []  # the upload directory, once it exists

    def login_check(self) -> None:
        """Log in and prove root through sudo, before anything else (the keytab route waits
        for this to answer a wrong password at once with 409, recheck finding 3); the
        session stays open for the action."""
        self._connect()
        try:
            status, out = self.remote.run("true", timeout=30.0)
        except Exception as exc:  # noqa: BLE001 - a dropped session and the like: named
            raise DcError("dc", f"Schulserver: {type(exc).__name__}: {exc}") from None
        if status != 0:
            raise DcError(
                "dc_auth",
                "Anmeldung am Schulserver gelungen, aber sudo verweigert (sudo-Passwort falsch "
                "oder der Benutzer darf kein sudo)",
            )

    def _connect(self) -> None:
        if self.client is None:
            login = self.login
            try:
                self.client = self.connect_fn(
                    login.host, login.user, login.password, login.keytype, login.key
                )
            except Exception as exc:  # noqa: BLE001 - paramiko raises many types; name it
                raise DcError(
                    "dc_auth", f"SSH-Anmeldung am Schulserver: {type(exc).__name__}: {exc}"
                ) from None
            self.remote = sshsetup.Remote(self.client, login.user, login.sudo_password)

    def agent(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run ``action`` as root on the DC; its JSON answer."""
        self._connect()
        try:
            return _agent(self.remote, action, args, self.made)
        except sshsetup.StepFailed as exc:
            raise DcError("dc", f"Schulserver: {exc.detail}") from None
        except DcError:
            raise
        except Exception as exc:  # noqa: BLE001 - a dropped session and the like: named
            raise DcError("dc", f"Schulserver: {type(exc).__name__}: {exc}") from None

    def close(self) -> None:
        if self.client is None:
            return
        try:
            for tmp in self.made:
                self.remote.run(f"rm -rf {shlex.quote(tmp)}", root=False, timeout=30.0)
            self.remote.run("sudo -K", root=False, timeout=30.0)
        except Exception:  # noqa: BLE001 - best effort
            pass
        self.client.close()
        self.client = None


def run_agent(
    login: DcLogin,
    action: str,
    args: dict[str, Any],
    connect_fn: Connector = sshsetup.connect,
) -> dict[str, Any]:
    """One action in a session of its own (precheck, disabling an account)."""
    session = DcSession(login, connect_fn)
    try:
        return session.agent(action, args)
    finally:
        session.close()


def _agent(remote: Any, action: str, args: dict[str, Any], made: list[str]) -> dict[str, Any]:
    if made:
        tmp = made[0]
    else:
        tmp = remote.must("dc", "mktemp -d /tmp/lmn-squid-dc.XXXXXXXX", root=False).strip()
        if not re.match(r"^/tmp/lmn-squid-dc\.[A-Za-z0-9]{8}$", tmp):
            raise DcError("dc", f"unerwartetes Temp-Verzeichnis {tmp!r}")
        made.append(tmp)
        remote.must("dc", f"mkdir -p {shlex.quote(tmp)}/lmn_squid && : > "
                    f"{shlex.quote(tmp)}/lmn_squid/__init__.py", root=False)  # fmt: skip
        for local, name in _bundle():
            remote.put(str(local), f"{tmp}/{name}")
    encoded = base64.b64encode(json.dumps(args).encode("utf-8")).decode("ascii")
    # a root-only copy: the SSH user cannot swap a file between the copy and the start
    script = (
        f"d={REMOTE_DIR}; rm -rf $d; install -d -m 0700 -o root -g root $d; "
        f"cp -R {shlex.quote(tmp)}/. $d/; chown -R root:root $d; chmod -R go-rwx $d; "
        f"rc=0; cd / && python3 -I $d/dc_agent.py {shlex.quote(action)} "
        f"{shlex.quote(encoded)} || rc=$?; rm -rf $d; exit $rc"
    )
    try:
        status, out = remote.run(script, timeout=AGENT_TIMEOUT)
    except sshsetup.StepFailed as exc:
        raise DcError("dc", f"Schulserver: {exc.detail}") from None
    lines = [line for line in out.splitlines() if line.startswith(MARK)]
    if not lines:
        tail = out.strip()[-600:]
        if status != 0 and ("incorrect password" in tail or "Sorry, try again" in tail):
            raise DcError("dc_auth", "sudo-Passwort am Schulserver falsch")
        raise DcError("dc", f"Schulserver: keine Antwort (Exit {status}) {tail}")
    answer: dict[str, Any] = json.loads(lines[-1][len(MARK) :])
    return answer


def result_of(data: dict[str, Any]) -> precheck.Result:
    """A precheck.Result from the agent's ``as_dict``."""
    res = precheck.Result(facts=dict(data.get("facts") or {}))
    for c in data.get("checks") or []:
        res.add(str(c.get("id")), str(c.get("status")), str(c.get("message")))
    return res


def keytab_maker(session: DcSession) -> sshsetup.KeytabMaker:
    """The keytab made on the DC (the same steps as ``sshsetup.local_keytab`` there)."""

    def make(fqdn: str, account: str, drop_old: bool) -> tuple[bytes, str, str, bool]:
        try:
            answer = session.agent(
                "keytab", {"fqdn": fqdn, "account": account, "drop_old": drop_old}
            )
        except DcError as exc:
            raise keytab_mod.KeytabError(exc.message) from None
        if answer.get("error"):
            raise keytab_mod.KeytabError(str(answer["error"]))
        data = base64.b64decode(str(answer["keytab"]))
        return (
            data,
            str(answer["state"]),
            str(answer["rotate"]),
            bool(answer["was_disabled"]),
        )

    return make


def keytab_check(session: DcSession) -> Callable[..., Any]:
    """precheck.keytab_target, run on the DC (its DNS, its sam.ldb)."""

    def check(fqdn: str, conn_host: str, conn_fqdn: str, account: str) -> precheck.Result:
        try:
            answer = session.agent(
                "keytab_target", {"fqdn": fqdn, "conn_host": conn_host, "conn_fqdn": conn_fqdn}
            )
        except DcError as exc:
            res = precheck.Result()
            res.add("dc", "error", exc.message)
            return res
        if answer.get("error"):
            res = precheck.Result()
            res.add("dc", "error", str(answer["error"]))
            return res
        return result_of(answer.get("precheck") or {})

    return check

# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""A raw bridge client for webui_ajenti_it.sh, run under another UID (runuser).

usage: peer.py <identity to claim, or ""> <method> <path> [json body]
prints: <status> <error code or "-"> <number of users in the answer or "-">"""

import json
import socket
import sys

identity, method, path = sys.argv[1:4]
body = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
s = socket.socket(socket.AF_UNIX)
s.connect("/run/linuxmuster-squid-webui/activity.sock")
s.sendall(
    json.dumps(
        {
            "v": 1,
            "identity": identity,
            "method": method,
            "path": path,
            "query": {},
            "body": body,
        }
    ).encode()
)
s.shutdown(socket.SHUT_WR)
raw = b""
while chunk := s.recv(65536):
    raw += chunk
answer = json.loads(raw)
data = answer["data"]
users = data.get("users") if isinstance(data, dict) else None
print(
    answer["status"],
    data.get("error", "-") if isinstance(data, dict) else "-",
    len(users) if isinstance(users, list) else "-",
)

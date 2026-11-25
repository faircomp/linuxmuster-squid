#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The activity collector under the memory limit of its unit (cold check 2026-11-25, M1): one spool
# file of ${1:-200} MiB is collected by systemd-run with MemoryMax and no swap, exactly the
# limit of linuxmuster-squid-activity.service; it must finish (no OOM kill) and count every line.
# Prints the peak RSS and systemd's memory peak. Needs a systemd user manager with the memory
# controller (systemd-run --user). Exit code: 0 ok, 1 failed, 3 cannot run here.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIB="${1:-200}"
PY="${LMNSQUID_PYTHON:-$ROOT/.venv/bin/python}"
LIMIT=$(sed -n 's/^MemoryMax=//p' "$ROOT/packaging/systemd/linuxmuster-squid-activity.service")
systemd-run --user --quiet --wait --pipe -p MemoryMax=16M true 2>/dev/null \
    || { echo "SKIP: no systemd user manager with the memory controller"; exit 3; }
# on disk, like /var/lib on the proxy host: files on a tmpfs (/tmp here) are charged to the
# unit's memory and cannot be reclaimed without swap
WORK="$(mktemp -d /var/tmp/lmnsquid-activity-memory.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
cd "$ROOT/controlplane/tests"
expected=$(PYTHONPATH="$ROOT/controlplane:$PWD" "$PY" -c "
import sys
from pathlib import Path
from test_activity import Env, T0
from test_activity_stream import _big_file
e = Env(Path('$WORK'))
print(_big_file(e.spool / f'act-{T0:010d}-big00000-000001.log', $MIB), e.data, e.spool_root, T0 + 7 * 3600)")
read -r lines data spool now <<<"$expected"
echo "spool file: $MIB MiB, $lines lines; unit limit MemoryMax=$LIMIT, no swap"
start=$(date +%s)
out=$(systemd-run --user --wait --pipe -p MemoryMax="$LIMIT" -p MemorySwapMax=0 \
    -E PYTHONPATH="$ROOT/controlplane:$PWD" --working-directory="$PWD" \
    "$PY" -c "$(PYTHONPATH="$ROOT/controlplane:$PWD" "$PY" -c 'from test_activity_stream import RUNNER; print(RUNNER)')" \
    "$data" "$spool" "$now" 2>&1) && rc=0 || rc=$?
echo "$out" | sed 's/^/    /'
read -r got used peak < <(echo "$out" | grep -E '^[0-9]+ [0-9]+ [0-9]+$' | tail -1) || true
echo "collect: $(( $(date +%s) - start )) s"
if [ "$rc" = 0 ] && [ "${got:-}" = "$lines" ] && [ "${used:-}" = "$lines" ]; then
    echo "  [PASS] $MIB MiB collected under MemoryMax=$LIMIT: $lines lines, peak RSS ${peak} MiB"
    exit 0
fi
echo "  [FAIL] collector under MemoryMax=$LIMIT: rc=$rc, lines ${got:-?}/${used:-?} of $lines"
exit 1

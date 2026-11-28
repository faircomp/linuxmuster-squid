#!/usr/bin/env bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The edulution plugin's pages (edulution/frontend, ADR-015 addendum) in the same pinned Node
# image as edulution/Dockerfile's first stage: npm ci from package-lock.json without install
# scripts, the type check, and two builds in two fresh copies of the sources; every output file
# must be byte-identical (reproducible build). Also checks that the output holds no inline
# script or style element and no external URL (pages, CSS, and the JS bundles against an
# allowlist). Needs Docker. Exit code = failed checks.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMG=$(sed -n 's/^FROM \(node:[^ ]*\) AS frontend$/\1/p' "$ROOT/edulution/Dockerfile")
[ -n "$IMG" ] || { echo "no frontend stage in edulution/Dockerfile" >&2; exit 2; }
WORK="$(mktemp -d)"
trap 'docker run --rm -v "$WORK:/w" "$IMG" rm -rf /w/a /w/b >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT
FAILS=0
for run in a b; do
    mkdir -p "$WORK/$run"
    tar -C "$ROOT/edulution/frontend" --exclude=./node_modules --exclude=./dist -c . | tar -C "$WORK/$run" -x
    docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e npm_config_update_notifier=false \
        -e npm_config_fund=false -e npm_config_audit=false -v "$WORK/$run:/src" -w /src "$IMG" \
        sh -c 'npm ci --ignore-scripts --include=dev --silent && npm run check --silent && npm run build --silent' \
        > "$WORK/$run.log" 2>&1 || { echo "FAIL build $run:"; tail -20 "$WORK/$run.log"; exit 1; }
    (cd "$WORK/$run/dist" && find . -type f -print0 | sort -z | xargs -0 sha256sum) > "$WORK/$run.sums"
done
if diff -u "$WORK/a.sums" "$WORK/b.sums"; then
    echo "ok   two builds identical ($(wc -l < "$WORK/a.sums") files, $(sha256sum "$WORK/a.sums" | cut -c1-16))"
else
    echo "FAIL the two builds differ (above)"; FAILS=$((FAILS + 1))
fi
DIST="$WORK/a/dist"
if grep -lE '<script>|<script [^>]*>[^<]' "$DIST"/*.html; then
    echo "FAIL inline script in a page"; FAILS=$((FAILS + 1))
else
    echo "ok   no inline script in the pages"
fi
if grep -l '<style' "$DIST"/*.html; then
    echo "FAIL inline style element in a page"; FAILS=$((FAILS + 1))
else
    echo "ok   no inline style element in the pages"
fi
# URLs a browser would load: in src/href attributes of the pages and in CSS url(...)
if grep -hoE '(src|href)="https?://[^"]+"' "$DIST"/*.html | grep -v 'www.w3.org'; then
    echo "FAIL external resource in a page"; FAILS=$((FAILS + 1))
elif grep -hoE 'url\(["'"'"']?https?://[^)]+\)' "$DIST"/assets/*.css; then
    echo "FAIL external resource in the CSS"; FAILS=$((FAILS + 1))
else
    echo "ok   no external resource in pages or CSS"
fi
# Every URL string in the JS bundles (cold check ui-kit m5). Allowed, each for a stated reason:
#   http://www.w3.org/...                 XML namespace names (SVG, XLink, MathML), never fetched
#   https://react.dev/errors/             React's error-decoder text in thrown messages, not fetched
#   https://github.com/faircomp/linuxmuster-squid   the source offer link (a navigation, AGPL 13)
#   https://10.0.0.5:8443                 placeholder text of the connection form
ALLOWED_URL='^(http://www\.w3\.org/(2000/svg|1999/xlink|XML/1998/namespace|1998/Math/MathML)|https://react\.dev/errors/|https://github\.com/faircomp/linuxmuster-squid|https://10\.0\.0\.5:8443)$'
UNKNOWN=$(grep -ohE 'https?://[A-Za-z0-9._~:/?#@!$&*+,;=%-]+' "$DIST"/assets/*.js | sort -u | grep -vE "$ALLOWED_URL" || true)
if [ -n "$UNKNOWN" ]; then
    echo "FAIL URL(s) in the JS bundles outside the allowlist:"; printf '  %s\n' $UNKNOWN
    FAILS=$((FAILS + 1))
else
    echo "ok   the JS bundles name no URL outside the allowlist"
fi
for f in THIRD-PARTY-LICENSES.txt build-info.json; do
    [ -s "$DIST/$f" ] && echo "ok   $f" || { echo "FAIL $f missing"; FAILS=$((FAILS + 1)); }
done
grep -q '@edulution-io/ui-kit 2.3.117 — AGPL-3.0-or-later' "$DIST/THIRD-PARTY-LICENSES.txt" \
    && echo "ok   the ui-kit's AGPL licence is in THIRD-PARTY-LICENSES.txt" \
    || { echo "FAIL ui-kit licence missing"; FAILS=$((FAILS + 1)); }
echo "edulution_frontend: $FAILS failed check(s)"
exit "$FAILS"

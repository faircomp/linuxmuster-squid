#!/bin/bash
# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Build the edulution plugin image locally (like the squid image: nothing is built on the
# edulution host). <deb dir> holds the linuxmuster-squid_<version>_amd64.deb of the same
# `make deb` run (the setup assistant installs it on a new proxy VM, as the WebUI plugin's).
#   edulution/build-image.sh <deb dir> [tag]      (default tag: linuxmuster-squid-edulution:<version>)
#   docker save <tag> | gzip > linuxmuster-squid-edulution-image.tar.gz   (for the lab)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
debdir=${1:?usage: build-image.sh <dir with linuxmuster-squid_<version>_amd64.deb> [tag]}
version=$(dpkg-parsechangelog -S Version 2>/dev/null || sed -n '1s/.*(\([^)]*\)).*/\1/p' debian/changelog)
tag=${2:-linuxmuster-squid-edulution:$version}
deb="$debdir/linuxmuster-squid_${version}_amd64.deb"
[ -f "$deb" ] || { echo "missing $deb (run make deb first)" >&2; exit 1; }
rm -rf edulution/build/packages
mkdir -p edulution/build/packages
cp "$deb" edulution/build/packages/
(cd edulution/build/packages && sha256sum "$(basename "$deb")" > "$(basename "$deb").sha256")
docker build -f edulution/Dockerfile -t "$tag" .
echo "built $tag"

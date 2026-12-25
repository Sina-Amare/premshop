#!/usr/bin/env bash
# Packs an image into one archive with the others that deploy/compose.yaml names: what
# `scripts/deploy.py deploy --load` takes on a server that reaches no registry.
#
#   bash deploy/pack.sh premshop:<commit> <archive>.tar.gz
set -euo pipefail

image=$1
archive=$2
here=$(cd "$(dirname "$0")" && pwd)
mapfile -t others < <(sed -n 's/^ *image: //p' "$here/compose.yaml" | grep -v PREMSHOP_IMAGE | sort -u)
for other in "${others[@]}"; do
    docker image inspect "$other" >/dev/null 2>&1 || docker pull --quiet "$other"
done
docker save "$image" "${others[@]}" | gzip >"$archive"
echo "pack: $archive holds $image ${others[*]}"

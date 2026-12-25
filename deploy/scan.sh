#!/usr/bin/env bash
# Asks which known holes with a fix the images of an archive from deploy/pack.sh carry, and
# fails when one is serious. What was looked at and accepted for a while is in
# deploy/accepted-holes.yaml, each with its reason and its last day.
#
# The images are built again with their fixes, so the archive of the next commit on main holds
# today's. A deploy takes the site and nginx from it; "Changing db or redis" in
# docs/runbooks/deploy.md is how the other two follow.
#
#   bash deploy/scan.sh <archive>.tar.gz
set -euo pipefail

archive=$1
here=$(cd "$(dirname "$0")" && pwd)
# Trivy 0.77.0. By digest: a tag can be moved to other contents.
trivy=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$here/accepted-holes.yaml" "$work/"

images=$(docker load --input "$archive" | sed -n 's/^Loaded image: //p')
[ -n "$images" ] || { echo "scan: $archive holds no image" >&2; exit 1; }
failed=
for image in $images; do
    echo "scan: $image"
    docker save --output "$work/image.tar" "$image"
    # The scanner gets this directory alone: no token, and no way to Docker. gosu only changes
    # the user before Postgres starts and reads nothing from outside, and each hole found in Go
    # would name it.
    docker run --rm --volume "$work:/work:ro" --volume premshop-trivy:/root/.cache/trivy \
        "$trivy" image --input /work/image.tar --scanners vuln --ignore-unfixed \
        --severity HIGH,CRITICAL --ignorefile /work/accepted-holes.yaml \
        --skip-files usr/local/bin/gosu --quiet --exit-code 1 || failed="$failed $image"
done
[ -z "$failed" ] || { echo "scan: see the tables above for$failed" >&2; exit 1; }
echo "scan: no serious hole with a fix"

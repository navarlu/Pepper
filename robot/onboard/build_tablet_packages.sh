#!/usr/bin/env bash
# Build the two NAOqi PackageManager packages from the current source trees.
set -euo pipefail

if [[ $# != 1 ]]; then
    echo "Usage: $0 OUTPUT_DIRECTORY" >&2
    exit 2
fi
onboard=$(cd -- "$(dirname -- "$0")" && pwd)
mkdir -p -- "$1"
output=$(cd -- "$1" && pwd)
case "$output/" in
    "$onboard/ctu_demo_pkg/"*|"$onboard/fel_receptionist_pkg/"*)
        echo "Choose an output directory outside the package sources." >&2
        exit 2
        ;;
esac
stage=$(mktemp -d "$output/.tablet-build.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT

build() {
    local source=$1 package=$2
    (cd -- "$onboard/$source" && zip -qr "$stage/$package" . -x '*/__pycache__/*' '*.pyc')
    unzip -tq "$stage/$package"
}
build ctu_demo_pkg demo_czc-10cb16.pkg
build fel_receptionist_pkg fel-receptionist.pkg
mv -- "$stage/"*.pkg "$output/"

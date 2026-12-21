#!/bin/bash
# Unpacks the build directory that the job before packed with export-tree.sh, and checks that the
# files kept their mtimes to the nanosecond: siso builds every output again whose mtime differs
# from its state (export-tree.sh), which would cost this job its 5 hours.
#
#   import-tree.sh ARCHIVE
#
# ARCHIVE: the tree's archive, which the caller checked against the digest the job before
# reported. It is deleted once unpacked. Only build/ comes out of it: nothing in it may land on the
# scripts that the steps after this one run. Written for the bash 3.2 that macOS ships.
set -euxo pipefail

_base_dir="$(cd "$(dirname "$0")/../.." && pwd)"
_archive="${1:?usage: import-tree.sh ARCHIVE}"
_marker="${_base_dir}/build/.mtime-marker"

if [ -e "${_base_dir}/build" ] || [ -L "${_base_dir}/build" ]; then
    echo "::error::${_base_dir}/build is there already"
    exit 1
fi
zstd -d -c "${_archive}" | tar -xf - -C "${_base_dir}" --no-same-owner build
rm -f "${_archive}"

if [ ! -f "$_marker.mtime" ] || [ -L "$_marker" ]; then
    echo "::error::the build tree has no mtime marker"
    exit 1
fi
want="$(cat "$_marker.mtime")"
have="$(python3 -c 'import os, sys; print(os.stat(sys.argv[1], follow_symlinks=False).st_mtime_ns)' \
    "$_marker")"
if [ "$want" != "$have" ]; then
    echo "::error::the build tree lost its mtimes on the way (the marker had mtime ${want} when" \
        "packed, ${have} when unpacked); siso would rebuild everything"
    exit 1
fi
echo "mtimes kept to the nanosecond (marker: ${have})"

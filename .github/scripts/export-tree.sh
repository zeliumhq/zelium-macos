#!/bin/bash
# Packs the build directory for the next job.
#
#   export-tree.sh ARCHIVE
#
# writes ARCHIVE (build-cache-$ARCH.tar.zst, in the directory the build action hashes and
# uploads).
#
# siso keeps the build's state in out/Default/.siso_fs_state, with every file's mtime in
# nanoseconds, and forgets an output (so it builds it again) whose mtime on disk no longer
# matches. The POSIX (pax) format of macOS' tar (libarchive) keeps nanoseconds; macOS' own
# metadata (AppleDouble files, extended attributes, ACLs, file flags) stays out. The marker's
# mtime, written down next to it in nanoseconds, lets import-tree.sh check that the next job
# unpacked the tree with the same mtimes.
#
# A completed release build whose link no later job compares (RELEASE_BUILD=true, RELINK not true,
# BUILD_STATUS=completed) hands on only what the package job reads: the app bundle, the release
# info, the icon record and args.gn. Written for the bash 3.2 that macOS ships.
set -euxo pipefail

_base_dir="$(cd "$(dirname "$0")/../.." && pwd)"
_archive="${1:?usage: export-tree.sh ARCHIVE}"
_marker="build/.mtime-marker"

cd "$_base_dir"

[ -d build ] && [ ! -L build ] || exit 1

mkdir -p "$(dirname "$_archive")"
rm -rf build/download_cache

# The build wrote build/: a marker it left as a link must not lead these writes out.
rm -f "$_marker" "$_marker.mtime"
: > "$_marker"
python3 -c 'import os, sys; print(os.stat(sys.argv[1], follow_symlinks=False).st_mtime_ns)' \
    "$_marker" > "$_marker.mtime"

paths=(build)
if [ "${RELEASE_BUILD:-}" = true ] && [ "${RELINK:-}" != true ] \
        && [ "${BUILD_STATUS:-}" = completed ]; then
    out=build/src/out/Default
    name="$(sed -n 's/^PRODUCT_FULLNAME=//p' build/src/chrome/app/theme/chromium/BRANDING \
        2>/dev/null | head -n 1)"
    if ! [[ "$name" =~ ^[A-Za-z][A-Za-z0-9]*$ ]]; then
        echo "::error::the tree's BRANDING names no app"
        exit 1
    fi
    for parent in build/src build/src/out "$out" "$out/${name}.app"; do
        if [ ! -d "$parent" ] || [ -L "$parent" ]; then
            echo "::error::unexpected release directory: $parent"
            exit 1
        fi
    done
    for file in build/release.env build/mac-icons.txt "$out/args.gn"; do
        if [ ! -f "$file" ] || [ -L "$file" ]; then
            echo "::error::unexpected release input: $file"
            exit 1
        fi
    done
    paths=("$_marker" "$_marker.mtime" build/release.env build/mac-icons.txt "$out/args.gn"
           "$out/${name}.app")
    echo "Packing only the release inputs"
fi

df -h .
COPYFILE_DISABLE=1 tar --format=pax --no-mac-metadata --no-xattrs --no-acls --no-fflags \
    -cf - "${paths[@]}" | zstd -f -T0 -3 -o "${_archive}"
ls -l "${_archive}"
df -h .

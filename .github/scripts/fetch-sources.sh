#!/bin/bash
# The sources of a build: zelium (with its helium-linux, whose helium-chromium Helium's
# translations come from) and helium-macos (with its helium-chromium) at the commits this
# repository pins, or zelium at ZELIUM_REF.
#
#   fetch-sources.sh [ZELIUM_REF]
#
# ZELIUM_REF: a branch, tag or full commit of zeliumhq/zelium to build instead of the pinned one.
# zelium's patches are written against the helium-chromium of its helium-linux, so helium-macos
# has to pin the same commit: a zelium that is on another Helium fails here, before anything is
# built. Reads public repositories only and needs no token. Written for the bash 3.2 that macOS
# ships.
set -euo pipefail

cd "$(dirname "$0")/../.."
export GIT_TERMINAL_PROMPT=0

# COMMAND, tried again when it fails: 4 times at most, 30 s, 60 s, 90 s apart (zelium's `retry`).
retry() {
    bash scripts/zelium-ci.sh retry --attempts 4 --linear --delay 30 -- "$@"
}

ref="${1:-}"
name='^[A-Za-z0-9][A-Za-z0-9._/-]*$'

retry git submodule update --init --recursive --force --depth 1

if [ -n "$ref" ]; then
    # A branch, a tag or a full commit: nothing git could take for an option or a range.
    if ! [[ "$ref" =~ $name ]] || [[ "$ref" == *..* || "$ref" == *//* || "$ref" == */ \
            || "$ref" == *.lock ]]; then
        echo "::error::not a branch, tag or commit of zelium: ${ref}"
        exit 1
    fi
    retry git -C zelium fetch --no-tags --depth 1 origin -- "$ref"
    git -C zelium -c advice.detachedHead=false checkout --quiet --force --detach FETCH_HEAD
    retry git -C zelium submodule update --init --recursive --force --depth 1
    echo "zelium at ${ref} ($(git -C zelium rev-parse HEAD)), not the pinned" \
        "$(git rev-parse HEAD:zelium)"
fi

mac="$(git -C helium-macos rev-parse HEAD:helium-chromium)"
linux="$(git -C zelium/helium-linux rev-parse HEAD:helium-chromium)"
if [ "$mac" != "$linux" ]; then
    echo "::error::helium-macos is on helium-chromium ${mac}, zelium's patches are written for" \
        "${linux} (its helium-linux): move this repository's helium-macos to the release that is" \
        "on ${linux}"
    exit 1
fi

echo "zelium:          $(git -C zelium rev-parse HEAD)"
echo "helium-macos:    $(git -C helium-macos rev-parse HEAD) ($(git -C helium-macos describe --tags --always 2>/dev/null || true))"
echo "helium-chromium: ${mac}"

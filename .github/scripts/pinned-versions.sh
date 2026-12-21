#!/bin/bash
# The versions of the Helium this repository pins, for the jobs that check a disk image without
# the sources (the smoke test, the release): helium-macos at HEAD's gitlink (checked out shallow,
# without its helium-chromium) and the four files helium_version.py reads, those of
# imputnet/helium at helium-macos' gitlink fetched as data. Prints
#
#   HELIUM_VERSION=<major>.<chromium major - 136>.<revision>.<helium-macos revision>
#   CHROMIUM_VERSION=<chromium_version.txt>
#   HELIUM_MACOS_COMMIT=<sha>
#   HELIUM_CHROMIUM_COMMIT=<sha>
#
# as Helium's utils/helium_version.py --print makes the first. Needs no token. Written for the
# bash 3.2 that macOS ships.
set -euo pipefail

cd "$(dirname "$0")/../.."
export GIT_TERMINAL_PROMPT=0

macos="$(git rev-parse --verify HEAD:helium-macos)"
if [ "$(git -C helium-macos rev-parse HEAD 2>/dev/null || true)" != "$macos" ]; then
    bash scripts/zelium-ci.sh retry --attempts 4 --linear --delay 30 -- \
        git submodule update --init --force --depth 1 helium-macos >&2
fi
chromium="$(git -C helium-macos rev-parse --verify HEAD:helium-chromium)"
if ! [[ "$macos" =~ ^[0-9a-f]{40}$ && "$chromium" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error::no helium-macos or helium-chromium commit pinned" >&2
    exit 1
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
for file in version.txt chromium_version.txt revision.txt; do
    curl --fail --silent --show-error --location --retry 5 --retry-all-errors --retry-delay 10 \
        --max-filesize 4096 -o "${tmp}/${file}" \
        "https://raw.githubusercontent.com/imputnet/helium/${chromium}/${file}"
done

# helium_version.py's get_version_part: the first line's number before any dot.
part() {
    local value
    value="$(head -n 1 "$1" | cut -d. -f1 | tr -d '[:space:]')"
    if ! [[ "$value" =~ ^[0-9]{1,6}$ ]]; then
        echo "::error::$(basename "$1") starts with no number" >&2
        return 1
    fi
    echo $((10#$value))
}

chromium_version="$(head -n 1 "${tmp}/chromium_version.txt" | tr -d '[:space:]')"
if ! [[ "$chromium_version" =~ ^[0-9]{1,4}(\.[0-9]{1,6}){3}$ ]]; then
    echo "::error::chromium_version.txt holds no Chromium version" >&2
    exit 1
fi
major="$(part "${tmp}/version.txt")"
minor="$(part "${tmp}/chromium_version.txt")"
minor=$((minor - 136))
patch="$(part "${tmp}/revision.txt")"
platform="$(part helium-macos/revision.txt)"

echo "HELIUM_VERSION=${major}.${minor}.${patch}.${platform}"
echo "CHROMIUM_VERSION=${chromium_version}"
echo "HELIUM_MACOS_COMMIT=${macos}"
echo "HELIUM_CHROMIUM_COMMIT=${chromium}"

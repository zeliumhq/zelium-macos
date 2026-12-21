#!/bin/bash
# The sources of a cache warm-up (.github/workflows/warm-helium-cache.yml): the zelium commit this
# repository pins, which is what the builds of main compile and write to the cache, with
# helium-macos (and the helium-chromium in it) at a helium-macos release instead of the commit
# this repository pins.
#
#   warm-sources.sh TAG COMMIT
#
# TAG is the release's tag of imputnet/helium-macos and COMMIT the commit the warm-up's check job
# resolved it to: the clone has to end up there, so a tag that moved in between fails. zelium's
# apply_i18n.py reads Helium's translations from zelium/helium-linux/helium-chromium, which the
# zelium that is ported to this Helium will pin: here a link to the release's helium-chromium.
# Reads public repositories only and needs no token. Written for the bash 3.2 that macOS ships.
set -euo pipefail

cd "$(dirname "$0")/../.."
export GIT_TERMINAL_PROMPT=0

# COMMAND, tried again when it fails: 4 times at most, 30 s, 60 s, 90 s apart (zelium's `retry`).
retry() {
    bash scripts/zelium-ci.sh retry --attempts 4 --linear --delay 30 -- "$@"
}

tag="${1:?usage: warm-sources.sh TAG COMMIT}"
commit="${2:?usage: warm-sources.sh TAG COMMIT}"

if ! [[ "$tag" =~ ^[0-9]{1,4}(\.[0-9]{1,4}){3}$ ]]; then
    echo "::error::'${tag}' is not a helium-macos release tag"
    exit 1
fi
if ! [[ "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error::'${commit}' is not a commit"
    exit 1
fi

# zelium itself, at the pinned commit, without its submodules.
retry git submodule update --init --force --depth 1 zelium

# helium-macos at the release, in place of the submodule this repository pins.
# shellcheck disable=SC2016  # expanded by the inner bash, on each attempt
retry bash -c 'rm -rf "$2" && exec git clone --quiet --depth 1 --branch "$1" \
    https://github.com/imputnet/helium-macos.git "$2"' _ "$tag" helium-macos
have="$(git -C helium-macos rev-parse HEAD)"
if [ "$have" != "$commit" ]; then
    echo "::error::helium-macos' tag ${tag} is at ${have} now, not at ${commit} as when the" \
        "warm-up started"
    exit 1
fi
retry git -C helium-macos submodule update --init --recursive --force --depth 1

rm -rf zelium/helium-linux/helium-chromium
mkdir -p zelium/helium-linux
ln -s ../../helium-macos/helium-chromium zelium/helium-linux/helium-chromium

echo "pinned zelium:   $(git rev-parse HEAD:zelium)"
echo "helium-macos:    ${tag} (${have})"
git -C helium-macos submodule status --recursive

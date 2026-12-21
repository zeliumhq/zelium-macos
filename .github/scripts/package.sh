#!/bin/bash
# The disk image of a completed build: build/src/out/Default/Zelium.app, checked, signed ad hoc
# and put on an image with a link to /Applications.
#
#   package.sh OUT_DIR
#
# writes OUT_DIR/zelium_<tag>_<arch>-macos.dmg, the tag being zelium's `release tag --platform
# macos` of the tree's Helium version and zelium commit (build/release.env, read as data with
# scripts/release-env.sh), and prints `tag=<tag>` last. Before signing: the app is Zelium's and
# of ARCH, without Sparkle (enable_sparkle=false: Helium's updates are off), its links stay inside
# it (scripts/mac_app.py), and its Assets.car and app.icns are the ones the build compiled from
# zelium's icon, never Helium's (scripts/mac_icons.py check-app, against helium-macos'
# resources/assets, which the job checks out for that). The signature is ad hoc (codesign --sign
# -: no identity, no key), so that macOS runs the app; nothing is notarized. Written for the bash
# 3.2 that macOS ships.
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
out_dir="${1:?usage: package.sh OUT_DIR}"
# shellcheck source=scripts/release-env.sh
. "${root}/scripts/release-env.sh"

zelium_ci() {
    bash "${root}/scripts/zelium-ci.sh" "$@"
}

cd "$root"
case "${ARCH:-}" in
    arm64|x64) ;;
    *) echo "::error::ARCH is '${ARCH:-}', not arm64 or x64"; exit 1 ;;
esac

read_release_env build/release.env
if [ "$TARGET_CPU" != "$ARCH" ]; then
    echo "::error::the tree was built for ${TARGET_CPU}, not ${ARCH}"
    exit 1
fi
tag="$(zelium_ci release tag --platform macos --version "$HELIUM_VERSION" \
    --zelium-sha "$ZELIUM_COMMIT")"
dmg_name="zelium_${tag}_${ARCH}-macos.dmg"
app=build/src/out/Default/Zelium.app

python3 scripts/mac_app.py check --app "$app" --arch "$ARCH" \
    --helium-version "$HELIUM_VERSION" --chromium-version "$CHROMIUM_VERSION"
python3 scripts/mac_icons.py check-app --app "$app" --record build/mac-icons.txt \
    --helium-assets helium-macos/resources/assets

codesign --force --deep --sign - "$app"
codesign --verify --deep --strict --verbose=2 "$app"

stage="$(mktemp -d "${RUNNER_TEMP:-/tmp}/zelium-dmg.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
ditto "$app" "${stage}/Zelium.app"
ln -s /Applications "${stage}/Applications"
codesign --verify --deep --strict "${stage}/Zelium.app"

mkdir -p "$out_dir"
dmg="${out_dir}/${dmg_name}"
# hdiutil fails now and then on a busy runner ("Resource busy"); a minute later it goes through.
for attempt in 1 2 3; do
    rm -f "$dmg"
    if hdiutil create -volname Zelium -srcfolder "$stage" -fs HFS+ -format ULMO -ov "$dmg"; then
        break
    fi
    if [ "$attempt" -eq 3 ]; then
        echo "::error::hdiutil could not create ${dmg_name}"
        exit 1
    fi
    echo "::warning::hdiutil create failed (attempt ${attempt} of 3); trying again in a minute"
    sleep 60
done
hdiutil verify "$dmg"
ls -l "$dmg"
echo "tag=${tag}"

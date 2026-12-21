#!/usr/bin/env bash
# The GitHub-hosted macOS runner, made ready for a build job: Helium's Xcode, disk space, tools.
#
#   scripts/mac-env.sh xcode         selects the Xcode helium-macos builds with (BASE_XCODE_PATH
#                                    of its .github/scripts/github_prepare_xcode.sh, or
#                                    ZELIUM_XCODE_PATH when set) and fetches its Metal toolchain;
#                                    exports ZELIUM_XCODE
#   scripts/mac-env.sh disk          Spotlight off, the simulators deleted first (some 90 GiB in
#                                    15 s), then the other Xcodes below 120 GiB free and the
#                                    Android SDK below 180 GiB free
#   scripts/mac-env.sh tools [--patch]
#                                    zstd (the image's own on Intel: Homebrew builds formulae
#                                    there from source), greadlink; with --patch also GNU patch
#                                    (Homebrew's gpatch) before macOS' own on PATH and the Python
#                                    modules of Helium's tools, which only preparing a tree needs
#
# Each runs once per job, in this order. Written for the bash 3.2 that macOS ships.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
platform="${root}/helium-macos"
export GIT_TERMINAL_PROMPT=0

say() { printf '%s %s\n' "$(date -u '+%H:%M:%S')" "$*"; }
free_gib() { df -k /System/Volumes/Data | awk 'NR == 2 { printf "%d", $4 / 1048576 }'; }
retry() { bash "${root}/scripts/zelium-ci.sh" retry --attempts 4 --linear --delay 30 -- "$@"; }
export_env() {
    if [ -n "${GITHUB_ENV:-}" ]; then
        echo "$1" >> "$GITHUB_ENV"
    fi
}
add_path() {
    if [ -n "${GITHUB_PATH:-}" ]; then
        echo "$1" >> "$GITHUB_PATH"
    fi
}

xcode() {
    local script="${platform}/.github/scripts/github_prepare_xcode.sh" want real
    local re='^/Applications/Xcode[A-Za-z0-9._-]*\.app$'

    # ZELIUM_XCODE_PATH: the Xcode a tree was prepared with elsewhere (a cache warm-up's, of
    # another helium-macos than the pinned one). Else helium-macos alone, without its
    # helium-chromium: the pinned commit's script.
    if [ -n "${ZELIUM_XCODE_PATH:-}" ]; then
        want="$ZELIUM_XCODE_PATH"
    else
        if [ ! -f "$script" ]; then
            retry git -C "$root" submodule update --init --depth 1 helium-macos
        fi
        want="$(sed -n 's/^BASE_XCODE_PATH=//p' "$script" | tr -d "\"'" | head -n 1)"
    fi
    if ! [[ "$want" =~ $re ]]; then
        echo "::error::no Xcode in /Applications to select ('${want}')"
        return 1
    fi
    if [ ! -d "$want" ]; then
        echo "::error::${want}, the Xcode helium-macos builds with, is not on this runner image:"
        ls -d /Applications/Xcode*.app || true
        return 1
    fi
    real="$(/usr/bin/readlink -f "$want")"
    sudo xcode-select --switch "$real"
    export_env "ZELIUM_XCODE=${real}"
    xcodebuild -version
    retry xcodebuild -downloadComponent MetalToolchain
    xcrun --sdk macosx metal --version
    echo "SDK $(xcrun --sdk macosx --show-sdk-version) ($(xcrun --sdk macosx --show-sdk-build-version))"
}

disk() {
    local keep="${ZELIUM_XCODE:-}" before free app real t0
    local xcodes_below=120 android_below=180

    before="$(free_gib)"
    say "${before} GiB free"
    sudo mdutil -a -i off > /dev/null 2>&1 || true

    t0="$(date +%s)"
    xcrun simctl runtime delete all > /dev/null 2>&1 \
        || sudo xcrun simctl runtime delete all > /dev/null 2>&1 || true
    xcrun simctl delete all > /dev/null 2>&1 || true
    say "simulators deleted in $(($(date +%s) - t0)) s: $(free_gib) GiB free"

    free="$(free_gib)"
    if [ -z "$keep" ]; then
        say "no Xcode selected: keeping them all"
    elif [ "$free" -ge "$xcodes_below" ]; then
        say "${free} GiB free (>= ${xcodes_below} GiB): keeping the other Xcodes"
    else
        t0="$(date +%s)"
        for app in /Applications/Xcode*.app; do
            if [ -L "$app" ]; then
                real="$(/usr/bin/readlink -f "$app" || true)"
                if [ "$real" != "$keep" ]; then
                    sudo rm -f "$app"
                fi
            elif [ -d "$app" ] && [ "$app" != "$keep" ]; then
                sudo rm -rf "$app" &
            fi
        done
        wait
        say "other Xcodes deleted in $(($(date +%s) - t0)) s: $(free_gib) GiB free"
    fi

    free="$(free_gib)"
    if [ -z "${ANDROID_HOME:-}" ] || [ ! -d "${ANDROID_HOME:-}" ]; then
        say "no Android SDK"
    elif [ "$free" -ge "$android_below" ]; then
        say "${free} GiB free (>= ${android_below} GiB): keeping the Android SDK"
    else
        sudo rm -rf "$ANDROID_HOME"
        say "Android SDK deleted: $(free_gib) GiB free"
    fi
    say "$(free_gib) GiB free, ${before} GiB before"
    df -h /System/Volumes/Data
}

tools() {
    local patch=false bin="${RUNNER_TEMP:-${root}/build}/zelium-bin" gnubin zstd_bin

    if [ "${1:-}" = --patch ]; then
        patch=true
    fi
    mkdir -p "$bin"
    export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1 \
        HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ANALYTICS=1

    # Homebrew builds no bottles for Intel macOS any more (it says so on the macos-26-intel
    # runner): an install there builds the formula and whatever it pulls in from source (gpatch
    # alone: two and a half minutes). The Intel image has zstd; only arm64 may install it.
    zstd_bin="$(command -v zstd || true)"
    if [ -z "$zstd_bin" ]; then
        if [ "$(uname -m)" = x86_64 ]; then
            if [ -x /usr/local/bin/zstd ]; then
                zstd_bin=/usr/local/bin/zstd
            else
                echo "::error::no zstd on this Intel runner, and Homebrew would build it from source"
                return 1
            fi
        else
            brew install --overwrite zstd
            zstd_bin="$(command -v zstd)"
        fi
        ln -sf "$zstd_bin" "${bin}/zstd"
    fi
    "$zstd_bin" --version

    # helium-macos' scripts call greadlink -f; macOS' own readlink has -f.
    if ! command -v greadlink > /dev/null 2>&1; then
        ln -sf /usr/bin/readlink "${bin}/greadlink"
    fi
    add_path "$bin"

    if [ "$patch" != true ]; then
        return 0
    fi
    # GNU patch before macOS' own: Helium's and zelium's patches are applied with it.
    if ! command -v gpatch > /dev/null 2>&1; then
        brew install --overwrite gpatch
    fi
    gnubin="$(brew --prefix gpatch)/libexec/gnubin"
    if [ ! -x "${gnubin}/patch" ]; then
        echo "::error::no GNU patch in ${gnubin}"
        return 1
    fi
    "${gnubin}/patch" --version | head -n 1
    add_path "$gnubin"

    # Helium's generate_resources.py draws with Pillow; its download tools use requests.
    retry python3 -m pip install --disable-pip-version-check --only-binary :all: \
        pillow==12.0.0 requests==2.32.5
    python3 --version
}

case "${1:-}" in
    xcode) xcode ;;
    disk) disk ;;
    tools) shift; tools "$@" ;;
    *)
        sed -n 's/^#   //p' "$0" >&2
        exit 2
        ;;
esac

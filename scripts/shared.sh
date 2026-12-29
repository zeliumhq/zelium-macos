# shellcheck shell=bash
# Build functions of zelium's macOS build. Source it, don't run it. For the bash 3.2 that macOS
# ships as well as a later one: no associative arrays, mapfile or ${var,,}, and an array that may
# be empty is expanded as ${a[@]+"${a[@]}"}.
#
# Adapted from helium-macos' devutils/shared.sh and zelium-linux's scripts/shared.sh. A tree is
# prepared in this order:
#   1. Chromium's prepared archive, helium-macos' host tools and Sparkle, Helium's extra downloads
#   2. Helium: pruned binaries, its patch series and helium-macos', with their chromium/ files
#   3. zelium: its patches/series, strictly (patch --fuzz=0), and its chromium/ files
#   4. Helium's domain substitution, then the translations, Helium's and zelium's own (zelium's
#      scripts/apply_i18n.py)
#   5. Helium's version numbers in chrome/VERSION, Helium's resources and helium-macos'
#   6. zelium's logo over Helium's (zelium's scripts/apply_branding.py), and zelium's app icon
#      (Assets.car and app.icns, compiled by scripts/mac_icons.py) over the one of Helium's that
#      helium-macos puts in
#   7. Helium's PGO profile; GN args: Helium's flags.gn, helium-macos' flags.macos.gn, then
#      flags.zelium.gn and what the build sets (target_cpu, the profile, use_remoteexec)
#   8. siso's configuration for zelium's remote cache, and gn gen, whose args are checked
#
# zelium's patches are written against Chromium's text, so they go in before the domain
# substitution rewrites it. Helium's name substitution (utils/name_substitution.py) is left out on
# purpose: zelium's branding.patch renames the browser where grit writes its strings out (zelium's
# docs/product-name.md).

# Each step stamps the tree when it is done, so a failed step must not reach its stamp: the
# commands end in `|| return`, since `set -e` does not reach into a function that is called as
# part of a condition (`step || ...`, `if step`).

if [ -z "${BASH_VERSION:-}" ]; then
    echo "shared.sh needs bash" >&2
    # shellcheck disable=SC2317  # exit when it was run, not sourced
    return 1 2>/dev/null || exit 1
fi

__zelium_shared_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"

# A command of zelium's CI package (scripts/zelium-ci.sh): retry, gn-args, siso-flags, warm, ...
zelium_ci() {
    bash "${__zelium_shared_dir}/zelium-ci.sh" "$@"
}

# Its ci/ directory, for Python that imports zelium_ci.
zelium_ci_dir() {
    echo "${ZELIUM_CI:-$(cd "${__zelium_shared_dir}/.." >/dev/null 2>&1 && pwd)/zelium/ci}"
}

# COMMAND, tried until it succeeds, RETRY_TIMES times at most (default 4), 30 s, 60 s, 90 s...
# apart: for network operations, which fail now and then on a CI runner without anything being
# wrong. COMMAND finds the number of its attempt in RETRY_ATTEMPT.
retry_command() {
    zelium_ci retry --attempts "${RETRY_TIMES:-4}" --linear --delay 30 -- "$@"
}

# Helium's tools import their own modules; keep __pycache__ out of the submodules.
export PYTHONDONTWRITEBYTECODE=1

repo_root() {
    cd "${__zelium_shared_dir}/.." >/dev/null 2>&1 && pwd
}

setup_arch() {
    case "${ARCH:-arm64}" in
        arm64|aarch64) _build_arch=arm64; _pgo_id=macos-arm64 ;;
        x64|x86_64|amd64) _build_arch=x64; _pgo_id=macos-x86_64 ;;
        *) echo "unsupported ARCH: ${ARCH}" >&2; return 1 ;;
    esac
}

setup_paths() {
    _root_dir="$(repo_root)"
    _zelium_dir="${_root_dir}/zelium"
    _platform_dir="${_root_dir}/helium-macos"
    _main_repo="${_platform_dir}/helium-chromium"
    _build_dir="${_root_dir}/build"
    _dl_cache="${_build_dir}/download_cache"
    _src_dir="${_build_dir}/src"
    _out_dir="${_src_dir}/out/Default"
    _release_info="${_build_dir}/release.env"
    _icons_record="${_build_dir}/mac-icons.txt"
    _pgo_profile="chrome/build/pgo_profiles/helium.profdata"
    _gn="${_src_dir}/buildtools/mac/gn"
    _rewrapper_cfg="${_src_dir}/buildtools/reclient_cfgs/chromium-browser-clang/rewrapper_mac.cfg"
}

setup_environment() {
    setup_paths
    setup_arch
}

# An error or warning that GitHub Actions shows on the run's page (_runner_environment is set in
# CI), or a line on stderr elsewhere.
__annotate() {
    local level="$1"
    shift
    if [ -n "${_runner_environment:-}" ]; then
        echo "::${level}::$*"
    else
        echo "${level}: $*" >&2
    fi
}

# The submodules are only needed to prepare the tree, not to build or package it.
check_sources() {
    local path
    for path in "${_zelium_dir}/patches/series" \
                "${_zelium_dir}/scripts/sync_patches.py" \
                "${_zelium_dir}/scripts/check_patches.py" \
                "${_zelium_dir}/scripts/apply_i18n.py" \
                "${_zelium_dir}/scripts/apply_branding.py" \
                "${_zelium_dir}/helium-linux/helium-chromium/utils/patches.py" \
                "${_platform_dir}/downloads.ini" \
                "${_platform_dir}/flags.macos.gn" \
                "${_platform_dir}/resources/platform_resources.txt" \
                "${_main_repo}/utils/patches.py"; do
        if [ ! -e "$path" ]; then
            echo "missing $path; run: git submodule update --init --recursive" >&2
            return 1
        fi
    done
}

# The host's half of helium-macos' downloads: the toolchains of an arm64 or an Intel Mac, each
# able to build for both.
__host_downloads() {
    case "$(uname -m)" in
        arm64) echo "${_platform_dir}/downloads.arm64.ini" ;;
        x86_64) echo "${_platform_dir}/downloads.x64.ini" ;;
        *) echo "unsupported macOS host: $(uname -m)" >&2; return 1 ;;
    esac
}

# Helium's downloads.py retrieve, tried again when it fails (retry_command). It runs curl once per
# file and stops at the first network error, keeping the file's start as <file>.partial for the
# next run to resume (curl -C -). The tries after the first start from scratch, since a server
# that ignores ranges refuses every resume.
__retrieve() {
    # shellcheck disable=SC2016  # expanded by the inner bash, on each attempt
    retry_command bash -c '
        if [ "${RETRY_ATTEMPT:-1}" -gt 1 ]; then
            rm -f "$1"/*.partial
        fi
        exec python3 "$2/utils/downloads.py" retrieve --hide-progress-bar -c "$1" "${@:3}"
    ' _ "${_dl_cache}" "${_main_repo}" "$@"
}

# helium-macos' fetch_sources: Chromium's prepared archive, the host's tools and the macOS SDK's,
# Sparkle (which the build leaves out: enable_sparkle=false), then what Helium adds after
# Chromium. Never the Linux clang that helium-macos fetches for remote workers: nothing here runs
# remotely (write_siso_config).
fetch_sources() {
    local stamp="${_src_dir}/.downloaded.stamp" host

    if [ -f "${stamp}" ]; then
        echo "Sources already present, skipping download/unpack"
        return 0
    fi
    host="$(__host_downloads)" || return
    mkdir -p "${_dl_cache}" "${_src_dir}" || return

    __retrieve -i "${_main_repo}/downloads.ini" "$host" "${_platform_dir}/downloads.ini" || return
    python3 "${_main_repo}/utils/downloads.py" unpack \
        -i "${_main_repo}/downloads.ini" "$host" "${_platform_dir}/downloads.ini" \
        -c "${_dl_cache}" "${_src_dir}" || return

    __retrieve -i "${_main_repo}/deps.ini" || return
    python3 "${_main_repo}/utils/downloads.py" unpack \
        -i "${_main_repo}/deps.ini" -c "${_dl_cache}" "${_src_dir}" || return

    rm -rf "${_dl_cache}"
    touch "${stamp}"
}

helium_patches() {
    if [ ! -f "${_src_dir}/.helium-patched.stamp" ]; then
        python3 "${_main_repo}/utils/prune_binaries.py" --keep-build-dependencies \
            "${_src_dir}" "${_main_repo}/pruning.list" || return
        # Also copies Helium's chromium/ directories into the tree.
        python3 "${_main_repo}/utils/patches.py" apply "${_src_dir}" "${_main_repo}/patches" \
            "${_platform_dir}/patches" || return
        touch "${_src_dir}/.helium-patched.stamp"
    fi
}

zelium_patches() {
    if [ -f "${_src_dir}/.zelium-patched.stamp" ]; then
        return 0
    fi

    # Fails when zelium's patches drop a line of Helium's that patches/helium-removals doesn't
    # list. Helium's lines are helium-macos' helium-chromium, the commit zelium's helium-linux
    # pins (.github/scripts/fetch-sources.sh checks).
    python3 "${_zelium_dir}/scripts/check_patches.py" --helium "${_main_repo}" || return
    # Applies patches/series with patch --fuzz=0 and keeps a copy in .zelium-applied.
    python3 "${_zelium_dir}/scripts/sync_patches.py" \
        "${_src_dir}" "${_zelium_dir}/patches" "${_src_dir}/.zelium-applied" || return
    # zelium's new source files, copied in next to Helium's.
    if [ -d "${_zelium_dir}/chromium" ]; then
        python3 "${_main_repo}/utils/mount.py" mount -d "${_zelium_dir}/chromium" "${_src_dir}" || return
    fi

    touch "${_src_dir}/.zelium-patched.stamp"
}

apply_domsub() {
    if [ ! -f "${_src_dir}/.domsub.stamp" ]; then
        python3 "${__zelium_shared_dir}/domsub.py" "${_main_repo}" "${_src_dir}" || return
        touch "${_src_dir}/.domsub.stamp"
    fi
}

# Helium's translations and zelium's own, into the tree's .xtb files (zelium's
# docs/translations.md). apply_i18n.py reads Helium's from zelium/helium-linux/helium-chromium, or,
# in a zelium whose apply_i18n.py takes --helium, from helium-macos' helium-chromium.
apply_translations() {
    local usage i18n option='--helium([^-_[:alnum:]]|$)' quiet='--quiet([^-_[:alnum:]]|$)'

    if [ -f "${_src_dir}/.translations.stamp" ]; then
        return 0
    fi
    i18n=(python3 "${_zelium_dir}/scripts/apply_i18n.py" --tree "${_src_dir}")
    usage="$(python3 "${_zelium_dir}/scripts/apply_i18n.py" --help 2>&1 || true)"
    if [[ "$usage" =~ $option ]]; then
        i18n+=(--helium "${_main_repo}")
    fi
    if [[ "$usage" =~ $quiet ]]; then
        i18n+=(--quiet)
    fi
    "${i18n[@]}" || return
    touch "${_src_dir}/.translations.stamp"
}

# Appends Helium's version to chrome/VERSION; it may only run once per tree.
helium_version() {
    if [ ! -f "${_src_dir}/.version.stamp" ]; then
        python3 "${_main_repo}/utils/helium_version.py" \
            --tree "${_main_repo}" \
            --platform-tree "${_platform_dir}" \
            --chromium-tree "${_src_dir}" || return
        touch "${_src_dir}/.version.stamp"
    fi
}

# helium-macos' helium_resources: Helium's generated resources, helium-macos' (its Assets.car and
# app.icns among them, which zelium_branding replaces), then Helium's.
helium_resources() {
    python3 "${_main_repo}/utils/generate_resources.py" \
        "${_main_repo}/resources/generate_resources.txt" "${_main_repo}/resources" || return
    python3 "${_main_repo}/utils/replace_resources.py" \
        "${_platform_dir}/resources/platform_resources.txt" "${_platform_dir}/resources" \
        "${_src_dir}" || return
    python3 "${_main_repo}/utils/replace_resources.py" \
        "${_main_repo}/resources/helium_resources.txt" "${_main_repo}/resources" "${_src_dir}"
}

# zelium's logo over Helium's (zelium's branding/resources.txt), and zelium's app icon: the
# Assets.car and app.icns that scripts/mac_icons.py compiles from branding/mac/ (branding/mac/gen.py
# draws them) in place of Helium's, which never reach the app. A failure fails the tree.
# build/mac-icons.txt records their digests, which the package job checks the app against.
zelium_branding() {
    python3 "${_zelium_dir}/scripts/apply_branding.py" "${_src_dir}" || return
    python3 "${_root_dir}/scripts/mac_icons.py" build --sources "${_root_dir}/branding/mac" \
        --tree "${_src_dir}" --helium-assets "${_platform_dir}/resources/assets" \
        --record "${_icons_record}" || return
}

# Whether $1 is an indexed LLVM profile (llvm/ProfileData/InstrProf.h: IndexedInstrProf::Magic).
__is_profdata() {
    [ -s "$1" ] && [ "$(head -c 8 "$1" | od -An -tx1 | tr -d ' \n')" = ff6c70726f666981 ]
}

# Helium's PGO profile, tried again when it fails (retry_command). pgo_profile.py tries three
# times within seconds, then prints that the profile "could not be fetched" and exits 0, just as it
# exits 0 when Helium has no profile for this Chromium; only the first is worth another try.
__helium_pgo_profile() {
    # shellcheck disable=SC2016  # expanded by the inner bash, on each attempt
    retry_command bash -c '
        if ! output="$(python3 "$1/utils/pgo_profile.py" "${@:2}" 2>&1)"; then
            echo "$output"
            echo "Helium'"'"'s pgo_profile.py failed"
            exit 0
        fi
        echo "$output"
        case "$output" in
            *"could not be fetched"*) exit 1 ;;
        esac
    ' _ "${_main_repo}" "$@"
}

# The PGO profile of a with_pgo=true build: Helium's for this architecture (macos-arm64,
# macos-x86_64) and this Chromium, as helium-macos' release builds take it. Without one the step
# fails: a release without PGO is slower, so that has to be asked for (pgo: false), not happen
# because a download failed. Sets _pgo_data_path, relative to the tree, for write_gn_args; empty
# builds without PGO.
fetch_pgo_profile() {
    local with_pgo="${1:-false}"

    _pgo_data_path=''
    rm -f "${_src_dir}/${_pgo_profile}"
    if [ "$with_pgo" != true ]; then
        return 0
    fi
    mkdir -p "$(dirname "${_src_dir}/${_pgo_profile}")" || return
    RETRY_TIMES=3 __helium_pgo_profile --id "${_pgo_id}" -o "${_src_dir}/${_pgo_profile}" || true
    if __is_profdata "${_src_dir}/${_pgo_profile}"; then
        _pgo_data_path="${_pgo_profile}"
        echo "PGO: Helium's ${_pgo_id} profile"
        return 0
    fi
    rm -f "${_src_dir}/${_pgo_profile}"
    __annotate error "No PGO profile: Helium's ${_pgo_id} profile for this Chromium could not be" \
        "fetched. Retry, or build without PGO (pgo: false in build.yml)."
    return 1
}

write_gn_args() {
    local computed
    computed="$(mktemp)" || return

    {
        echo "target_cpu=\"${_build_arch}\""
        if [ -n "${_pgo_data_path:-}" ]; then
            echo "pgo_data_path=\"//${_pgo_data_path}\""
        else
            echo "chrome_pgo_phase=0"
        fi
        # The remote compile cache (siso_cache_flags): siso's config turns every rule local unless
        # GN logs use_remoteexec=true.
        if [ "${_use_remoteexec:-false}" = true ]; then
            echo 'use_remoteexec=true'
        else
            echo 'use_remoteexec=false'
        fi
    } > "${computed}"

    mkdir -p "${_out_dir}" || return
    # Later files override earlier ones; an arg stays where it was first set (--platform macos).
    zelium_ci gn-args --platform macos \
        "${_main_repo}/flags.gn" \
        "${_platform_dir}/flags.macos.gn" \
        "${_root_dir}/flags.zelium.gn" \
        "${computed}" > "${_out_dir}/args.gn" || return
    rm -f "${computed}"

    cat "${_out_dir}/args.gn"
}

# siso with zelium's remote cache looks the compiles up and runs every step on this Mac: it never
# executes remotely (zelium_ci's siso-flags: -re_exec_enable=false). Helium's clang_mac.star takes
# the compiles' remote wrapper, platform and extra inputs from rewrapper_mac.cfg, which
# helium-macos' patches point at a wrapper for Linux workers and at a Linux clang
# (Release+Asserts_linux) that helium-macos fetches when it builds remotely. Neither belongs here:
# the cache's keys would name a wrapper and a compiler that never ran. zelium's file instead names
# the platform alone (as Helium's does) and an empty wrapper, so that each compile's command is the
# one that runs locally. Then Helium's configure_siso.py, as helium-macos runs it for its own
# cache, with no address (siso gets the proxy's from siso-flags) and Helium's nativelink.star
# backend instead of Google's.
write_siso_config() {
    mkdir -p "$(dirname "${_rewrapper_cfg}")" || return
    rm -f "${_rewrapper_cfg}"
    cat > "${_rewrapper_cfg}" <<'EOF' || return
# zelium-macos (scripts/shared.sh, write_siso_config): siso looks compiles up in zelium's remote
# cache through reapi-trust-proxy and runs them all locally, never remotely: no remote wrapper,
# no inputs or toolchain for remote workers.
platform=cpu_count=1
remote_wrapper=
EOF
    if grep -qE 'Release\+Asserts_linux|clang_remote_wrapper|^(inputs|toolchain_inputs)=' \
            "${_rewrapper_cfg}"; then
        echo "${_rewrapper_cfg} still names a remote wrapper or a Linux toolchain" >&2
        return 1
    fi
    (cd "${_src_dir}" && python3 build/config/siso/configure_siso.py --rbe_instance= \
        --reapi_address= --reapi_instance=main --reapi_backend_config_path=nativelink.star) || return
    if grep -q '^SISO_PROJECT=' "${_src_dir}/build/config/siso/.sisoenv"; then
        echo "build/config/siso/.sisoenv names an RBE project" >&2
        return 1
    fi
}

# Both the warm-up and the build need the same jxl compile command. A second
# preparation may reuse the tree. Accept only the exact patch in either state.
jxl_codegen() {
    local fix="${__zelium_shared_dir}/../patches/jxl-arm64.patch"
    if [ "$_build_arch" = arm64 ]; then
        if patch -d "$_src_dir" -p1 -f -F 0 -R --dry-run < "$fix" >/dev/null 2>&1; then
            return 0
        fi
        patch -d "$_src_dir" -p1 -f -F 0 < "$fix" || return
    fi
}

gn_gen() {
    local flags
    jxl_codegen || return
    (cd "${_src_dir}" && "${_gn}" gen out/Default --fail-on-unused-args) || return
    if [ "$_build_arch" = arm64 ]; then
        flags="$(cd "$_src_dir" && "$_gn" desc out/Default //third_party/rust/jxl/v0_8:lib rustflags)" || return
        # rustc takes the last setting. Catch a later config re-enabling LTO.
        if ! awk '
            /^-Clinker-plugin-lto(=|$)/ { native = ($0 == "-Clinker-plugin-lto=no") }
            /^-Clto(=|$)/ { off = ($0 == "-Clto=off") }
            END { exit !(native && off) }
        ' <<< "$flags"; then
            echo "jxl: expected native arm64 code without LTO" >&2
            return 1
        fi
    fi
}

# The args gn gen took, as GN resolved them: what zelium's macOS build needs whatever the args
# files said. No debug info and no dSYMs (zelium publishes no symbols), no clang modules (the
# remote cache's keys are made without them), an official release build without Sparkle, for the
# architecture asked for, with use_remoteexec as the cache needs it.
check_gn_args() {
    local effective want missing=0 remoteexec=false
    effective="$(cd "${_src_dir}" && "${_gn}" args out/Default --list --short --overrides-only)" \
        || return
    if [ "${_use_remoteexec:-false}" = true ]; then
        remoteexec=true
    fi
    for want in 'use_clang_modules = false' 'enable_dsyms = false' 'symbol_level = 0' \
            'blink_symbol_level = 0' 'v8_symbol_level = 0' 'is_official_build = true' \
            'is_debug = false' 'enable_sparkle = false' "target_cpu = \"${_build_arch}\"" \
            "use_remoteexec = ${remoteexec}"; do
        if ! grep -qxF "$want" <<< "$effective"; then
            echo "gn args: want ${want}" >&2
            missing=1
        fi
    done
    if [ "$missing" != 0 ]; then
        echo "$effective" >&2
        return 1
    fi
    echo "gn args checked: no symbols or dSYMs, no clang modules, official, no Sparkle, ${_build_arch}"
}

# The commit checked out in a repository or submodule, or "unknown" when the directory isn't the
# top of one (a plain copy inside another repository would report that repository's commit).
__git_rev() {
    local top
    top="$(git -c safe.directory='*' -C "$1" rev-parse --show-toplevel 2>/dev/null)" \
        && [ "$(cd "$1" && pwd -P)" = "$(cd "$top" && pwd -P)" ] \
        && git -c safe.directory='*' -C "$1" rev-parse HEAD 2>/dev/null \
        || echo unknown
}

# Writes build/release.env, which packaging and the release read (scripts/release-env.sh), so
# that neither needs the submodules. The release's tag is the Helium version and the zelium commit
# (zelium's `release tag --platform macos`).
write_release_info() {
    local helium_version zelium_commit pinned pinned_build=true

    helium_version="$(python3 "${_main_repo}/utils/helium_version.py" \
        --tree "${_main_repo}" --platform-tree "${_platform_dir}" --print)" || return
    zelium_commit="$(__git_rev "${_zelium_dir}")"
    pinned="$(git -c safe.directory='*' -C "${_root_dir}" rev-parse --verify --quiet HEAD:zelium \
        2>/dev/null)" || pinned=''
    if [ "$pinned" != "$zelium_commit" ]; then
        pinned_build=false
    fi

    cat > "${_release_info}" <<EOF
ZELIUM_PINNED=${pinned_build}
HELIUM_VERSION=${helium_version}
CHROMIUM_VERSION=$(tr -d '[:space:]' < "${_main_repo}/chromium_version.txt")
ZELIUM_COMMIT=${zelium_commit}
HELIUM_MACOS_COMMIT=$(__git_rev "${_platform_dir}")
HELIUM_CHROMIUM_COMMIT=$(__git_rev "${_main_repo}")
ZELIUM_MACOS_COMMIT=$(__git_rev "${_root_dir}")
TARGET_CPU=${_build_arch}
EOF
    cat "${_release_info}"
}

# Everything before the compile. with_pgo: true builds with Helium's PGO profile and fails
# without one; false builds without PGO.
prepare_tree() {
    local with_pgo="${1:-true}"

    check_sources || return
    fetch_sources || return
    helium_patches || return
    zelium_patches || return
    apply_domsub || return
    apply_translations || return
    helium_version || return
    helium_resources || return
    zelium_branding || return
    fetch_pgo_profile "$with_pgo" || return
    write_gn_args || return
    write_siso_config || return
    gn_gen || return
    check_gn_args || return
    write_release_info || return
}

# ---- The cache warm-up (.github/workflows/warm-helium-cache.yml) ----
#
# A tree of a helium-macos release that zelium doesn't pin yet, prepared as close to the one that
# zelium's build of it will compile as can be done before anyone ports zelium to it: the steps of
# prepare_tree, with zelium's patches applied file by file (zelium_ci's `warm apply`) instead of
# all or nothing. Every compile whose inputs come out the same as in that build is then a cache hit
# for it. A step that only fails because zelium isn't ported yet (the branding, the translations)
# warns and goes on; neither changes a compile. The report of what went in is
# build/warm-report.json, and the PGO profile's digest build/warm-pgo.txt.

# gn gen of the tree as it is, with the args write_gn_args wrote.
__warm_gn_ok() {
    (cd "${_src_dir}" && "${_gn}" gen out/Default --fail-on-unused-args) \
        > "${_build_dir}/warm-gn.log" 2>&1 && return 0
    tail -n 30 "${_build_dir}/warm-gn.log"
    return 1
}

# zelium into the tree: all the files whose patches apply, then, when gn gen fails with them, all
# but the build files, then nothing. Before the domain substitution, which zelium's patches don't
# know about; `warm apply` keeps Helium's copies until then, so `warm revert` puts them back.
warm_zelium() {
    local state="${_build_dir}/warm-state" report="${_build_dir}/warm-report.json"

    if [ -f "${_src_dir}/.zelium-warm.stamp" ]; then
        return 0
    fi
    rm -rf "$state"

    zelium_ci warm apply "${_src_dir}" --zelium "${_zelium_dir}" --state "$state" \
        --report "$report" || return
    if __warm_gn_ok; then
        echo "full" > "${_build_dir}/warm-variant"
    else
        __annotate warning "warm-up: gn gen fails with zelium's patches that apply; trying" \
            "again without zelium's changes to build files"
        zelium_ci warm revert "${_src_dir}" "$state" || return
        zelium_ci warm apply "${_src_dir}" --zelium "${_zelium_dir}" --state "$state" \
            --report "$report" --no-build-files || return
        if __warm_gn_ok; then
            echo "no-build-files" > "${_build_dir}/warm-variant"
        else
            __annotate warning "warm-up: gn gen fails even so; warming Helium without zelium"
            zelium_ci warm revert "${_src_dir}" "$state" || return
            rm -f "$report"
            __warm_gn_ok || return
            echo "helium" > "${_build_dir}/warm-variant"
        fi
    fi
    rm -rf "$state"
    touch "${_src_dir}/.zelium-warm.stamp"
}

# prepare_tree for the warm-up, always with PGO: Helium's profile for this Chromium, as the
# release build will fetch it. The cache needs use_remoteexec=true.
prepare_tree_warm() {
    fetch_sources || return
    helium_patches || return
    helium_version || return
    helium_resources || return
    fetch_pgo_profile true || return
    shasum -a 256 "${_src_dir}/${_pgo_data_path}" | cut -d' ' -f1 > "${_build_dir}/warm-pgo.txt" \
        || return
    echo "${_pgo_data_path}" >> "${_build_dir}/warm-pgo.txt"
    write_gn_args || return
    write_siso_config || return
    warm_zelium || return
    apply_domsub || return
    apply_translations || __annotate warning "warm-up: the translations did not apply"
    zelium_branding || __annotate warning "warm-up: zelium's branding did not apply"
    write_gn_args || return
    gn_gen || return
    write_release_info || return
}

# siso's flags for the remote compile cache, in the array _siso_flags (zelium_ci's `siso-flags`):
# none unless the tree was generated with use_remoteexec=true (_use_remoteexec=true, see
# write_gn_args). Then
#   _reapi=read|write, _reapi_address=127.0.0.1:PORT
#       Cache only, against reapi-trust-proxy on this runner's loopback (zelium's `cache run`):
#       siso looks its remote rules up there and never executes remotely, so a miss, or a hit
#       whose blob is gone or fails its SHA-256 check, builds locally. write also stores what this
#       build compiles.
#   neither: no cache, everything local (--offline).
# Both get an empty -project, so that siso neither takes an RBE project from
# build/config/siso/.sisoenv nor looks for Google credentials.
siso_cache_flags() {
    local mode="${_reapi:-off}" flags line
    local address=()

    case "$mode" in
        read|write)
            address=(--address "${_reapi_address:-}")
            # A cache hit still waits for verified downloads. Bound the number of steps
            # sharing the connection and competing with local compiles for memory.
            if [ "${_ci_step:-}" = build ] && [ -z "${SISO_LIMITS:-}" ]; then
                export SISO_LIMITS=step=48
            fi
            ;;
        *) mode=off ;;
    esac
    flags="$(zelium_ci siso-flags --platform macos --mode "$mode" ${address[@]+"${address[@]}"} \
        --args-gn "${_out_dir}/args.gn")" || return
    _siso_flags=()
    while IFS= read -r line; do
        if [ -n "$line" ]; then
            _siso_flags+=("$line")
        fi
    done <<EOF
${flags}
EOF
    echo "siso cache flags: ${_siso_flags[*]-}"
}

# The app's name in out/Default (Zelium.app): PRODUCT_FULLNAME of the tree's branding, which
# zelium's branding patch sets; Helium in a tree of Helium alone (the warm-up's fallback).
app_name() {
    local name
    name="$(sed -n 's/^PRODUCT_FULLNAME=//p' "${_src_dir}/chrome/app/theme/chromium/BRANDING" \
        2>/dev/null | head -n 1)"
    if ! [[ "$name" =~ ^[A-Za-z][A-Za-z0-9]*$ ]]; then
        name=Zelium
    fi
    echo "$name"
}

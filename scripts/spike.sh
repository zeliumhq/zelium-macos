#!/usr/bin/env bash
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
#
# Spike A: what a GitHub-hosted macos-26 runner gives a Zelium build, one step at a time
# (.github/workflows/spike.yml). Each step writes its logs into $SPIKE_OUT and a row (step, result,
# seconds, note) into $SPIKE_OUT/status.tsv, and a failing step leaves the later ones as much to
# do as they can, so that one run collects everything.
#
#   scripts/spike.sh STEP
#
#   ref      checks out SPIKE_ZELIUM_REF (a branch, tag or full commit of zelium) in zelium
#   probe    the runner: macOS, hardware, disk, Xcodes, the submodules' Helium, zelium's commit
#   xcode    the Xcode helium-macos builds with, and its Metal toolchain
#   disk     deletes the simulators, then the other Xcodes and Android while space is short;
#            fails under SPIKE_MIN_FREE_GIB
#   tools    Homebrew's coreutils, GNU patch and zstd; Helium's Python modules
#   proxy    zelium's reapi-trust-proxy tests, on macOS
#   helium   Chromium's sources with Helium's patches, as helium-macos prepares them
#   zelium   zelium's patches (all of them, each PASS or FAIL) and its chromium/ files
#   finish   Helium's domain substitution, translations, version and resources, zelium's logo
#   gn       args.gn and gn gen
#   graph    the build graph: steps, compiles, the app's link edges
#   compile  the objects chrome needs of the sources zelium patches or adds, until the deadline
#   summary  summary.md of everything above
#
# Written for the bash 3.2 that macOS ships: no associative arrays, mapfile or ${var,,}.
set -euo pipefail

self=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
root=$(cd "$(dirname "$0")/.." && pwd)
out=${SPIKE_OUT:-$root/spike-out}
src=${SPIKE_SRC:-$root/build/src}
downloads=${SPIKE_DOWNLOADS:-$root/build/download_cache}
arch=${SPIKE_ARCH:-arm64}
platform=$root/helium-macos
helium=$platform/helium-chromium
zelium=$root/zelium
outdir=out/Default
temp=${RUNNER_TEMP:-$root/build}
# The graph step's siso query graph, kept for the compile step.
graph=$temp/siso-graph.jsonl
export SPIKE_OUT=$out PYTHONUNBUFFERED=1
mkdir -p "$out"

say() { printf '%s %s\n' "$(date -u '+%H:%M:%S')" "$*"; }
# record STEP RESULT SECONDS [NOTE]: a row of status.tsv
record() { printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "${4:-}" >> "$out/status.tsv"; }
# fact KEY VALUE: a row of facts.tsv
fact() { printf '%s\t%s\n' "$1" "$2" >> "$out/facts.tsv"; }
free_gib() { df -k /System/Volumes/Data | awk 'NR == 2 { printf "%d", $4 / 1048576 }'; }
disk_line() { say "disk: $(free_gib) GiB free on /System/Volumes/Data"; }

# part [-r TRIES] NAME LOG COMMAND...: runs COMMAND (a program, not a function) with its output in
# LOG too, up to TRIES times, and records how it went as NAME. Returns COMMAND's status.
part() {
  local tries=1 name log t0 rc attempt=1
  if [[ $1 == -r ]]; then tries=$2; shift 2; fi
  name=$1 log=$2
  shift 2
  t0=$(date +%s)
  while :; do
    say "$name: $*" | tee -a "$log"
    rc=0
    "$@" 2>&1 | tee -a "$log" || rc=$?
    [[ $rc != 0 && $attempt -lt $tries ]] || break
    attempt=$((attempt + 1))
    say "$name: exit $rc, trying again ($attempt of $tries) in 30 s" | tee -a "$log"
    sleep 30
  done
  local result=PASS note="exit $rc"
  [[ $rc == 0 ]] || result=FAIL
  [[ $attempt == 1 ]] || note="$note after $attempt tries"
  record "$name" "$result" "$(($(date +%s) - t0))" "$note"
  say "$name: $result in $(($(date +%s) - t0)) s" | tee -a "$log"
  return "$rc"
}

need_tree() {
  [[ -d $src/chrome && -f $src/BUILD.gn ]] || { echo "error: no prepared tree in $src" >&2; return 1; }
}

step_ref() {
  local ref=${SPIKE_ZELIUM_REF:-} log=$out/zelium-ref.log name='^[A-Za-z0-9][A-Za-z0-9._/-]*$'
  [[ -n $ref ]] || { echo "error: SPIKE_ZELIUM_REF is empty" >&2; return 1; }
  # A branch, a tag or a full commit: nothing git could take for an option or a range.
  if [[ ! $ref =~ $name || $ref == *..* || $ref == *//* || $ref == */ || $ref == *.lock ]]; then
    echo "error: not a branch, tag or commit of zelium: $ref" >&2
    return 1
  fi
  fact zelium-ref "$ref, instead of the pinned $(git -C "$root" ls-tree HEAD zelium | awk '{print $3}')"
  {
    git -C "$zelium" fetch --no-tags --depth=1 origin -- "$ref"
    git -C "$zelium" checkout --detach FETCH_HEAD
    # Its helium-linux, at the helium-chromium that commit's patches are written against.
    git -C "$zelium" submodule update --init --recursive --depth=1
    git -C "$zelium" log -1 --format='%H %cs %s'
  } 2>&1 | tee "$log"
}

step_probe() {
  local mac linux commit
  # Each command may fail without stopping the step: this is a record of what is there.
  {
    echo "# Runner"
    echo "ImageOS=${ImageOS:-} ImageVersion=${ImageVersion:-} RUNNER_ARCH=${RUNNER_ARCH:-}"
    sw_vers || true
    uname -a || true
    sysctl hw.model hw.ncpu hw.physicalcpu hw.memsize machdep.cpu.brand_string || true
    echo
    echo "# Disk"
    df -h /System/Volumes/Data / || true
    echo
    echo "# Xcode"
    ls -ld /Applications/Xcode* || true
    xcode-select -p || true
    echo
    echo "# Tools"
    bash --version | head -n 1 || true
    for tool in python3 patch gpatch tar zstd go brew; do
      printf '%-8s %s\n' "$tool" "$(command -v "$tool" || echo '(none)')"
    done
    echo
    echo "# Submodules"
    git -C "$root" submodule status --recursive || true
    echo
    echo "# zelium${SPIKE_ZELIUM_REF:+ at $SPIKE_ZELIUM_REF}"
    git -C "$zelium" log -1 --format='%H %cs %s' || true
  } 2>&1 | tee "$out/probe.txt"

  fact macos "$(sw_vers -productVersion) ($(sw_vers -buildVersion))"
  fact runner-image "${ImageOS:-?} ${ImageVersion:-?}"
  fact hardware "$(sysctl -n hw.model), $(sysctl -n hw.ncpu) CPUs, $(( $(sysctl -n hw.memsize) / 1073741824 )) GiB RAM"
  fact disk-free-at-start "$(free_gib) GiB"
  commit=$(git -C "$zelium" rev-parse HEAD)
  fact zelium "$commit${SPIKE_ZELIUM_REF:+ ($SPIKE_ZELIUM_REF)}"

  # zelium's patches are written against the helium-chromium of its helium-linux submodule;
  # helium-macos has to be on the same one.
  mac=$(git -C "$platform" ls-tree HEAD helium-chromium | awk '{print $3}')
  linux=$(git -C "$zelium/helium-linux" ls-tree HEAD helium-chromium | awk '{print $3}')
  fact helium-chromium "helium-macos $mac, zelium's helium-linux $linux"
  if [[ $mac != "$linux" ]]; then
    echo "error: helium-macos and zelium are on different helium-chromium commits" >&2
    return 1
  fi
}

step_xcode() {
  local log=$out/xcode.txt want real t0
  # The Xcode helium-macos' CI selects (.github/scripts/github_prepare_xcode.sh).
  want=$(sed -n 's/^BASE_XCODE_PATH=//p' "$platform/.github/scripts/github_prepare_xcode.sh" | tr -d "\"'")
  [[ -n $want ]] || { echo "error: no BASE_XCODE_PATH in helium-macos' github_prepare_xcode.sh" >&2; return 1; }
  fact xcode-wanted "$want"
  { echo "helium-macos selects $want; this runner has:"; ls -ld /Applications/Xcode* || true; } 2>&1 | tee "$log"
  if [[ ! -d $want ]]; then
    echo "error: $want is not on this runner. Its Xcodes:" >&2
    ls -d /Applications/Xcode*.app >&2 || true
    return 1
  fi
  real=$(readlink -f "$want")
  sudo xcode-select --switch "$real"
  [[ -z ${GITHUB_ENV:-} ]] || echo "SPIKE_XCODE=$real" >> "$GITHUB_ENV"
  xcodebuild -version 2>&1 | tee -a "$log"

  t0=$(date +%s)
  xcodebuild -downloadComponent MetalToolchain 2>&1 | tee -a "$log"
  fact metal-toolchain-download "$(($(date +%s) - t0)) s"
  xcrun --sdk macosx metal --version 2>&1 | tee -a "$log"

  {
    echo "xcode_path=$real"
    echo "xcode=$(xcodebuild -version | tr '\n' ' ')"
    echo "sdk_version=$(xcrun --sdk macosx --show-sdk-version)"
    echo "sdk_build_version=$(xcrun --sdk macosx --show-sdk-build-version)"
    echo "sdk_path=$(xcrun --sdk macosx --show-sdk-path)"
  } | tee "$out/sdk-build.txt"
  fact xcode "$(xcodebuild -version | tr '\n' ' ')"
  fact macos-sdk "$(xcrun --sdk macosx --show-sdk-version) ($(xcrun --sdk macosx --show-sdk-build-version))"
}

step_disk() {
  local log=$out/disk.txt keep=${SPIKE_XCODE:-} before after t0 app real free
  local min=${SPIKE_MIN_FREE_GIB:-100}
  # What is deleted while less than this is free: the Xcodes take ~7-9 min, Android ~1.5 min for
  # ~14 GiB, the simulators (deleted first, always) ~15 s for ~90 GiB.
  local xcodes_below=120 android_below=180
  before=$(free_gib)
  { echo "# Before: $before GiB free"; df -h /System/Volumes/Data; } | tee "$log"

  t0=$(date +%s)
  { sudo mdutil -a -i off || true; } 2>&1 | tee -a "$log"
  say "Spotlight off in $(($(date +%s) - t0)) s" | tee -a "$log"

  t0=$(date +%s)
  {
    xcrun simctl runtime list || true
    xcrun simctl runtime delete all || sudo xcrun simctl runtime delete all || true
    xcrun simctl delete all || true
    xcrun simctl runtime list || true
  } 2>&1 | tee -a "$log"
  say "simulators deleted in $(($(date +%s) - t0)) s, $(free_gib) GiB free" | tee -a "$log"
  fact cleanup-simulators "$(($(date +%s) - t0)) s, $before -> $(free_gib) GiB free"

  # Every Xcode but the one the xcode step selected.
  t0=$(date +%s) free=$(free_gib)
  if [[ -z $keep ]]; then
    say "no Xcode was selected: keeping them all" | tee -a "$log"
  elif ((free >= xcodes_below)); then
    say "$free GiB free (>= $xcodes_below GiB): keeping the other Xcodes" | tee -a "$log"
  else
    for app in /Applications/Xcode*.app; do
      if [[ -L $app ]]; then
        real=$(readlink -f "$app" || true)
        [[ $real == "$keep" ]] || sudo rm -f "$app"
      elif [[ -d $app && $app != "$keep" ]]; then
        say "deleting $app" | tee -a "$log"
        sudo rm -rf "$app" &
      fi
    done
    wait
  fi
  say "Xcodes step done in $(($(date +%s) - t0)) s, $(free_gib) GiB free" | tee -a "$log"
  fact cleanup-xcodes "$(($(date +%s) - t0)) s, $free -> $(free_gib) GiB free"

  t0=$(date +%s) free=$(free_gib)
  if [[ -z ${ANDROID_HOME:-} || ! -d $ANDROID_HOME ]]; then
    say "no Android SDK" | tee -a "$log"
  elif ((free >= android_below)); then
    say "$free GiB free (>= $android_below GiB): keeping the Android SDK" | tee -a "$log"
  else
    sudo rm -rf "$ANDROID_HOME"
    say "Android deleted in $(($(date +%s) - t0)) s, $(free_gib) GiB free" | tee -a "$log"
  fi
  fact cleanup-android "$(($(date +%s) - t0)) s, $free -> $(free_gib) GiB free"

  after=$(free_gib)
  {
    echo "# After: $after GiB free (was $before)"
    df -h /System/Volumes/Data
    echo "# What else is large (for later cleanups)"
    sudo perl -e 'alarm shift @ARGV; exec @ARGV or die' 180 du -sh \
      "$HOME/hostedtoolcache" /Library/Developer/CoreSimulator "$HOME/Library/Developer" \
      /opt/homebrew /usr/local "$HOME/.dotnet" "$HOME/Library/Caches" 2>/dev/null || true
  } 2>&1 | tee -a "$log"
  fact disk-free "$before GiB before cleanup, $after GiB after"
  if ((after < min)); then
    echo "error: $after GiB free, less than the $min GiB a build needs" >&2
    return 1
  fi
}

step_tools() {
  local log=$out/tools.txt gnubin
  # Avoid upgrading preinstalled formulae (e.g. zstd, openssl, cmake) from source on Intel macOS
  # where Homebrew no longer ships bottles: install only missing tools.
  local need=()
  command -v gpatch >/dev/null 2>&1 || need+=(gpatch)
  command -v zstd >/dev/null 2>&1 || need+=(zstd)
  if ((${#need[@]} > 0)); then
    HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1 \
      brew install --overwrite "${need[@]}" 2>&1 | tee "$log"
  else
    echo "gpatch and zstd already installed" | tee "$log"
  fi
  gnubin=$(brew --prefix gpatch)/libexec/gnubin
  [[ -x $gnubin/patch ]] || { echo "error: no GNU patch in $gnubin" >&2; return 1; }
  # helium-macos scripts call greadlink -f; macOS' built-in /usr/bin/readlink supports -f.
  if ! command -v greadlink >/dev/null 2>&1; then
    ln -sf /usr/bin/readlink "$gnubin/greadlink"
  fi
  # GNU patch before macOS' own for every later step: Helium's and zelium's patches expect it.
  [[ -z ${GITHUB_PATH:-} ]] || echo "$gnubin" >> "$GITHUB_PATH"
  "$gnubin/patch" --version | head -n 1 | tee -a "$log"
  # Helium's utils/ use requests and Pillow (helium-macos' github_setup_env_toolchain.sh).
  python3 -m pip install requests pillow 2>&1 | tee -a "$log"
  python3 --version | tee -a "$log"
  fact python "$(python3 --version 2>&1)"
}

step_proxy() {
  local log=$out/proxy-test.log rc=0 binary=$temp/reapi-trust-proxy
  cd "$zelium/tools/reapi-trust-proxy"
  { go version; go env GOOS GOARCH; } 2>&1 | tee "$log"
  go test -v ./... 2>&1 | tee -a "$log" || rc=$?
  go build -trimpath -o "$binary" . 2>&1 | tee -a "$log" || rc=$?
  [[ ! -f $binary ]] || file "$binary" | tee -a "$log"
  fact proxy-tests "$(grep -c -- '--- PASS' "$log" || true) passed, $(grep -c -- '--- FAIL' "$log" || true) failed, $(grep -c -- '--- SKIP' "$log" || true) skipped (go test exit $rc)"
  return "$rc"
}

step_helium() {
  local log=$out/helium-prepare.log host ini
  case $(uname -m) in
    arm64) host=arm64 ;;
    x86_64) host=x64 ;;
    *) echo "error: unknown host $(uname -m)" >&2; return 1 ;;
  esac
  [[ ! -e $src ]] || { echo "error: $src exists already" >&2; return 1; }
  mkdir -p "$src"
  fact chromium "$(cat "$helium/chromium_version.txt")"
  disk_line | tee "$log"

  # helium-macos' fetch_sources (devutils/shared.sh): Chromium's prepared archive, the macOS host
  # overlay (toolchains and SDK tools), Sparkle, then what Helium adds after Chromium. One at a
  # time here, each archive deleted as soon as it is unpacked.
  for ini in "$helium/downloads.ini" "$platform/downloads.$host.ini" "$platform/downloads.ini" \
    "$helium/deps.ini"; do
    mkdir -p "$downloads"
    part -r 3 "helium/retrieve $(basename "$ini")" "$log" \
      python3 "$helium/utils/downloads.py" retrieve --hide-progress-bar -i "$ini" -c "$downloads"
    du -sh "$downloads" | tee -a "$log"
    part "helium/unpack $(basename "$ini")" "$log" \
      python3 "$helium/utils/downloads.py" unpack -i "$ini" -c "$downloads" "$src"
    rm -rf "$downloads"
    disk_line | tee -a "$log"
  done

  # helium-macos' prepare_sources up to its patches. Its domain substitution, translations,
  # version and resources come after zelium's patches (the finish step), which are written
  # against the tree before them.
  part helium/prune "$log" \
    python3 "$helium/utils/prune_binaries.py" --keep-build-dependencies "$src" "$helium/pruning.list"
  part helium/patches "$log" \
    python3 "$helium/utils/patches.py" apply "$src" "$helium/patches" "$platform/patches"
  disk_line | tee -a "$log"
}

step_zelium() {
  local failed=0 cfg=$src/buildtools/reclient_cfgs/chromium-browser-clang/rewrapper_mac.cfg
  need_tree
  python3 "$root/scripts/spike.py" patches --tree "$src" --patches "$zelium/patches" \
    --log "$out/zelium-patches.log" || failed=1
  # zelium's chromium/ files, copied in with Helium's mount tool as zelium's scripts/build does.
  part zelium/files "$out/zelium-files.log" \
    python3 "$helium/utils/mount.py" mount -d "$zelium/chromium" "$src" || failed=1

  # How siso would send compiles elsewhere on macOS: Helium's clang_mac.star reads this config,
  # and zelium's siso-generators.patch adds its own switch next to it.
  {
    echo "# $cfg"
    if [[ -f $cfg ]]; then cat "$cfg"; else echo "(not in the tree)"; fi
    echo
    echo "# buildtools/reclient_cfgs"
    (cd "$src/buildtools" && find reclient_cfgs -maxdepth 3 2>&1 | sort | head -n 200) || true
    echo
    echo "# build/config/siso/clang_mac.star"
    cat "$src/build/config/siso/clang_mac.star" 2>&1 || true
    echo
    echo "# zelium-generators in build/config/siso"
    grep -rn "zelium-generators" "$src/build/config/siso" 2>&1 || true
  } > "$out/rewrapper_mac.cfg.txt"
  if [[ -f $cfg ]]; then fact rewrapper_mac.cfg "in the tree"; else fact rewrapper_mac.cfg "not in the tree"; fi
  return "$failed"
}

step_finish() {
  local log=$out/tree-finish.log failed=0 i18n usage option
  need_tree
  # Helium's domain substitution, but not its name substitution: zelium names the browser where
  # grit writes a string out, as zelium-windows does (its zelium_windows/strings.py says why).
  part finish/domain-substitution "$log" python3 "$helium/utils/domain_substitution.py" apply \
    -r "$helium/domain_regex.list" -f "$helium/domain_substitution.list" "$src" || failed=1
  # Helium's translations and zelium's, written by zelium's apply_i18n.py. It reads Helium's from
  # zelium's helium-linux/helium-chromium (the probe step checks it is helium-macos' commit), or,
  # in a zelium whose apply_i18n.py takes --helium, from helium-macos' helium-chromium.
  i18n=(python3 "$zelium/scripts/apply_i18n.py" --tree "$src" --quiet)
  usage=$(python3 "$zelium/scripts/apply_i18n.py" --help 2>&1 || true)
  option='--helium([^-_[:alnum:]]|$)'
  [[ ! $usage =~ $option ]] || i18n+=(--helium "$helium")
  part finish/translations "$log" "${i18n[@]}" || failed=1
  part finish/version "$log" python3 "$helium/utils/helium_version.py" \
    --tree "$helium" --platform-tree "$platform" --chromium-tree "$src" || failed=1
  # helium-macos' helium_resources.
  part finish/generate-resources "$log" python3 "$helium/utils/generate_resources.py" \
    "$helium/resources/generate_resources.txt" "$helium/resources" || failed=1
  part finish/platform-resources "$log" python3 "$helium/utils/replace_resources.py" \
    "$platform/resources/platform_resources.txt" "$platform/resources" "$src" || failed=1
  part finish/helium-resources "$log" python3 "$helium/utils/replace_resources.py" \
    "$helium/resources/helium_resources.txt" "$helium/resources" "$src" || failed=1
  # zelium's logo over Helium's: first what it would write, then writing it.
  part finish/logo-dry-run "$log" python3 "$root/scripts/spike.py" branding --zelium "$zelium" \
    --tree "$src" --report "$out/branding.txt" \
    --platform-resources "$platform/resources/platform_resources.txt" || failed=1
  part finish/logo "$log" python3 "$zelium/scripts/apply_branding.py" "$src" || failed=1
  disk_line | tee -a "$log"
  return "$failed"
}

step_gn() {
  local log=$out/gn.log args=$src/$outdir/args.gn cpu=arm64 pgo t0 rc=0 unused
  local profile=chrome/build/pgo_profiles/helium.profdata
  need_tree
  cd "$src"
  mkdir -p "$outdir"
  [[ $arch != x86_64 ]] || cpu=x64

  # Helium's PGO profile for this Chromium, as helium-macos' write_gn_args fetches it for a
  # release; without one, no PGO (Chromium's own profiles are not in the archive).
  if python3 "$helium/utils/pgo_profile.py" --id "macos-$arch" -o "$profile" 2>&1 | tee "$log" &&
    [[ -s $profile ]]; then
    pgo='pgo_data_path="//chrome/build/pgo_profiles/helium.profdata"'
    fact pgo-profile "Helium's macos-$arch, $(du -h "$profile" | cut -f1)"
  else
    pgo='chrome_pgo_phase=0'
    fact pgo-profile "none for macos-$arch: chrome_pgo_phase=0"
    record gn/pgo-profile WARN 0 "no Helium profile for macos-$arch"
  fi

  python3 "$zelium/ci/zelium_ci" gn-args --order first --style compact \
    --set "target_cpu=\"$cpu\"" --set "$pgo" \
    "$helium/flags.gn" "$platform/flags.macos.gn" "$root/flags.zelium.gn" -o "$args"
  cp "$args" "$out/args.gn"
  tee -a "$log" < "$args"

  # helium-macos' configure_siso, with no remote backend.
  python3 build/config/siso/configure_siso.py \
    --rbe_instance=projects/rbe-chrome-untrusted/instances/default_instance \
    --reapi_address= --reapi_instance= --reapi_backend_config_path= 2>&1 | tee -a "$log"
  for file in .sisoenv build/config/siso/.sisoenv; do
    [[ ! -f $file ]] || { echo "# $file"; cat "$file"; } >> "$out/sisoenv.txt"
  done

  t0=$(date +%s)
  if buildtools/mac/gn gen "$outdir" --fail-on-unused-args 2>&1 | tee -a "$log"; then
    record gn/unused-args PASS 0 "none"
  elif grep -q 'has no effect' "$log"; then
    unused=$(grep -o 'The variable "[^"]*"' "$log" | sed 's/The variable //' | tr '\n' ' ' || true)
    record gn/unused-args WARN 0 "${unused:-see gn.log}"
    fact gn-unused-args "${unused:-see gn.log}"
    say "gn gen again without --fail-on-unused-args" | tee -a "$log"
    buildtools/mac/gn gen "$outdir" 2>&1 | tee -a "$log" || rc=$?
  else
    rc=1
  fi
  fact gn-gen "exit $rc in $(($(date +%s) - t0)) s"
  [[ $rc == 0 ]] || return "$rc"

  buildtools/mac/gn args "$outdir" --list --short --overrides-only > "$out/gn-args-effective.txt" 2>&1 || true
  {
    echo
    echo "# build/config/mac/mac_sdk.gni"
    grep -n 'mac_sdk_official\|mac_sdk_min\|mac_deployment_target' build/config/mac/mac_sdk.gni || true
  } >> "$out/sdk-build.txt"
}

step_graph() {
  local siso=$src/third_party/siso/cipd/siso rc=0 version
  [[ -f $src/$outdir/build.ninja ]] || { echo "error: no build.ninja" >&2; return 1; }
  cd "$src"
  {
    echo "siso: $siso"
    "$siso" version 2>&1 || "$siso" -version 2>&1 || true
    echo "gn: $(buildtools/mac/gn --version)"
  } | tee "$out/tool-versions.txt"
  version=$("$siso" version 2>&1 | head -n 1 || true)
  fact siso "${version:-unknown}"

  say "siso query graph" | tee "$out/siso-query.log"
  if "$siso" query graph -C "$outdir" > "$graph" 2>> "$out/siso-query.log"; then
    python3 "$root/scripts/spike.py" graph --out-dir "$src/$outdir" --graph "$graph" \
      --report "$out/ninja-graph.txt" --links "$out/link-edges.txt" || rc=$?
    zstd -q -T0 -10 -f "$graph" -o "$out/siso-graph.jsonl.zst" || true
  else
    rc=1
    rm -f "$graph"
    record graph/siso-query FAIL 0 "see siso-query.log"
    python3 "$root/scripts/spike.py" graph --out-dir "$src/$outdir" \
      --report "$out/ninja-graph.txt" --links "$out/link-edges.txt" || true
  fi
  cp "$src/$outdir/toolchain.ninja" "$out/toolchain.ninja.txt" 2>/dev/null || true
  return "$rc"
}

step_compile() {
  local objs=$temp/touched.objs start=${SPIKE_JOB_START:-$(date +%s)} deadline rc=0
  [[ -f $src/$outdir/build.ninja ]] || { echo "error: no build.ninja" >&2; return 1; }
  # The graph step's siso query graph: only the objects chrome needs are compiled, as the others
  # (tests, tools) need files Helium prunes. Unpacked again from its log copy if it is gone.
  if [[ ! -s $graph && -s $out/siso-graph.jsonl.zst ]]; then
    zstd -q -d -f "$out/siso-graph.jsonl.zst" -o "$graph"
  fi
  [[ -s $graph ]] || { echo "error: no siso query graph from the graph step" >&2; return 1; }
  python3 "$root/scripts/spike.py" touched --zelium "$zelium" --out-dir "$src/$outdir" \
    --graph "$graph" --root chrome --objs "$objs" --report "$out/touched-objects.txt"
  rm -f "$graph"
  cp "$objs" "$out/touched.objs"

  # Stop the compile early enough that the summary and the upload still fit in the job.
  deadline=$((start + ${SPIKE_JOB_MINUTES:-350} * 60 - ${SPIKE_MARGIN_MINUTES:-20} * 60))
  cd "$src"
  export SISO_PATH=$src/third_party/siso/cipd/siso
  python3 "$root/scripts/spike.py" run --deadline "$deadline" --log "$out/compile.log" \
    --args-file "$objs" -- python3 third_party/depot_tools/autoninja.py -k 0 \
    -j "${SPIKE_JOBS:-3}" -C "$outdir" || rc=$?

  python3 "$root/scripts/spike.py" errors --log "$out/compile.log" --report "$out/compile-errors.txt" || true
  python3 "$root/scripts/spike.py" built --out-dir "$src/$outdir" --objs "$objs" || true
  mkdir -p "$out/siso"
  for file in siso_output siso_failed_commands.sh siso_metrics.json siso_trace.json; do
    [[ ! -f $outdir/$file ]] || cp "$outdir/$file" "$out/siso/"
  done
  { echo "# After the compile"; df -h /System/Volumes/Data; vm_stat; } >> "$out/disk.txt"
  return "$rc"
}

step_summary() {
  { echo "# At the end"; df -h /System/Volumes/Data; vm_stat; } >> "$out/disk.txt" 2>&1 || true
  python3 "$root/scripts/spike.py" summary --out "$out" || cat "$out/status.tsv"
}

main() {
  local step=$1 t0 rc=0 result=PASS
  t0=$(date +%s)
  say "step $step"
  # A child bash, so that set -e holds inside the step's function.
  "$self" --inner "step_$step" || rc=$?
  case $rc in
    0) ;;
    124) result=TIMEOUT ;;
    125) result=SKIP ;;
    *) result=FAIL ;;
  esac
  record "$step" "$result" "$(($(date +%s) - t0))" "exit $rc"
  say "step $step: $result (exit $rc) in $(($(date +%s) - t0)) s"
  return "$rc"
}

case ${1:-} in
  --inner)
    declare -F "$2" > /dev/null || { echo "spike.sh: no step $2" >&2; exit 2; }
    "$2"
    ;;
  ref | probe | xcode | disk | tools | proxy | helium | zelium | finish | gn | graph | compile) main "$1" ;;
  summary) step_summary ;;
  *)
    sed -n 's/^#   //p' "$0" >&2
    exit 2
    ;;
esac

#!/bin/bash
# The build steps of the CI jobs, on the macOS runner itself (no container): .github/actions/build
# and the warm-up run it under zelium's `cache run`, as untrusted code.
#
#   _ci_step=prepare  prepares the tree up to gn gen (needs the submodules)
#   _ci_step=build    compiles chrome (the app bundle) until _task_deadline at the latest, then
#                     stops so the next job can continue; reports status=running|completed
#   _ci_step=relink   links the binaries that `thinlto aside` set aside (the lines of the file
#                     _relink_targets_file) again: .github/actions/thinlto-check, or the build
#                     part that compares its own link (stopped at _task_deadline when that is set)
#   _ci_step=prepare-warm, build-warm
#                     the cache warm-up: prepare_tree_warm, and compile_warm of shard _warm_shard
#                     of _warm_shards; reports status=completed|timeout
#
# _with_pgo=false builds without PGO (with it, a missing profile fails the prepare step);
# _gha_final=true makes running out of time an error. _use_remoteexec=true prepares the tree for
# the remote compile cache, which _reapi and _reapi_address then point siso at (siso_cache_flags in
# scripts/shared.sh). _task_deadline: seconds since the epoch; the compile gets the time left
# until then, at most 5 hours and at least a minute (scripts/timeout.py, macOS having no
# timeout(1)).
#
# The status goes to the file ZELIUM_CHILD_OUTPUT names: zelium's `cache run`, which runs this
# build as code the job does not trust, reads it once the build has exited and reports it as the
# step's output. The build never sees the runner's GITHUB_OUTPUT.
#
# ZELIUM_THINLTO_SLOT (with ZELIUM_THINLTO_ARCHIVE, ZELIUM_THINLTO_MARK and HELIUM_KEY): before the
# compile, the linker's ThinLTO cache archive that `cache run` verified is unpacked into the tree,
# once per build, and the cache's entries are marked (zelium_ci's thinlto.before_build).
#
# Written for the bash 3.2 that macOS ships.
set -euxo pipefail

_here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/shared.sh
. "${_here}/../../scripts/shared.sh"

setup_environment

_status_file="${ZELIUM_CHILD_OUTPUT:-/dev/null}"
_timeout=(python3 "${_root_dir}/scripts/timeout.py")

if [ -n "${_task_deadline:-}" ]; then
    if ! [[ "${_task_deadline}" =~ ^[0-9]{1,12}$ ]]; then
        echo "_task_deadline must be seconds since the epoch, not '${_task_deadline}'" >&2
        exit 1
    fi
    _task_timeout=$((_task_deadline - $(date +%s)))
    if [ "$_task_timeout" -gt 18000 ]; then
        _task_timeout=18000
    elif [ "$_task_timeout" -lt 60 ]; then
        _task_timeout=60
    fi
    echo "at most ${_task_timeout} s"
fi

# How siso took over the tree that the job before handed down, and whether it saved its state for
# the next job. In "load state done: eq:… new:… not-exist:… fail:… invalidate:…", the entries
# counted as new or invalidate are forgotten and their steps run again: thousands of them mean the
# tree came over with other mtimes (export-tree.sh) and this part started over.
siso_state_report() {
    local log="${_out_dir}/siso.INFO" lines counts new invalidate

    [ -r "$log" ] || return 0
    lines="$(grep -hE 'load state done|Saved fs state|not save state|Failed to (load|save) fs state' \
        "$log")" || return 0
    echo "$lines"

    counts="$(grep -m1 -oE 'load state done: .*' <<< "$lines")" || return 0
    new="$(grep -oE ' new:[0-9]+' <<< "$counts" | cut -d: -f2)" || new=0
    invalidate="$(grep -oE ' invalidate:[0-9]+' <<< "$counts" | cut -d: -f2)" || invalidate=0
    if [ $((new + invalidate)) -ge 1000 ]; then
        __annotate warning "siso forgot $((new + invalidate)) entries of the build tree it was" \
            "handed and built them again (${counts})"
    fi
}

# The linker's ThinLTO cache before a compile (see the top): unpacks the verified archive once per
# build and marks the entries, or does nothing without ZELIUM_THINLTO_SLOT. Never fails the build.
thinlto_before_build() {
    if [ -z "${ZELIUM_THINLTO_SLOT:-}" ]; then
        return 0
    fi
    PYTHONPATH="$(zelium_ci_dir)" python3 -c \
        'import sys; from zelium_ci import thinlto; thinlto.before_build(sys.argv[1], "macos")' \
        "$_out_dir" || __annotate warning "ThinLTO cache: not restored or marked"
}

# autoninja in out/Default with siso's flags, then ARGS (targets), for at most $1 seconds (0: no
# limit), stopped with SIGINT and killed 5 minutes later. Returns autoninja's status: 124 once the
# time ran out, 137 when it had to be killed.
__autoninja() {
    local timeout_s="$1"
    shift
    # Prefer the runner's control traffic over busy compiler and linker processes.
    local command=(python3 third_party/depot_tools/autoninja.py -C out/Default)
    if [ "${_runner_environment:-}" = github-hosted ]; then
        command=(nice -n 5 "${command[@]}")
    fi
    if [ "$timeout_s" -gt 0 ]; then
        "${_timeout[@]}" -k 300 -s INT "$timeout_s" \
            "${command[@]}" \
            ${_siso_flags[@]+"${_siso_flags[@]}"} "$@"
    else
        "${command[@]}" \
            ${_siso_flags[@]+"${_siso_flags[@]}"} "$@"
    fi
}

compile() {
    local timeout_s="$1" rc=0 timed_out=false started="$SECONDS" app

    thinlto_before_build
    cd "$_src_dir"
    export SISO_PATH="${_src_dir}/third_party/siso/cipd/siso"
    siso_cache_flags

    __autoninja "$timeout_s" chrome || rc=$?
    siso_state_report

    # 124 once timeout.py stopped the build, or 137 (KILL) when siso hadn't stopped 5 minutes
    # after that. Then siso hasn't saved its state, and the next job redoes this one's work, which
    # still beats ending the whole chain; 137 before the deadline is the memory running out.
    if [ "$rc" -eq 124 ] || { [ "$rc" -eq 137 ] && [ "$timeout_s" -gt 0 ] \
            && [ $((SECONDS - started)) -ge "$timeout_s" ]; }; then
        timed_out=true
    fi

    app="${_out_dir}/$(app_name).app"
    if [ "$timed_out" = true ] && [ "${_gha_final:-false}" != true ]; then
        echo "Task timed out after ${timeout_s}s; continuing in the next job."
        echo "status=running" >> "$_status_file"
        return 0
    elif [ "$rc" -eq 0 ] && [ -x "${app}/Contents/MacOS/$(app_name)" ]; then
        echo "status=completed" >> "$_status_file"
    elif [ "$rc" -eq 0 ]; then
        echo "the build finished, but ${app} has no executable" >&2
        rc=1
    fi
    return "$rc"
}

# The ThinLTO cache check (.github/actions/thinlto-check, or the part that completed the build):
# links the binaries that `thinlto aside` set aside again in the tree the build handed over, with
# an empty ThinLTO cache and without the cache server (siso --offline): only the links run. Their
# names are paths under obj/ with spaces in them (obj/chrome/chrome_framework_shared_library/Zelium
# Framework), one a line in _relink_targets_file, as `thinlto targets --platform macos` writes
# them; never split at blanks. With _task_timeout (the part's deadline) siso is stopped then, and
# the comparison finds the link incomplete.
relink() {
    local targets=() target timeout_s="${_task_timeout:-0}" file="${_relink_targets_file:-}"
    local re='^obj/[A-Za-z0-9_][A-Za-z0-9_./ ()+-]*$|^[A-Za-z0-9_][A-Za-z0-9_.+-]*$'

    if [ -z "$file" ] || [ ! -f "$file" ]; then
        echo "_relink_targets_file names no file of targets" >&2
        return 1
    fi
    while IFS= read -r target || [ -n "$target" ]; do
        if [ -z "$target" ]; then
            continue
        fi
        if ! [[ "$target" =~ $re ]] || [[ "$target" == *..* ]]; then
            echo "not a binary of out/Default: '${target}'" >&2
            return 1
        fi
        targets+=("$target")
    done < "$file"
    if [ "${#targets[@]}" -eq 0 ]; then
        echo "no targets to link in ${file}" >&2
        return 1
    fi
    cd "$_src_dir"
    export SISO_PATH="${_src_dir}/third_party/siso/cipd/siso"
    unset _reapi _reapi_address
    siso_cache_flags
    __autoninja "$timeout_s" "${targets[@]}"
    siso_state_report
    for target in "${targets[@]}"; do
        if [ ! -f "${_out_dir}/${target}" ]; then
            echo "the link wrote no ${_out_dir}/${target}" >&2
            return 1
        fi
    done
}

# One siso run of the warm-up over the targets in the array _warm_chunk (see compile_warm);
# returns 1 when the deadline passed.
__warm_chunk() {
    local left=$((_warm_deadline - SECONDS)) rc=0 started=$SECONDS

    if [ ${#_warm_chunk[@]} -eq 0 ]; then
        return 0
    fi
    if [ "$left" -lt 60 ]; then
        _warm_status=timeout
        return 1
    fi
    _warm_runs=$((_warm_runs + 1))
    echo "siso run ${_warm_runs}: ${#_warm_chunk[@]} compiles, at most ${left} s"
    set +x
    __autoninja "$left" -k 0 "${_warm_chunk[@]}" || rc=$?
    set -x
    _warm_chunk=()
    _warm_chunk_bytes=0
    # 124: timeout.py stopped siso; 137: it had to kill it 5 minutes later, or (before the
    # deadline) the memory ran out, which is a failed run like any other.
    if [ "$rc" -eq 124 ] || { [ "$rc" -eq 137 ] && [ $((SECONDS - started)) -ge "$left" ]; }; then
        _warm_status=timeout
        return 1
    fi
    if [ "$rc" -ne 0 ]; then
        _warm_failed_runs=$((_warm_failed_runs + 1))
    fi
}

# A shard of the cache warm-up (.github/workflows/warm-helium-shard.yml): _warm_shard of
# _warm_shards of chrome's compiles (zelium_ci's `warm pick`), for at most timeout_s seconds. A
# compile that fails doesn't stop the others (-k 0): a zelium patch that went in without one it
# needs breaks some compiles, and every other one is still worth its cache entry. The names go to
# siso in runs of at most 256 KB of arguments (macOS' ARG_MAX is 1 MB, the environment included).
# Writes build/warm-shard.json.
compile_warm() {
    local timeout_s="$1" shard="${_warm_shard:-}" shards="${_warm_shards:-}" target total

    _warm_deadline=$((SECONDS + timeout_s))
    if ! [[ "$shard" =~ ^[1-9][0-9]?$ && "$shards" =~ ^[1-9][0-9]?$ ]] || [ "$shard" -gt "$shards" ]; then
        echo "_warm_shard and _warm_shards must be 1 <= shard <= shards < 100" >&2
        return 1
    fi
    # Compiling without the cache warms nothing.
    if [ "${_reapi:-}" != write ]; then
        echo "the warm-up needs the remote cache in write mode, not '${_reapi:-off}'" >&2
        return 1
    fi

    cd "$_src_dir"
    export SISO_PATH="${_src_dir}/third_party/siso/cipd/siso"
    siso_cache_flags

    # In out/Default, where the graph's paths start.
    "$SISO_PATH" query graph -C out/Default \
        | (cd out/Default && zelium_ci warm pick --platform macos \
            --source-dir . "$shard" "$shards" "${_build_dir}/warm-targets.txt" \
            "${_build_dir}/warm-targets.json")
    total="$(wc -l < "${_build_dir}/warm-targets.txt" | tr -d ' ')"

    # Start with the chunks the first job may never have reached. The signed
    # manifest from that job supplies hits for previously completed targets.
    if [ "${_warm_resume:-false}" = true ]; then
        tail -r "${_build_dir}/warm-targets.txt" > "${_build_dir}/reversed.txt"
        mv "${_build_dir}/reversed.txt" "${_build_dir}/warm-targets.txt"
    fi

    _warm_status=completed
    _warm_runs=0
    _warm_failed_runs=0
    _warm_chunk=()
    _warm_chunk_bytes=0
    set +x
    while IFS= read -r target; do
        _warm_chunk+=("$target")
        _warm_chunk_bytes=$((_warm_chunk_bytes + ${#target} + 1))
        if [ "$_warm_chunk_bytes" -ge 262144 ]; then
            set -x
            __warm_chunk || break
            set +x
        fi
    done < "${_build_dir}/warm-targets.txt"
    set -x
    if [ "$_warm_status" = completed ]; then
        __warm_chunk || true
    fi

    printf '{"status":"%s","compiles":%d,"siso_runs":%d,"failed_runs":%d,"seconds":%d}\n' \
        "$_warm_status" "$total" "$_warm_runs" "$_warm_failed_runs" "$((SECONDS))" \
        > "${_build_dir}/warm-shard.json"
    cat "${_build_dir}/warm-shard.json"
    echo "status=${_warm_status}" >> "$_status_file"
}

case "${_ci_step:-}" in
    prepare)
        prepare_tree "${_with_pgo:-true}"
        ;;
    prepare-warm)
        prepare_tree_warm
        ;;
    build-warm)
        compile_warm "${_task_timeout:-18000}"
        ;;
    build)
        compile "${_task_timeout:-18000}"
        ;;
    relink)
        relink
        ;;
    *)
        echo "unknown _ci_step '${_ci_step:-}': prepare, build, relink, prepare-warm or build-warm" >&2
        exit 1
        ;;
esac

# shellcheck shell=bash
# build/release.env (write_release_info in scripts/shared.sh) as data: it comes out of the build
# along with the tree, and the build runs the code it builds (a zelium-ref may be any branch).
# Packaging and the release read it with this, never with `source` or eval. Source it, don't run
# it. For the bash 3.2 that macOS ships: no associative arrays.
#
#   read_release_env FILE   sets the variables of release_env_keys from FILE, which must hold
#                           exactly these keys, once each, as KEY=VALUE lines with values of
#                           [A-Za-z0-9._+-] only; returns 1 (and sets nothing) on anything else
#   write_release_env       prints them back in that form

release_env_keys=(ZELIUM_PINNED HELIUM_VERSION CHROMIUM_VERSION ZELIUM_COMMIT HELIUM_MACOS_COMMIT
                  HELIUM_CHROMIUM_COMMIT ZELIUM_MACOS_COMMIT TARGET_CPU)

read_release_env() {
    local file="$1" line key n=0 seen=' ' re='^([A-Z][A-Z0-9_]*)=([A-Za-z0-9._+-]+)$'

    if [ -L "$file" ] || [ ! -f "$file" ]; then
        echo "${file}: not a regular file" >&2
        return 1
    fi
    for key in "${release_env_keys[@]}"; do
        unset "__release_env_${key}"
    done
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        if [ "$n" -gt ${#release_env_keys[@]} ]; then
            echo "${file}: more than ${#release_env_keys[@]} lines" >&2
            return 1
        fi
        if ! [[ "$line" =~ $re ]]; then
            echo "${file}:${n}: not KEY=VALUE with a value of letters, digits and ._+- only" >&2
            return 1
        fi
        key="${BASH_REMATCH[1]}"
        if ! [[ " ${release_env_keys[*]} " == *" ${key} "* ]]; then
            echo "${file}:${n}: unknown key ${key}" >&2
            return 1
        fi
        if [[ "$seen" == *" ${key} "* ]]; then
            echo "${file}:${n}: ${key} twice" >&2
            return 1
        fi
        seen="${seen}${key} "
        printf -v "__release_env_${key}" '%s' "${BASH_REMATCH[2]}"
    done < "$file"
    for key in "${release_env_keys[@]}"; do
        if [[ "$seen" != *" ${key} "* ]]; then
            echo "${file}: no ${key}" >&2
            return 1
        fi
    done
    line=__release_env_ZELIUM_PINNED
    case "${!line}" in
        true|false) ;;
        *) echo "${file}: ZELIUM_PINNED is neither true nor false" >&2; return 1 ;;
    esac
    line=__release_env_TARGET_CPU
    case "${!line}" in
        arm64|x64) ;;
        *) echo "${file}: TARGET_CPU is neither arm64 nor x64" >&2; return 1 ;;
    esac

    for key in "${release_env_keys[@]}"; do
        line="__release_env_${key}"
        printf -v "$key" '%s' "${!line}"
        unset "$line"
    done
}

write_release_env() {
    local key
    for key in "${release_env_keys[@]}"; do
        printf '%s=%s\n' "$key" "${!key}"
    done
}

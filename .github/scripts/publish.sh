#!/bin/bash
# The release gate of the macOS disk images, then the release on GitHub (.github/actions/publish).
#
#   publish.sh gate FILES_DIR      checks the disk images in FILES_DIR (the artifacts
#                                  zelium-macos-<arch> of this run) and completes the set: their
#                                  signatures and SHA256SUMS-<arch>.txt; prints tag=<tag> last
#   publish.sh release FILES_DIR   after gate: the release of this repository, tagged <tag> on
#                                  this commit
#   publish.sh dev FILES_DIR       after gate: the files of zeliumhq/zelium's shared development
#                                  release (tag dev), as zelium-dev-macos-<arch>.dmg with
#                                  zelium-dev-macos-SHA256SUMS.txt; the files of other platforms
#                                  there stay
#
# The gate is zelium's `release verify-packages` (ci/zelium_ci/release.py), the same for a release
# and for a release check: FILES_DIR holds exactly the files of ARCHES, each disk image's SHA-256
# is the one its package job reported as a job output (PRODUCER_SUMS, a file of those sha256sum
# lines, which no artifact can rewrite), and each carries a build provenance attestation by
# build-parts.yml on this ref and commit, from a GitHub-hosted runner, made in this run. Before
# that: the tag (<Helium version>-<zelium commit>) is the one of the Helium and the zelium this
# commit pins, the same for every architecture. A signed release takes each image's detached
# signature from SIGNATURES_DIR/zelium-signatures-<arch>, the set that the signing job (gpg_sign)
# reported as SIGNATURES_SHA256.
#
# Environment: ARCHES (arm64 and/or x64, space-separated), PRODUCER_SUMS, SIGNED (true: the images
# carry detached signatures), SIGNATURES_DIR and SIGNATURES_SHA256 (with SIGNED: <arch>=<SHA-256
# of the set> for each architecture, space-separated), PRERELEASE, GH_TOKEN (attestations: read
# for gate; contents: write on this repository for release, or on zeliumhq/zelium for dev).
set -euo pipefail

_root="$(cd "$(dirname "$0")/../.." && pwd)"
signer=build-parts.yml

zelium_ci() {
    bash "${_root}/scripts/zelium-ci.sh" "$@"
}

mode="${1:?usage: publish.sh gate|release|dev FILES_DIR}"
files_dir="${2:?usage: publish.sh gate|release|dev FILES_DIR}"
work="${RUNNER_TEMP:?}/zelium-publish"

arches=()
read -r -a arches <<< "${ARCHES:-}"
if [ ${#arches[@]} -eq 0 ]; then
    echo "::error::no architectures (ARCHES)"
    exit 1
fi
seen=' '
for arch in "${arches[@]}"; do
    case "$arch" in
        arm64|x64) ;;
        *) echo "::error::not an architecture of zelium-macos: ${arch}"; exit 1 ;;
    esac
    if [[ "$seen" == *" ${arch} "* ]]; then
        echo "::error::${arch} twice in ARCHES"
        exit 1
    fi
    seen="${seen}${arch} "
done

# The tag of every disk image: zelium_<tag>_<arch>-macos.dmg.
tag_of() {
    local re='^zelium_([0-9]{1,4}(\.[0-9]{1,4}){3}-[0-9a-f]{8})_(arm64|x64)-macos\.dmg$'
    if ! [[ "$1" =~ $re ]] || [ "${BASH_REMATCH[3]}" != "$2" ]; then
        return 1
    fi
    echo "${BASH_REMATCH[1]}"
}

gate() {
    local sums="${work}/producer-sums.txt" pinned helium zelium tag='' arch line name digest
    local entries=() entry signatures signature gate_args

    rm -rf "$work"
    mkdir -p "$work"
    if [ ! -s "${PRODUCER_SUMS:-}" ]; then
        echo "::error::no checksums from the package jobs (PRODUCER_SUMS)"
        exit 1
    fi
    # Exactly one disk image per architecture, as the package jobs reported them.
    grep -E '^[0-9a-f]{64}  zelium_[A-Za-z0-9._+-]+-macos\.dmg$' "$PRODUCER_SUMS" > "$sums" || true
    if [ "$(wc -l < "$sums" | tr -d ' ')" -ne ${#arches[@]} ] \
            || [ "$(wc -l < "$PRODUCER_SUMS" | tr -d ' ')" -ne ${#arches[@]} ]; then
        echo "::error::the package jobs' checksums are not one disk image per architecture:"
        cat "$PRODUCER_SUMS"
        exit 1
    fi
    if ! zelium_ci artifact verify-set --dir "$files_dir" --manifest "$sums"; then
        echo "::error::the disk images are not the ones the package jobs reported; not releasing"
        exit 1
    fi

    # The Helium and the zelium this commit pins: a disk image of anything else is not released.
    bash "${_root}/.github/scripts/pinned-versions.sh" > "${work}/pinned.env"
    helium="$(sed -n 's/^HELIUM_VERSION=//p' "${work}/pinned.env")"
    zelium="$(git -C "$_root" rev-parse --verify HEAD:zelium)"
    pinned="$(zelium_ci release tag --platform macos --version "$helium" --zelium-sha "$zelium")"
    for arch in "${arches[@]}"; do
        line="$(grep -E "  zelium_[^ ]+_${arch}-macos\.dmg$" "$sums" || true)"
        name="${line#*  }"
        digest="${line%%  *}"
        if [ -z "$line" ] || ! tag="$(tag_of "$name" "$arch")"; then
            echo "::error::no disk image of ${arch} among the package jobs' checksums"
            exit 1
        fi
        if [ "$tag" != "$pinned" ]; then
            echo "::error::${name} is of ${tag}, not of the pinned Helium and zelium (${pinned})"
            exit 1
        fi
        printf '%s  %s\n' "$digest" "$name" > "${files_dir}/SHA256SUMS-${arch}.txt"
    done

    # Each image's detached signature, from the set its signing job reported (and nothing else of
    # that artifact), next to the images: the gate then wants exactly those.
    if [ "${SIGNED:-false}" = true ]; then
        read -r -a entries <<< "${SIGNATURES_SHA256:-}"
        for arch in "${arches[@]}"; do
            digest=''
            for entry in ${entries[@]+"${entries[@]}"}; do
                if [ "${entry%%=*}" = "$arch" ]; then
                    digest="${entry#*=}"
                fi
            done
            if ! [[ "$digest" =~ ^[0-9a-f]{64}$ ]]; then
                echo "::error::no signatures-sha256 for ${arch}: its disk image was not signed"
                exit 1
            fi
            signatures="${SIGNATURES_DIR:?the signatures of a signed release}/zelium-signatures-${arch}"
            if ! zelium_ci artifact verify-set --dir "$signatures" --expected-sha256 "$digest"; then
                echo "::error::zelium-signatures-${arch} is not the set its signing job reported"
                exit 1
            fi
            signature="zelium_${pinned}_${arch}-macos.dmg.asc"
            if [ ! -f "${signatures}/${signature}" ] || [ -L "${signatures}/${signature}" ]; then
                echo "::error::zelium-signatures-${arch} holds no ${signature}"
                exit 1
            fi
            cp -- "${signatures}/${signature}" "${files_dir}/${signature}"
        done
    fi

    gate_args=(--platform macos --dir "$files_dir" --tag "$pinned" --producer-sums "$sums"
               --signer-workflow "$signer" --run-id "$GITHUB_RUN_ID")
    for arch in "${arches[@]}"; do
        gate_args+=(--arch "$arch")
    done
    if [ "${SIGNED:-false}" = true ]; then
        gate_args+=(--signed)
    fi
    zelium_ci release verify-packages "${gate_args[@]}" > /dev/null
    echo "$pinned" > "${work}/tag"
    echo "The disk images of ${pinned} passed the release gate"
    ls -la "$files_dir"
    echo "tag=${pinned}"
}

# The tag the gate passed: nothing is published from a directory it has not checked.
gated_tag() {
    local tag=''
    [ -f "${work}/tag" ] && tag="$(cat "${work}/tag")"
    if ! [[ "$tag" =~ ^[0-9]{1,4}(\.[0-9]{1,4}){3}-[0-9a-f]{8}$ ]]; then
        echo "::error::run the gate first: no tag in ${work}/tag" >&2
        return 1
    fi
    echo "$tag"
}

release() {
    local tag files example run_url pinned="${work}/pinned.env" images

    tag="$(gated_tag)" || exit 1
    files=("$files_dir"/*)
    images=("$files_dir"/zelium_*-macos.dmg)
    example="$(basename "${images[0]}")"
    run_url="https://github.com/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
    {
        echo "Zelium for macOS on Helium $(sed -n 's/^HELIUM_VERSION=//p' "$pinned")" \
            "(Chromium $(sed -n 's/^CHROMIUM_VERSION=//p' "$pinned"))."
        echo
        echo "| | Commit |"
        echo "|---|---|"
        echo "| zelium | [\`$(git -C "$_root" rev-parse HEAD:zelium | cut -c1-12)\`](https://github.com/zeliumhq/zelium/commit/$(git -C "$_root" rev-parse HEAD:zelium)) |"
        echo "| helium-macos | [\`$(sed -n 's/^HELIUM_MACOS_COMMIT=//p' "$pinned" | cut -c1-12)\`](https://github.com/imputnet/helium-macos/commit/$(sed -n 's/^HELIUM_MACOS_COMMIT=//p' "$pinned")) |"
        echo "| helium | [\`$(sed -n 's/^HELIUM_CHROMIUM_COMMIT=//p' "$pinned" | cut -c1-12)\`](https://github.com/imputnet/helium/commit/$(sed -n 's/^HELIUM_CHROMIUM_COMMIT=//p' "$pinned")) |"
        echo "| zelium-macos | [\`${GITHUB_SHA:0:12}\`](https://github.com/${GITHUB_REPOSITORY}/commit/${GITHUB_SHA}) |"
        echo
        echo "### Files"
        echo
        echo "- \`zelium_*_arm64-macos.dmg\`: Apple silicon; \`zelium_*_x64-macos.dmg\`: Intel. Open"
        echo "  the image and drag Zelium to Applications."
        echo "- \`SHA256SUMS-<arch>.txt\`: the image's checksum."
        if [ "${SIGNED:-false}" = true ]; then
            echo "- \`*.dmg.asc\`: the image's detached GPG signature (\`KEYS.asc\` in the repository)."
        fi
        echo
        echo "The app is signed ad hoc, not with an Apple Developer ID, and not notarized: on its"
        echo "first start macOS refuses it until it is allowed in System Settings > Privacy &"
        echo "Security (\"Open Anyway\"). It does not update itself."
        echo
        zelium_ci release notes --signer-workflow "$signer" --example "$example" \
            --run-url "$run_url" --kinds 'disk image'
        echo "Compiler outputs that came from the remote build cache were checked against their"
        echo "SHA-256 digests, and only cache entries attested by this repository's \`main\` were"
        echo "used: see [the README](https://github.com/${GITHUB_REPOSITORY}#build-cache-and-verifying-releases)."
    } | tee "${work}/release-notes.md"

    # The tag (on this commit, through the run's anchor when main's workflows changed meanwhile),
    # then the release on it; an existing release of the tag, or the tag on another commit, stops
    # it. The anchor is deleted once the release is out.
    zelium_ci release publish "${files[@]}" --tag "$tag" --title "Zelium ${tag} for macOS" \
        --notes-file "${work}/release-notes.md" --prerelease "${PRERELEASE:-true}" \
        --anchor-run-id "$GITHUB_RUN_ID"
}

dev() {
    local out="${work}/dev" files
    gated_tag > /dev/null || exit 1
    rm -rf "$out"
    zelium_ci release dev-assets --platform macos --dir "$files_dir" --out "$out"
    files=("$out"/*)
    zelium_ci release publish "${files[@]}" --repo zeliumhq/zelium --tag dev --no-tag \
        --existing reuse --prune-prefix zelium-dev-macos-
}

case "$mode" in
    gate) gate ;;
    release) release ;;
    dev) dev ;;
    *) echo "usage: publish.sh gate|release|dev FILES_DIR" >&2; exit 2 ;;
esac

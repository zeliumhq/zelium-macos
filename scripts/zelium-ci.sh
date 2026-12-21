#!/usr/bin/env bash
# Runs a command of zelium's CI package (zelium's ci/zelium_ci, see its ci/README.md):
#
#   scripts/zelium-ci.sh COMMAND [ARGS...]      e.g. retry, gn-args, siso-flags, thinlto
#
# The package is the one ZELIUM_CI names: in CI, ci/ of the pinned zelium commit, which
# .github/actions/zelium-ci fetched into RUNNER_TEMP. Without ZELIUM_CI, the zelium submodule's
# ci/.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd)"
ci="${ZELIUM_CI:-${root}/zelium/ci}"
if [ ! -f "${ci}/zelium_ci/__main__.py" ]; then
    echo "zelium's CI package is not in ${ci}: run git submodule update --init zelium" >&2
    exit 2
fi
exec python3 "${ci}/zelium_ci" "$@"

#!/bin/bash
# Moves the zelium submodule to the newest commit of a zelium branch, and helium-macos to its
# release on the helium-chromium that commit's patches are written for (the gitlink of zelium's
# helium-linux): zelium-macos builds zelium's patches on helium-macos' helium-chromium, and
# .github/scripts/fetch-sources.sh refuses a pair that differs. helium-macos stays where it is
# when it is on that commit already; otherwise its newest release tags are looked at, newest
# first, for one that pins it. When none does (helium-macos has not released that Helium yet),
# nothing changes and the run says so.
#
#   bump.sh update   moves zelium (and helium-macos) and commits, with no token and no git
#                    credentials: it runs no code of the zelium branch, only reads gitlinks.
#                    Writes changed=true|false to GITHUB_OUTPUT
#   bump.sh push     with GH_TOKEN, the only step that writes: on a new branch bump/... with a
#                    pull request, or with BUMP_PUSH=true (zelium's main only) to the current
#                    branch. Writes ref=<branch>
#
#   ZELIUM_BRANCH=main BUMP_PUSH=false bump.sh update|push
#
# BUMP_STATE (default: RUNNER_TEMP/zelium-bump) holds what update hands push. Expects
# actions/checkout without persisted credentials.
set -euo pipefail

cd "$(dirname "$0")/../.."

# COMMAND, tried again when it fails: 4 times at most, 30 s, 60 s, 90 s apart (zelium's `retry`).
retry() {
    bash scripts/zelium-ci.sh retry --attempts 4 --linear --delay 30 -- "$@"
}

step="${1:-}"
branch="${ZELIUM_BRANCH:-main}"
output="${GITHUB_OUTPUT:-/dev/null}"
state="${BUMP_STATE:-${RUNNER_TEMP:-/tmp}/zelium-bump}"
# How many of helium-macos' newest release tags to look at for the helium-chromium commit.
tags_to_try=12
current="$(git rev-parse --abbrev-ref HEAD)"
if [ "$current" = HEAD ]; then
    current="${GITHUB_REF_NAME:?not on a branch}"
fi

# zelium and helium-macos are public: fetching them needs no token, and git never waits for one.
export GIT_TERMINAL_PROMPT=0

bot_git() {
    git -c user.name='github-actions[bot]' \
        -c user.email='41898282+github-actions[bot]@users.noreply.github.com' "$@"
}

case "$step" in
    update|push) ;;
    *) echo "usage: bump.sh update|push" >&2; exit 2 ;;
esac
if ! git check-ref-format "refs/heads/${branch}" || [[ "$branch" == -* ]]; then
    echo "::error::'${branch}' is not a branch name"
    exit 1
fi
# Only zelium's main goes straight to the branch; any other branch of zelium gets a pull request.
if [ "${BUMP_PUSH:-false}" = true ] && [ "$branch" != main ]; then
    echo "::error::push=true follows zelium's main only, not '${branch}'; open a pull request instead"
    exit 1
fi

if [ "$step" = push ]; then
    for name in title body head new_commit; do
        if [ ! -f "${state}/${name}" ]; then
            echo "::error::no ${name} from bump.sh update"
            exit 1
        fi
    done
    title="$(cat "${state}/title")"
    body="$(cat "${state}/body")"
    head="$(cat "${state}/head")"
    new_commit="$(cat "${state}/new_commit")"
    if [ "$(git rev-parse HEAD:zelium)" != "$new_commit" ]; then
        echo "::error::HEAD is not the commit bump.sh update made"
        exit 1
    fi
    if [ -z "${GH_TOKEN:-}" ]; then
        echo "::error::bump.sh push needs GH_TOKEN"
        exit 1
    fi
    # The token reaches git through this step's environment only (never .git/config or a command
    # line), as the header that actions/checkout would have persisted.
    auth="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')"
    echo "::add-mask::${auth}"
    export GIT_CONFIG_COUNT=1
    export GIT_CONFIG_KEY_0="http.https://github.com/.extraheader"
    export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic ${auth}"
    if [ "${BUMP_PUSH:-false}" = true ]; then
        # A branch that moved during the run: the next run starts over from it.
        retry git push origin "HEAD:refs/heads/${current}"
        echo "ref=${current}" >> "$output"
    else
        retry git push --force origin "HEAD:refs/heads/${head}"
        echo "ref=${head}" >> "$output"
        if ! gh pr create --base "$current" --head "$head" --title "$title" --body "$body"; then
            echo "::warning::pushed ${head}, but could not open a pull request. Allow GitHub Actions" \
                 "to create pull requests in the repository's (or organization's) Actions settings."
        fi
    fi
    exit 0
fi

if [ -n "${GH_TOKEN:-}${GITHUB_TOKEN:-}" ]; then
    echo "::error::bump.sh update runs without a token; bump.yml's push step gets GH_TOKEN"
    exit 1
fi

old_commit="$(git rev-parse HEAD:zelium)"
old_macos="$(git rev-parse HEAD:helium-macos)"

retry git submodule update --init --force --depth 1 zelium helium-macos
retry git -C zelium fetch --depth 1 origin "refs/heads/${branch}"
new_commit="$(git -C zelium rev-parse FETCH_HEAD)"
git -C zelium -c advice.detachedHead=false checkout --quiet --force --detach FETCH_HEAD

# The helium-chromium of the new zelium: the gitlink of its helium-linux's commit, read without
# checking anything of either out.
linux="$(git -C zelium rev-parse --verify "${new_commit}:helium-linux")"
retry git -C zelium submodule update --init --force --depth 1 helium-linux
want="$(git -C zelium/helium-linux rev-parse --verify "${linux}:helium-chromium")"
have="$(git -C helium-macos rev-parse --verify HEAD:helium-chromium)"

new_macos="$old_macos"
macos_tag=''
if [ "$want" != "$have" ]; then
    # helium-macos' release tags, newest version first.
    tags="$(retry git -C helium-macos ls-remote --tags --refs origin \
        | sed -n 's|^[0-9a-f]\{40\}[[:space:]]*refs/tags/\([0-9][0-9.]*\)$|\1|p' \
        | sort -t. -k1,1nr -k2,2nr -k3,3nr -k4,4nr | head -n "$tags_to_try")"
    for tag in $tags; do
        retry git -C helium-macos fetch --quiet --depth 1 origin "refs/tags/${tag}:refs/tags/${tag}"
        commit="$(git -C helium-macos rev-parse --verify "refs/tags/${tag}^{commit}")"
        if [ "$(git -C helium-macos rev-parse --verify "${commit}:helium-chromium")" = "$want" ]; then
            new_macos="$commit"
            macos_tag="$tag"
            break
        fi
    done
    if [ -z "$macos_tag" ]; then
        echo "::warning::zelium ${new_commit:0:12} is on helium-chromium ${want:0:12}, and none of" \
            "helium-macos' ${tags_to_try} newest releases is: nothing changes until helium-macos" \
            "releases that Helium"
        echo "changed=false" >> "$output"
        exit 0
    fi
    git -C helium-macos -c advice.detachedHead=false checkout --quiet --force --detach "$new_macos"
fi

if [ "$new_commit" = "$old_commit" ] && [ "$new_macos" = "$old_macos" ]; then
    echo "zelium is already at ${branch} (${new_commit:0:12}), on helium-macos ${old_macos:0:12}"
    echo "changed=false" >> "$output"
    exit 0
fi

title="zelium: update to ${new_commit:0:12}"
body="zelium ${old_commit:0:12} -> ${new_commit:0:12}: https://github.com/zeliumhq/zelium/compare/${old_commit}...${new_commit}"
if [ "$new_macos" != "$old_macos" ]; then
    title="${title}, helium-macos ${macos_tag}"
    body="${body}
helium-macos ${old_macos:0:12} -> ${macos_tag} (${new_macos:0:12}), on helium-chromium ${want:0:12}"
fi
head="bump/zelium-${new_commit:0:12}"

git add zelium helium-macos
bot_git commit -m "$title" -m "$body"

# For bump.sh push, the step that gets the token.
mkdir -p "$state"
printf '%s\n' "$title" > "${state}/title"
printf '%s\n' "$body" > "${state}/body"
printf '%s\n' "$head" > "${state}/head"
printf '%s\n' "$new_commit" > "${state}/new_commit"
echo "changed=true" >> "$output"

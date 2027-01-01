# zelium-macos

The macOS build of [zelium](https://github.com/zeliumhq/zelium), on top of
[helium-macos](https://github.com/imputnet/helium-macos): a disk image of Zelium.app for Apple
silicon (`arm64`) and Intel (`x64`), built on GitHub-hosted runners. No release has been
published from this repository yet.

## Submodules

- `zelium`, the browser's patches and files, at a commit of its `main`. Its CI package
  (`ci/zelium_ci`) writes `build-parts.yml` and runs the remote cache, the ThinLTO cache, the
  smoke test and the release gate, as for zelium-linux and zelium-windows.
- `helium-macos`, at the release whose `helium-chromium` is the one zelium's `helium-linux` pins
  (now Helium 0.23.4.1): zelium's patches are written against that `helium-chromium`.
  `.github/scripts/fetch-sources.sh` and the tests check that the two agree.

```sh
git clone --recurse-submodules https://github.com/zeliumhq/zelium-macos.git
```

## How a build is put together

`scripts/shared.sh` prepares the Chromium tree in this order:

1. Chromium's prepared archive (`helium-macos/helium-chromium/downloads.ini`), with the host's
   toolchain and the macOS SDK's tools that helium-macos lists. Never the Linux clang that
   helium-macos fetches for remote workers: nothing here runs remotely (below).
2. Helium's patches and helium-macos', with Helium's `chromium/` files, after pruning prebuilt
   binaries.
3. zelium's `patches/series` (`--fuzz=0`, checked first by `check_patches.py`), then zelium's
   `chromium/` files.
4. Domain substitution, then Helium's and zelium's translations through zelium's
   `scripts/apply_i18n.py`.
5. Helium's version in `chrome/VERSION`, then Helium's resources and helium-macos'.
6. zelium's logo over Helium's (zelium's `scripts/apply_branding.py`), and zelium's app icon
   (below).
7. Helium's PGO profile for the architecture (`macos-arm64`, `macos-x86_64`). Without one the
   build fails; `pgo: false` builds without PGO.
8. GN args: Helium's `flags.gn`, helium-macos' `flags.macos.gn`, then `flags.zelium.gn`, then the
   target CPU, the profile and `use_remoteexec` (true only with the
   [remote compile cache](#build-cache-and-verifying-releases)). The same key in a later file wins.
9. siso's configuration (below), `gn gen out/Default --fail-on-unused-args`, a check of the
   arguments GN resolved, and `build/release.env` with the versions and the commits built.

`gn gen` must end up with `is_official_build = true`, `is_debug = false`, `symbol_level = 0`
(and Blink's and V8's), `enable_dsyms = false`, `use_clang_modules = false`,
`enable_sparkle = false` and the target CPU asked for; any other value fails the step. Unlike
Helium, a zelium build does not run `name_substitution.py`: zelium's `branding.patch` renames the
product where grit writes its strings.

The browser is compiled by siso under zelium's `cache run`, and `.github/scripts/package.sh`
makes the disk image.

### The app icon

helium-macos puts Helium's `Assets.car` and `app.icns` into
`chrome/app/theme/chromium/mac`, and zelium's `apply_branding.py` leaves them alone.
`scripts/mac_icons.py` replaces both with zelium's, compiled on the runner from `branding/mac`:

- `Assets.car` from `Assets.xcassets` (the bitmaps of `AppIcon.appiconset` and the document
  badge `Icon.iconset`) and `AppIcon.icon`, the Icon Composer document of macOS 26, with Xcode's
  `actool`, as Chromium's `tools/mac/icons/compile_car.py` does. When `actool` refuses the Icon
  Composer document, the bitmaps go in alone, with a warning.
- `app.icns` from the same bitmaps with `iconutil`, then turned back into an iconset, which has to
  give every bitmap back.
- `assetutil` has to list `AppIcon` and `Icon` in `Assets.car`, and neither file may be one of
  Helium's. `build/mac-icons.txt` records their SHA-256 digests.

The package job checks every `Assets.car` and `app.icns` in the app (its helper apps included)
against that record and against Helium's files before it signs the app. `branding/mac/gen.py`
draws the sources from zelium's logo (`branding/` in zelium); `gen.py --check`, which the tests
run, fails when they are out of date.

### Updates

Helium's updater, Sparkle, looks for Helium's releases, signed with Helium's key, so a zelium
build leaves it out: `enable_sparkle = false` in `flags.zelium.gn`, and the package job refuses
an app with a `Sparkle.framework` or a Sparkle key (`SU…`, such as `SUFeedURL`) in any
`Info.plist` (`scripts/mac_app.py`). Zelium for macOS does not update itself: install a new disk
image over the old app.

### Disk images and tags

A release is tagged `<Helium version>-<first 8 hex digits of the zelium commit>`, e.g.
`0.23.4.1-1ba74191` (zelium's `release tag --platform macos`), and its images are
`zelium_<tag>_<arch>-macos.dmg`. Each image holds Zelium.app and a link to `/Applications`, on a
volume named Zelium (HFS+, LZMA-compressed). Before the image is made, `scripts/mac_app.py`
checks the app: its name and executable Zelium, a bundle id that is not Helium's, Helium's or
Chromium's version, the architecture of its executable, no Sparkle, and no symbolic link that
points out of the bundle or at an absolute path.

The app is signed ad hoc (`codesign --force --deep --sign -`, checked with
`codesign --verify --deep --strict`): no Apple Developer ID, no notarization. macOS refuses to
open it the first time; allow it in System Settings → Privacy & Security ("Open Anyway"), or
remove the quarantine attribute of a downloaded copy:

```sh
xattr -dr com.apple.quarantine /Applications/Zelium.app
```

## Workflows

| Workflow | What it does |
|---|---|
| `build.yml` | The build, run by hand: architectures, runner, PGO, remote cache, release or not (below) |
| `build-parts.yml` | Called by `build.yml` once per architecture: a plan, up to fourteen chained build jobs of up to 6 h (the first prepares the tree before it compiles), the [ThinLTO cache](#thinlto-cache) check when it is due and the last part had no time for it, the package job, the [smoke test](#smoke-test), and the jobs that attest and sign. Written by zelium's `chain --platform macos --jobs 14` (`ci/zelium_ci/chain.py` in zelium), which `lint.yml` checks: change it there, not here |
| `warm-helium-cache.yml` | Fills the remote cache for a new Helium release before zelium is ported to it: [below](#cache-warm-up-for-a-new-helium) |
| `warm-helium-shard.yml` | Called by `warm-helium-cache.yml`: one shard's compiles, and the job that attests and publishes its manifest |
| `cache-check.yml` | Starts and stops the remote cache as a build part would, without compiling: whether a slot's manifest (and a warm-up's) verifies and loads |
| `bump.yml` | Moves `zelium` to the newest commit of a branch, and `helium-macos` to its release on the `helium-chromium` that zelium's patches are written for; opens a pull request (or pushes) and runs `lint.yml` on it |
| `lint.yml` | The tests (`tests/`) on Linux and on macOS, whether `build-parts.yml` is what zelium's `chain` writes, actionlint and shellcheck: on pushes to `main`, pull requests and after `bump.yml` |
| `spike.yml` | Spike A, a measurement of the runner: [below](#spike-a) |

The build's chained jobs follow Helium's: a GitHub-hosted job stops after 6 h, so each job
compiles for up to 5 h 15 min, hands the build directory on as an artifact (`build-cache-<arch>`,
a pax tarball that keeps siso's nanosecond mtimes, checked against the SHA-256 the job before
reported) and the next job carries on. Every job runs on a GitHub-hosted runner. The inputs of
`build.yml`:

- `arch`: `arm64` (the default), `x64` or `both`. Each architecture builds on the runner below;
  either runner builds for both.
- `runner`: `macos-26-intel` (the default) or `macos-26`.
- `zelium-ref`: a branch, tag or commit of zelium to build instead of the pinned one. Such a build
  runs without the cache and can't be released.
- `pgo`: build with Helium's PGO profile (on by default).
- `cache`: the [remote compile cache](#build-cache-and-verifying-releases) (on by default). Off
  builds without any cache.
- `thinlto-check`: `auto`, `always` or `never` ([ThinLTO cache](#thinlto-cache)).
- `repro`: build from scratch without cache credentials or a signing key. Keep the cached
  build's GN configuration but run siso offline, with no warm-up, compile cache or restored
  ThinLTO objects. The build stops after the first part that finishes compilation, with extra
  parts available for a cold build. Only the package inputs pass to the next job when no
  separate link comparison needs the tree. The image is smoke-tested and never released.
- `release-check`: build as a release and run the release's gate over the images, without
  signing or publishing.
- `release-build`: sign the images with GPG and publish them, on `main` only, once every
  architecture built and passed its smoke test.
- `release-to`: `zelium-macos`, a pre-release of this repository tagged as above, or
  `zelium-dev`, which replaces the macOS files (`zelium-dev-macos-<arch>.dmg`,
  `zelium-dev-macos-SHA256SUMS.txt`) of the `dev` pre-release of zeliumhq/zelium.

A release of this repository is tagged by the publish job itself, from a ref that the `anchor` job
puts on the commit in the run's first minute (zelium's `release anchor`), so that the tag can be
made with the run's token even when main's workflows changed meanwhile.

### Smoke test

The `smoke` job of `build-parts.yml` (`.github/actions/smoke`, zelium's `smoke --dmg`) runs once
the image is there, on a runner of the image's own architecture (`macos-26` for arm64,
`macos-26-intel` for x64), with no secret and no write permission. It checks the image against
the digest its package job reported, attaches it read-only, copies Zelium.app out as an
installation does and starts it headless with a fresh profile and a mock keychain:
`Info.plist` names Zelium and Chromium's version, the DevTools endpoint answers,
`chrome://version` shows Zelium, Helium's version and Chromium's, a page from a local server
runs its script and renders, the browser lives 30 seconds without a crash or a crash dump, and
`Browser.close` ends it with status 0. A failure to start or load the page is tried once more; a
crash, a hang or a wrong version is not. Its failure fails the architecture's build.

## Setting up the repository

Secrets (Settings → Secrets and variables → Actions):

| Secret | |
|---|---|
| `GPG_PRIVATE_KEY` | Needed to release: the armored private key of each image's detached `.asc` signature (its public key is `KEYS.asc`). Best kept as a secret of the environment `release`. Only the `gpg_sign` jobs read it, which run no build code and see only the image, checked against its package job's checksum. |
| `GPG_PASSPHRASE` | With `GPG_PRIVATE_KEY`. |
| `ZELIUM_REPO_TOKEN` | Only for `release-to: zelium-dev`: a token that may write releases of zeliumhq/zelium (a fine-grained token with *Contents: Read and write* on that repository). Best kept in the environment `release`; only the publish job's step that uploads to zeliumhq/zelium gets it. |
| `ZELIUM_CACHE_ENDPOINT` | Optional, the remote compile cache: `grpcs://HOST:PORT` of the cache server. Without all four the builds run without the cache. A build with `cache: false` or a `zelium-ref` gets none of the four. |
| `ZELIUM_CACHE_CA_CERT` | The CA (PEM) that the server's certificate must come from; no other root is trusted. |
| `ZELIUM_CACHE_CLIENT_CERT` | The client certificate (PEM) the server requires. |
| `ZELIUM_CACHE_CLIENT_KEY` | Its key, written to the runner's temporary directory (0600) only until the proxy has read it, before the compile starts. |

The cache's four secrets are read by the build parts, `cache_part_N`, `thinlto`, the warm-up's
shards and their `publish` job, and `cache-check.yml`.

Environments (Settings → Environments), each with *Deployment branches and tags* limited to
`main`:

- `release`: the jobs that sign images (`gpg_sign`) and publish releases (`publish`).
- `cache-write`: the jobs that attest and publish to the remote cache (`cache_part_N`, `thinlto`,
  and the warm-up's `publish`).

Variables (Settings → Secrets and variables → Actions → Variables):

- `ZELIUM_CACHE_MIN_EPOCH`: optional, the cache's epoch ([below](#revoking-cache-files)); unset
  is 0.

Settings:

- *Actions → General → Allow GitHub Actions to create and approve pull requests*, for `bump.yml`
  to open its pull request. Without it the update stays on a `bump/zelium-…` branch. A pull
  request that the run's token opens starts no workflow, so `bump.yml` runs `lint.yml` on the
  branch itself.
- The workflows ask for the permissions they need, so the default workflow permissions can stay
  read-only.

## Runners

On hosted runners the compile and link run at a lower scheduling priority than the runner.
The build and both link comparison paths log memory, swap and disk once a minute.

For single-architecture checks of the pinned sources on main, `recover.yml` can retry
failed jobs up to three times. It requires a runner disconnect during a build part or
the separate ThinLTO comparison. A missing verdict caused by that disconnect is retried
with the link. A mismatch, a build error or a cancellation stops the chain. Publishing
runs are excluded. The recovery job reads job metadata and annotations only and uses the
default branch's scripts. A retry still verifies the previous part's tree and must pass
the same release gate.

On 2026-12-21 the `macos-26-intel` runner (image `macos26` 20261215.0952.1, macOS 26.7.3) had
4 CPUs, 14 GiB of memory and 132 GiB of free disk. `scripts/mac-env.sh disk` turns Spotlight
off and deletes the simulators first (some 90 GiB in 15 s); the other Xcodes and the Android SDK
go only while space is short. `scripts/mac-env.sh xcode` selects the Xcode that helium-macos
builds with (Xcode 26.5 then) and fetches its Metal toolchain.

Homebrew builds no bottles for Intel macOS: an install there compiles the formula from source.
So a build job installs only what it needs: GNU patch (`gpatch`, about two and a half minutes on
that runner) for the job that prepares the tree. helium-macos' `greadlink -f` gets macOS' own
`readlink`, which has `-f`. The Intel image has `zstd`; only arm64 installs it when it is
missing. The build scripts are written for the bash 3.2 that macOS ships, which
the tests check.

What goes over the network is tried again when it fails: artifacts up to three times
(`.github/actions/upload-artifact` and `download-artifact`), and git, Chromium's archives and the
PGO profile a few times, minutes apart (zelium's `retry`).

## Build cache and verifying releases

Builds share their C/C++ compiles through a REAPI cache server behind strict mTLS, which they
treat as untrusted storage. Between it and siso runs `reapi-trust-proxy` (`tools/reapi-trust-proxy`
in zelium). The cache's side of every job comes from zelium's CI package of the commit this
repository pins, never from a `zelium-ref`: a job that runs build code fetches it
(`.github/actions/zelium-ci`) into the runner's temporary directory, and builds the proxy from
that source itself. In a build job one supervised step, zelium's `cache run --platform macos`,
starts the proxy on the runner's loopback, runs the build and stops it. The client key is deleted
as soon as the proxy has read it, and the build gets none of the runner's tokens or file
commands (`GITHUB_OUTPUT`, `GITHUB_ENV`, `GITHUB_PATH`); it reports its status through a file of
its own.

siso looks compiles up in the cache and runs every one of them on the runner: it never executes
remotely (`-re_exec_enable=false`). Helium's `clang_mac.star` takes each compile's remote
wrapper, platform and extra inputs from
`buildtools/reclient_cfgs/chromium-browser-clang/rewrapper_mac.cfg`, which helium-macos points at
a wrapper and a Linux clang for remote workers. A zelium build writes its own file instead, with
the platform and an empty wrapper alone, so that the cache's keys are those of the command that
runs on the Mac:

```
platform=cpu_count=1
remote_wrapper=
```

and the step fails if the file still names a remote wrapper, remote inputs or a Linux toolchain.
Then Helium's `configure_siso.py` runs with Helium's `nativelink.star` backend and no RBE
project or address (siso gets the proxy's from zelium's `siso-flags --platform macos`). Clang
modules stay off, since the cache's keys are made without them.

- Every blob the server sends is checked against its SHA-256 before siso gets a byte of it. A
  mismatch is rejected, the step compiles locally, and the job fails with
  `SECURITY: CAS SHA-256 mismatch detected`.
- Cache hits never come from the server's own action cache. They come from a manifest of action
  results that a build of `main` (and of the pinned zelium) wrote, attested with
  [`actions/attest-build-provenance`](https://github.com/actions/attest-build-provenance), and
  stored as an opaque blob. The next build loads it only if this accepts it, and builds without
  it otherwise:

  ```sh
  gh attestation verify ac.zst --repo zeliumhq/zelium-macos \
      --signer-workflow zeliumhq/zelium-macos/.github/workflows/build-parts.yml@refs/heads/main \
      --source-ref refs/heads/main --deny-self-hosted-runners
  ```

- Who may sign: the build jobs (`build_part_N`, `thinlto_check`, `package`) run the code they
  build and get `contents: read` and `attestations: read` only. Each part that compiled something
  hands its manifest on as an artifact; `cache_part_N`, a GitHub-hosted job with no build code,
  checks it against the digest the part reported, runs `reapi-trust-proxy inspect` on it, attests
  it and only then publishes it.
- Every hand-over between jobs is bound to a SHA-256 that the producing job reported as a job
  output and is checked before anything is unpacked, loaded, signed or published: the build
  tree (`tree-sha256`), each manifest (`manifest-sha256`), the ThinLTO archive
  (`thinlto-sha256`) and the disk image (`packages-sha256`).
- Only a build of `main` and the pinned zelium writes. Other builds of the pinned zelium read what
  `main` attested and store nothing; a build of a `zelium-ref` runs without the cache and its
  credentials. Each architecture and profile has its own manifest slot: `mac-arm64-official`,
  `mac-x64-official`, and `-nopgo` for builds without PGO.

When V8 uses checked-in generated headers, the [shared patch][v8-headers]
waits for V8 to compare them with the generated copies before compiling their consumers.
Siso can see includes in both branches of a preprocessor conditional. Without this ordering,
a header appearing during the scan can change the cache key even when clang uses only the
checked-in copy. The full warm-up uses the same ordering for the host and target toolchains.

[v8-headers]: https://github.com/zeliumhq/zelium/blob/main/patches/zelium/v8-generated-headers.patch

### Revoking cache files

- `ci/revoked.txt` in zelium lists the SHA-256 of revoked files (manifests, warm-up manifests,
  ThinLTO archives), one per line. A build loads none of them. It takes effect with the zelium
  commit this repository pins.
- The repository variable `ZELIUM_CACHE_MIN_EPOCH` above 0 gives every slot the suffix `_e<N>`
  (`mac-arm64-official_e2`) and turns down every file of a lower epoch. Raising it starts every
  slot over. `cache-check.yml` checks the slot of the current epoch.

### Cache warm-up for a new Helium

`warm-helium-cache.yml` (input `helium-tag`, a published release of imputnet/helium-macos, and
the architecture; runs on `main` only) prepares the tree as the official build would with the
pinned zelium on that release, zelium's patches applied file by file at `--fuzz=0`, and compiles
it in GitHub-hosted shards (8 by default, up to 16). At most four run together to leave room
for the build. Each shard uses the Xcode that the tree was
prepared with, and its manifest goes to its own slot,
`mac-<arch>-official.helium-<version>-<commit>.shard-<n>` (`<commit>`: 12 hex digits of the
`helium-chromium` commit), attested by `warm-helium-shard.yml` on `main`. An official build of
that Helium loads them along with its own slot's manifest, each only if this accepts it:

```sh
gh attestation verify ac.zst --repo zeliumhq/zelium-macos \
    --signer-workflow zeliumhq/zelium-macos/.github/workflows/warm-helium-shard.yml@refs/heads/main \
    --source-ref refs/heads/main --deny-self-hosted-runners
```

After the first pass, the summary schedules just the shards that reported a timeout for one
more pass. They start at the other end of the target list and load the first pass's manifest
with the same verification as before. A second timeout leaves a partial cache and a warning.
For an earlier partial warm-up, select `finish-partial` with the original tag, architecture
and shard count to run just the second pass over all shards.
Use `cache-check.yml` with the warm-up key and the build's runner label to check the network
path and manifest verification without starting another compile.

### ThinLTO cache

The official build links the app's framework and its helpers with ThinLTO, and lld keeps the
native code it generates for each module in `out/Default/thinlto-cache`. Builds hand that cache
on (zelium's `thinlto --platform macos`), so that a build whose modules mostly did not change
reads them instead of generating them again. The part that linked packs what its links used,
`thinlto` in `build-parts.yml` (GitHub-hosted, without build code) attests it and publishes it to
`<slot>.thinlto`, and the next build unpacks it only if this accepts it and its link
configuration is the tree's:

```sh
gh attestation verify thinlto.tar.zst --repo zeliumhq/zelium-macos \
    --signer-workflow zeliumhq/zelium-macos/.github/workflows/build-parts.yml@refs/heads/main \
    --source-ref refs/heads/main --deny-self-hosted-runners
```

On macOS arm64, rustc emits native code for the JPEG XL decoder (`jxl` 0.8). Two links
produced different instructions in `decode_modular_subbitstream` under the same ThinLTO
key. The [build patch](patches/jxl-arm64.patch) keeps just this crate out of linker LTO
in both the warm-up and the build. The decoder stays enabled and the full framework
is still compared. Recheck this exception when updating the crate or toolchain.

Chromium warns that the cache can make a build non-deterministic (`thin_lto_enable_cache` in
`build/config/compiler/BUILD.gn`). So a build that linked with a restored cache links again with
an empty one and compares the binaries and the cache entries: in the part that finished the build
when it has the time and 64 GiB of free disk, else in the `thinlto_check` job on a fresh runner.
The binaries' names have spaces in them (`Zelium Helper (GPU)`), so they go from step to step as
a file of lines. `thinlto-check` in `build.yml` decides when: `auto` checks until three checks in
a row passed, then once a week for ordinary builds. When anything differs, the slot is reset
and the next builds link cold. Releases and release checks always compare a restored cache in
the same run. With `never` they skip the restore and link once from scratch, still using the
verified compile cache. The `gate` job rejects a restored link without an identical verdict.

### Reproducing a disk image

Packaging needs Rust 1.89 or newer. `scripts/build-dmgr.sh` builds
[dmgr 0.1.1](https://crates.io/crates/dmgr-cli/0.1.1) from a SHA-256-pinned source archive
with its locked dependencies. `scripts/make_dmg.py` fixes the image timestamps at the Unix
epoch, sets ownership to 99:99 and omits host extended attributes. The relative input path
is derived from the app manifest so the volume identifiers depend on the signed payload,
not the temporary directory. The package job verifies the image with `hdiutil`, mounts it
read-only, compares the files, modes and link targets to the original and checks the app
signature again. A manual run of Lint and test packages a small signed app twice on macOS
and requires byte-for-byte identical images.

Run a cached release check and a separate `repro` build on the same commit, architecture,
runner type and PGO setting. Verify the provenance of each download against its own run and
commit before comparing. With 7-Zip (`7zz` with HFS+ support) on PATH, run
`python3 scripts/compare_dmg.py cached/*.dmg clean/*.dmg`. Only equal SHA-256 digests of the
whole DMGs pass. On a mismatch the script also compares the signed application files, modes
and symbolic links without mounting either disk. This diagnostic excludes filesystem times
and other volume metadata. Matching app files alone do not establish a reproducible DMG.

### Verifying a release

Every disk image of a release carries build provenance (SLSA v1): the `attest` job of
`build-parts.yml`, GitHub-hosted, signs the digest the package job reported without seeing the
build tree. The publish job runs the release's gate (zelium's `release verify-packages`, the same
as a `release-check` run): exactly one image of every architecture built, each the file its
package job reported, of the pinned Helium and zelium, each with an attestation that names
`build-parts.yml`, this ref and commit, a GitHub-hosted runner and this run. Each image's `.asc`
comes from the set its `gpg_sign` job reported. To check a download with the
[GitHub CLI](https://cli.github.com/) and GnuPG:

```sh
gh attestation verify zelium_0.23.4.1-1ba74191_arm64-macos.dmg --repo zeliumhq/zelium-macos \
    --signer-workflow zeliumhq/zelium-macos/.github/workflows/build-parts.yml@refs/heads/main \
    --deny-self-hosted-runners
gpg --import KEYS.asc
gpg --verify zelium_0.23.4.1-1ba74191_arm64-macos.dmg.asc zelium_0.23.4.1-1ba74191_arm64-macos.dmg
```

Each release's notes give the command with its ref and commit pinned too (`--source-ref`,
`--source-digest`).

## Tests

```sh
python3 -m unittest discover -s tests
```

`tests/test_ci_glue.py` checks that the composite actions take and give what `build-parts.yml`
uses, that `build-parts.yml` is what the pinned zelium's `chain` writes, that every action is
pinned to a commit, that the scripts and the actions' `run:` blocks parse under bash 3.2 (set
`ZELIUM_BASH32` to one; on macOS, `/bin/bash`) and use none of bash 4 or of GNU's tools, the siso
configuration and the GN args' check, the icon's sources and checks, the app check, the release
gate against zelium's `release verify-packages`, and that the submodules are at their pins. With
`resvg` on `PATH` it also redraws the icon and compares; with `shellcheck`, it lints the `run:`
blocks.

## Spike A

`.github/workflows/spike.yml`, started by hand, measures on one GitHub-hosted runner (`macos-26`
by default, or `macos-26-intel`) what a build needs, and uploads its logs as the artifact
`spike-a-logs`:

- the runner (macOS, CPUs, memory) and its free disk before and after deleting the
  simulators, Xcodes and Android SDK that a build does not use (the Xcodes and Android only
  while space is short)
- the Xcode that helium-macos selects, and the time its Metal toolchain takes to download
- zelium's `tools/reapi-trust-proxy` tests on macOS
- Chromium's sources prepared as helium-macos does, then every patch of zelium's
  `patches/series` at `--fuzz=0`, each one logged as applying or not, and zelium's `chromium/`
  files
- `gn gen` with Helium's flags, helium-macos' and `flags.zelium.gn`, and what
  `--fail-on-unused-args` says about them
- the build graph: its steps, its compiles, and the link edges of the app and its framework
- the compile of every object that `chrome` needs made from a source file that zelium patches
  or adds, with the compiler errors collected in `compile-errors.txt`; the objects of tests and
  tools, whose inputs Helium prunes, are listed in `touched-objects.txt` as left out

The `zelium-ref` input tests a branch, tag or full commit of zelium instead of the pinned one;
the `zelium` fact of the summary names the commit tested.

`scripts/spike.sh` runs the steps, `scripts/spike.py` does their bookkeeping; `summary.md` in the
artifact lists each step's result and time.

## License

GPL-3.0, as zelium and Helium: [LICENSE](LICENSE).

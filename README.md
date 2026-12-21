# zelium-macos

The macOS build of [zelium](https://github.com/zeliumhq/zelium), on top of
[helium-macos](https://github.com/imputnet/helium-macos). It does not make builds yet: macOS CI is
being brought up.

## Submodules

- `zelium`, the browser's patches and files, at a commit of its `main`.
- `helium-macos`, at the release whose `helium-chromium` is the one zelium's `helium-linux` pins
  (now Helium 0.23.4.1): zelium's patches are written against that `helium-chromium`.

```sh
git clone --recurse-submodules https://github.com/zeliumhq/zelium-macos.git
```

## Spike A

`.github/workflows/spike.yml`, started by hand, measures on one GitHub-hosted `macos-26` runner
what a build needs, and uploads its logs as the artifact `spike-a-logs`:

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

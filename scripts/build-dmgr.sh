#!/bin/bash
# Build the image writer from a pinned source archive and its checksummed Cargo.lock.
set -euo pipefail

dest="${1:?usage: build-dmgr.sh EMPTY_DIRECTORY}"
mkdir "$dest"
cd "$dest"
crate=dmgr-cli-0.1.1
sha256=6d6b7c46cf7337591b3ab0f7b6ed98fddd341b2f16878893b5348efd32a1e0be
curl --fail --location --proto '=https' --retry 5 --output source.crate \
    "https://static.crates.io/crates/dmgr-cli/${crate}.crate"
echo "$sha256  source.crate" | shasum -a 256 -c -
tar -xzf source.crate
export CARGO_HOME="$PWD/cargo"
cargo build --locked --release --manifest-path "$crate/Cargo.toml" --target-dir target
cp target/release/dmgr ./dmgr
